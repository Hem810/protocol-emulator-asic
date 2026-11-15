# SPDX-License-Identifier: Apache-2.0
"""Lockstep tests: the RTL core runs side by side with the emulator.

Both get the same program, pin inputs and host traffic. After every tick the
engine's registers, its pins and the FIFO levels must be identical.

Environment:
    PEMU_RANDOM_PROGRAMS  number of random programs (default 300)
    PEMU_SEED             seed for the random programs (default 1)
"""

import os
import random
import sys
from collections import Counter, deque
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "sw"), str(ROOT / "sw" / "tests")]

from bus_models import I2cTarget, SpiTarget, uio_drive  # noqa: E402
from pemu import isa  # noqa: E402
from pemu.asm import assemble  # noqa: E402
from pemu.emu import Emu  # noqa: E402
from pemu.isa import Instr, Program  # noqa: E402
from test_i2c import ADDR, REGISTER_READ  # noqa: E402

PROG_SIZE = 32  # 2**ADDR_W in tb_core.v
STALLERS = ("wait", "pull", "push")


def describe(ins: Instr) -> str:
    """Name of an instruction for the coverage counters."""
    if ins.op == isa.OP_MISC:
        return ["pull", "push", "mov"][ins.arg >> 4]
    if ins.op == isa.OP_PIN:
        return "pin " + isa.PIN_ACTIONS[ins.arg >> 6]
    return ["jmp", "wait", "in", "out", "pin", "set"][ins.op]


class Lockstep:
    """A program running in the emulator and in the RTL at the same time."""

    def __init__(self, dut, prog: Program, coverage: Counter | None = None, label: str = ""):
        self.dut = dut
        self.engine = dut.u_core.u_engine
        self.prog = prog
        self.emu = Emu(prog)
        self.coverage = coverage if coverage is not None else Counter()
        self.label = label
        self.ticks = 0
        self.to_send: deque[int] = deque()  # host bytes waiting for room in the TX FIFO
        self.received = bytearray()  # bytes the host has read back

    async def reset_and_load(self) -> None:
        dut, prog = self.dut, self.prog
        assert len(prog.words) <= PROG_SIZE
        dut.rst_n.value = 0
        dut.run.value = 0
        dut.prog_we.value = 0
        dut.tx_wr.value = 0
        dut.rx_rd.value = 0
        dut.ui_in.value = 0
        dut.uio_in.value = 0
        dut.cfg_clkdiv.value = prog.clkdiv - 1
        dut.cfg_msb_first.value = int(prog.msb_first)
        dut.cfg_opendrain.value = prog.opendrain
        dut.cfg_side_pin.value = prog.side_pin or 0
        dut.cfg_last.value = len(prog.words) - 1
        await ClockCycles(dut.clk, 2, FallingEdge)
        dut.rst_n.value = 1
        for addr, word in enumerate(prog.words):
            dut.prog_addr.value = addr
            dut.prog_wdata.value = word
            dut.prog_we.value = 1
            await FallingEdge(dut.clk)
        dut.prog_we.value = 0
        await FallingEdge(dut.clk)  # the first instruction is fetched here
        dut.run.value = 1

    def send(self, data: bytes) -> None:
        self.to_send.extend(data)

    async def tick(self, ui: int = 0, uio: int = 0, pop: bool = True, careless: bool = False) -> None:
        """Advance both by one tick, then compare them.

        The host writes at most one byte and reads at most one byte per tick,
        on the tick's clock edge. It decides from the FIFO flags before that
        edge, and what it does is visible to the program from the next tick.

        A careless host also writes when the TX FIFO is full and reads when the
        RX FIFO is empty. Both must be ignored.
        """
        dut, emu = self.dut, self.emu
        full = len(emu.tx_fifo) >= emu.fifo_depth
        empty = len(emu.rx_fifo) == 0
        push = bool(self.to_send) and not full
        pop = pop and not empty

        emu.ui_in, emu.uio_in = ui, uio
        dut.ui_in.value = ui
        dut.uio_in.value = uio

        executing = isa.decode(prog_word(emu)) if emu.delay == 0 else None
        pc_before = emu.pc
        emu.tick()
        if executing is not None:
            self._cover(executing, pc_before)

        if self.prog.clkdiv > 1:
            await ClockCycles(dut.clk, self.prog.clkdiv - 1, FallingEdge)
        if push:
            dut.tx_wdata.value = self.to_send[0]
            dut.tx_wr.value = 1
        elif careless and full:
            dut.tx_wdata.value = 0xEE
            dut.tx_wr.value = 1
            self.coverage["write while full"] += 1
        if pop:
            assert int(dut.rx_rdata.value) == emu.rx_fifo[0], self._where("byte read by the host")
            dut.rx_rd.value = 1
        elif careless and empty:
            dut.rx_rd.value = 1
            self.coverage["read while empty"] += 1
        await FallingEdge(dut.clk)  # the tick's rising edge is in here
        dut.tx_wr.value = 0
        dut.rx_rd.value = 0
        if push:
            emu.tx_fifo.append(self.to_send.popleft())
        if pop:
            self.received.append(emu.rx_fifo.popleft())

        self.ticks += 1
        self._compare()

    def _where(self, what: str) -> str:
        return f"{self.label} tick {self.ticks}: {what}"

    def _compare(self) -> None:
        emu, eng, dut = self.emu, self.engine, self.dut
        expected = {
            "pc": emu.pc,
            "x": emu.x,
            "y": emu.y,
            "isr": emu.isr,
            "osr": emu.osr,
            "delay": emu.delay,
            "uo_out": emu.uo_out,
            "uio_out": emu.uio_out,
            "uio_oe": emu.uio_oe,
            "tx fifo level": len(emu.tx_fifo),
            "rx fifo level": len(emu.rx_fifo),
        }
        signals = {
            "pc": eng.pc,
            "x": eng.x,
            "y": eng.y,
            "isr": eng.isr,
            "osr": eng.osr,
            "delay": eng.delay,
            "uo_out": dut.uo_out,
            "uio_out": dut.uio_out,
            "uio_oe": dut.uio_oe,
            "tx fifo level": dut.tx_level,
            "rx fifo level": dut.rx_level,
        }
        actual = {name: str(sig.value) for name, sig in signals.items()}
        wrong = [
            f"{name}: emulator {expected[name]:#x}, RTL {actual[name]}"
            for name in expected
            if not actual[name].isdigit() or int(actual[name], 2) != expected[name]
        ]
        if wrong:
            words = " ".join(f"{w:04x}" for w in self.prog.words)
            raise AssertionError(self._where("RTL differs from the emulator\n  " + "\n  ".join(wrong))
                                 + f"\n  program: {words}\n  settings: {self.prog}")

    def _cover(self, ins: Instr, pc_before: int) -> None:
        emu, cover, size = self.emu, self.coverage, len(self.prog.words)
        name = describe(ins)
        cover[name] += 1
        stalled = name in STALLERS and size > 1 and emu.pc == pc_before
        if stalled:
            cover[name + " stalled"] += 1
        if ins.op == isa.OP_JMP:
            cond = "pin" if ins.cond & isa.COND_PIN else isa.CONDS[ins.cond]
            if ins.arg != (pc_before + 1) % size:  # otherwise taken and not taken look alike
                cover[f"jmp {cond} {'taken' if emu.pc == ins.arg else 'not taken'}"] += 1
            return
        if ins.side:
            cover["side " + isa.SIDES[ins.side - 1] + (" while stalled" if stalled else "")] += 1
        if ins.op in (isa.OP_OUT, isa.OP_PIN):
            pin = ins.arg & 0xF
            if pin >= 8 and (self.prog.opendrain >> (pin - 8)) & 1:
                cover["open-drain write"] += 1


def prog_word(emu: Emu) -> int:
    return emu.prog.words[emu.pc]


def start_clock(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())  # 50 MHz


def load(name: str, clkdiv: int | None) -> Program:
    prog = assemble((ROOT / "sw" / "programs" / name).read_text())
    if clkdiv is not None:
        prog.clkdiv = clkdiv
    return prog


# --- the firmware, at its own clock divider and at one clock per tick ------


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_uart_tx(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("uart_tx.s", clkdiv), label="uart_tx")
    await ls.reset_and_load()
    message = b"Hi\x00\xff\x55"
    ls.send(message)

    low_ticks = 0
    for _ in range(len(message) * 85 + 40):
        await ls.tick()
        low_ticks += not (ls.emu.uo_out >> 4) & 1

    assert not ls.to_send and not ls.emu.tx_fifo, "every byte must have been transmitted"
    # Start bit plus the zero data bits of each byte, 8 ticks each.
    zeros = sum(8 - bin(b).count("1") for b in message)
    assert low_ticks == 8 * (len(message) + zeros)


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_spi_controller(dut, clkdiv):
    cs_bit, mosi_bit, miso_bit, sck_bit = 0, 1, 2, 3
    start_clock(dut)
    ls = Lockstep(dut, load("spi_controller.s", clkdiv), label="spi_controller")
    await ls.reset_and_load()
    responses = bytes(range(0xA0, 0xA6))
    target = SpiTarget(responses)
    sent = [bytes([0x9F]), bytes([0x00, 0x80, 0x01]), bytes([0xFF, 0x55])]
    for data in sent:
        ls.send(bytes([len(data) - 1]) + data)

    for _ in range(400):
        await ls.tick(uio=target.miso << miso_bit)
        cs = uio_drive(ls.emu, cs_bit)
        target.step(1 if cs is None else cs, uio_drive(ls.emu, sck_bit) or 0, uio_drive(ls.emu, mosi_bit) or 0)

    assert target.transactions == sent
    assert bytes(ls.received) == responses


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_i2c_controller(dut, clkdiv):
    scl_bit, sda_bit = 2, 3
    start_clock(dut)
    ls = Lockstep(dut, load("i2c_controller.s", clkdiv), label="i2c_controller")
    await ls.reset_and_load()
    target = I2cTarget(ADDR, stretch=3)
    target.mem[0x20:0x23] = b"\x11\xa5\x00"
    for data, flags in REGISTER_READ:
        ls.send(bytes([flags, data]))

    def bus():
        """Wired-AND of the controller and the target, with pull-ups."""
        levels = []
        for bit, target_low in ((scl_bit, target.scl_low), (sda_bit, target.sda_low)):
            drive = uio_drive(ls.emu, bit)
            assert drive != 1, "an I2C controller must never drive a line high"
            levels.append(0 if drive == 0 or target_low else 1)
        return levels

    scl = sda = 1
    for _ in range(1200):
        await ls.tick(uio=(scl << scl_bit) | (sda << sda_bit))
        target.step(*bus())
        scl, sda = bus()

    assert len(ls.received) == 2 * len(REGISTER_READ)
    assert bytes(ls.received[6::2]) == b"\x11\xa5\x00", "the three bytes read from the device"
    assert target.events[-1] == "stop"
    assert (scl, sda) == (1, 1), "bus must end idle"


# --- random programs --------------------------------------------------------

# Everything the random programs must have exercised for the test to count.
REQUIRED = (
    ["jmp", "wait", "in", "out", "set", "pull", "push", "mov"]
    + ["pin " + action for action in isa.PIN_ACTIONS]
    + [name + " stalled" for name in STALLERS]
    + ["jmp always taken"]
    + [f"jmp {cond} {way}" for cond in ("xz", "xdec", "yz", "ydec", "osr", "pin") for way in ("taken", "not taken")]
    + ["side low", "side high", "side low while stalled", "side high while stalled", "open-drain write"]
    + ["write while full", "read while empty"]
)


def random_program(rng: random.Random) -> Program:
    """A program of random valid instructions, including the bits that instructions ignore."""
    size = rng.randint(1, PROG_SIZE)
    words = []
    for _ in range(size):
        op = rng.choices(
            [isa.OP_JMP, isa.OP_WAIT, isa.OP_IN, isa.OP_OUT, isa.OP_PIN, isa.OP_SET, isa.OP_MISC],
            weights=[3, 1, 2, 2, 2, 2, 4],
        )[0]
        if op == isa.OP_JMP:
            cond = rng.choice(list(range(len(isa.CONDS))) + [isa.COND_PIN | rng.randrange(16)] * 2)
            ins = Instr(op, rng.randrange(size), cond=cond)
        else:
            arg = rng.randrange(256)
            if op == isa.OP_MISC:
                arg = (rng.choice([isa.MISC_PULL, isa.MISC_PUSH, isa.MISC_MOV]) << 4) | rng.randrange(16)
            ins = Instr(op, arg, delay=rng.choice([0, 0, 0, 1, 2, 7]), side=rng.randrange(3))
        words.append(isa.encode(ins))
    return Program(
        words,
        clkdiv=rng.choice([1, 1, 2, 3]),
        msb_first=rng.random() < 0.5,
        opendrain=rng.randrange(256),
        side_pin=rng.randrange(16),
    )


@cocotb.test()
async def test_random_programs(dut):
    start_clock(dut)
    seed = os.environ.get("PEMU_SEED", "1")
    count = int(os.environ.get("PEMU_RANDOM_PROGRAMS", "300"))
    coverage: Counter = Counter()
    ticks = 0

    for index in range(count):
        rng = random.Random(f"{seed}/{index}")
        ls = Lockstep(dut, random_program(rng), coverage, label=f"random program {index} (PEMU_SEED={seed})")
        await ls.reset_and_load()
        # Each program gets its own kind of host and pins: eager or slow to
        # write, eager or slow to read, pins that change often or rarely.
        write_rate = rng.choice([0.05, 0.4, 1.0])
        read_rate = rng.choice([0.02, 0.5, 1.0])
        pin_rate = rng.choice([0.1, 1.0])
        careless_rate = rng.choice([0.0, 0.0, 0.3])
        ui = uio = 0
        for _ in range(400):
            if len(ls.to_send) < 2 and rng.random() < write_rate:
                ls.send(bytes([rng.choice([0x00, 0xFF, rng.randrange(256)])]))
            if rng.random() < pin_rate:
                ui, uio = rng.randrange(256), rng.randrange(256)
            await ls.tick(ui=ui, uio=uio, pop=rng.random() < read_rate, careless=rng.random() < careless_rate)
        ticks += ls.ticks

    dut._log.info("%d random programs, %d ticks compared", count, ticks)
    for name in REQUIRED:
        dut._log.info("  %-28s %6d", name, coverage[name])
    missing = [name for name in REQUIRED if coverage[name] < 50]
    assert not missing, f"the random programs never exercised: {missing}"
