# SPDX-License-Identifier: Apache-2.0
"""Lockstep tests: the RTL cluster runs side by side with the chip model.

The cluster is four engines, the program memory they share, the pins and the
host's registers (src/pemu_cluster.v); the model is sw/pemu/chip.py. Both get
the same register accesses, one per clock at most, and the same pin inputs.
At every tick the engines' registers, the FIFO levels, the flags and the pins
must be identical, and every register the host reads must read the same.

Environment:
    PEMU_RANDOM_PROGRAMS  number of random programs (default 300)
    PEMU_SEED             seed for the random programs (default 1)
"""

import os
import random
import sys
import zlib
from collections import Counter, deque
from dataclasses import replace
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, Timer

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "sw"), str(ROOT / "sw" / "tests")]

from bus_models import (  # noqa: E402
    I2cTarget,
    LowSpeedHost,
    OneWireBus,
    OneWireDevice,
    Ps2Device,
    SpiTarget,
    SwdTarget,
    Tap,
    TapChain,
    USB_CONFIG_DESCRIPTOR,
    USB_DEVICE_DESCRIPTOR,
    CanNode,
    DaliController,
    DaliGear,
    EthernetListener,
    EthernetTalker,
    UsbDevice,
    Ws2812Chain,
    spi_controller_steps,
    uart_line,
    uio_drive,
)
from pemu import can, dali, eth, host, isa, onewire, swd, usb, usb_dev  # noqa: E402
from pemu.asm import assemble  # noqa: E402
from pemu.chip import Chip  # noqa: E402
from pemu.emu import Emu  # noqa: E402
from pemu.isa import BLOCK_SIZE, NUM_BLOCKS, NUM_ENGINES, Instr, Program, relocate  # noqa: E402
from pemu.jtag import Jtag  # noqa: E402
from test_i2c import ADDR, REGISTER_READ  # noqa: E402
from test_spi import mode_defines as spi_controller_mode  # noqa: E402
from test_spi_target import mode_defines as spi_target_mode  # noqa: E402

STALLERS = ("wait", "pull", "peek", "push", "watch")
RANDOM_SIZE = 64  # instructions, at most, in a random program


def describe(ins: Instr) -> str:
    """Name of an instruction for the coverage counters."""
    if ins.op == isa.OP_MISC:
        return ["pull", "push", "mov", "peek", "flag", "crc"][ins.arg >> 4]
    if ins.op == isa.OP_PIN:
        return "pin " + isa.PIN_ACTIONS[ins.arg >> 6]
    if ins.op == isa.OP_IN and ins.arg & isa.IN_TIMEOUT:
        return "in timeout"
    return ["jmp", "wait", "in", "out", "pin", "set", "misc", "watch"][ins.op]


def placement(label: str, size: int) -> tuple[int, int]:
    """An engine and an origin for a program, different for each test but always the same for one."""
    crc = zlib.crc32(label.encode())
    return crc % NUM_ENGINES, (crc >> 8) % (isa.PROG_SIZE - size + 1)


class Lockstep:
    """Programs running in the chip model and in the RTL cluster at the same time.

    `programs` is one program, which runs on `engine` from `origin` (both
    chosen from the label by default), or a dict of engine -> program, which
    are placed by host.Layout. Every block a program sits in belongs to its
    engine; the other blocks go to random engines, which must make no difference.
    """

    def __init__(self, dut, programs, coverage: Counter | None = None, label: str = "",
                 engine: int | None = None, origin: int | None = None):
        self.dut = dut
        self.label = label
        self.coverage = coverage if coverage is not None else Counter()
        rng = random.Random(label)
        if isinstance(programs, Program):
            auto_engine, auto_origin = placement(label, len(programs.words))
            self.engine = auto_engine if engine is None else engine
            prog = relocate(programs, auto_origin if origin is None else origin)
            self.programs = {self.engine: prog}
            owners = [rng.randrange(NUM_ENGINES) for _ in range(NUM_BLOCKS)]
            for block in prog.blocks:
                owners[block] = self.engine
        else:
            layout = host.Layout()
            self.programs = {e: layout.place(e, prog) for e, prog in programs.items()}
            self.engine = min(programs)
            owners = layout.owners()
            used = {b for prog in self.programs.values() for b in prog.blocks}
            owners = [owner if b in used else rng.randrange(NUM_ENGINES) for b, owner in enumerate(owners)]
        self.owners = owners
        self.prog = self.programs[self.engine]
        self.chip = Chip()
        self.emu = self.chip.engines[self.engine]
        self.engine_dut = [getattr(dut.u_cluster, "g_engine")[e].u_core for e in range(NUM_ENGINES)]
        self.ticks = 0
        self.outbox = {e: deque() for e in range(NUM_ENGINES)}  # host bytes waiting for room in a TX FIFO
        self.inbox = {e: bytearray() for e in range(NUM_ENGINES)}  # bytes the host has read back
        self.to_send = self.outbox[self.engine]
        self.received = self.inbox[self.engine]

    # --- register accesses, one per clock -------------------------------

    async def access(self, op: tuple, sel: bool = True, careless: bool = False):
        """One register access on the next clock edge, by the RTL and the model alike.

        The host interface only takes a FIFO byte it has seen; a careless read
        takes one anyway, and the FIFO must ignore it when it is empty.
        """
        dut, chip = self.dut, self.chip
        kind, engine, reg = op[:3]
        dut.bus_sel.value = int(sel)
        dut.bus_engine.value = engine
        dut.bus_reg.value = reg
        value = None
        if kind == "write":
            dut.bus_wdata.value = op[3]
            dut.bus_wr.value = 1
        else:
            expected = chip.read_reg(engine, reg)
            take = reg == host.REG_FIFO and bool(chip.engines[engine].rx_fifo)
            dut.bus_rd.value = int(take or careless)
            await Timer(1, unit="ns")
            actual = (int(dut.bus_rdata.value), int(dut.bus_rvalid.value))
            assert actual == (expected, int(take)), self._where(
                f"read of register {reg} on engine {engine}: RTL {actual}, model {(expected, int(take))}")
        value = chip.clock(op)
        await FallingEdge(dut.clk)
        dut.bus_wr.value = 0
        dut.bus_rd.value = 0
        return value

    async def idle(self, clocks: int) -> None:
        if clocks > 0:
            self.chip.run(clocks)
            await ClockCycles(self.dut.clk, clocks, FallingEdge)

    async def transaction(self, engine: int, reg: int, data) -> None:
        """A run of writes with bus_sel held, as the host interface does them, then bus_sel released."""
        for byte in data:
            await self.access(("write", engine, reg, byte))
            if not host.stays_put(reg):
                reg += 1
        # The next clock sees bus_sel low, unless another transaction follows at
        # once; programs are written in whole instructions, so that makes no difference.
        self.dut.bus_sel.value = 0
        self.chip.deselect()

    async def reset_and_load(self, start: bool = True) -> None:
        dut = self.dut
        dut.rst_n.value = 0
        dut.bus_sel.value = 0
        dut.bus_wr.value = 0
        dut.bus_rd.value = 0
        dut.bus_engine.value = 0
        dut.bus_reg.value = 0
        dut.bus_wdata.value = 0
        dut.ui_in.value = 0
        dut.uio_in.value = 0
        dut.rxd_half.value = 0
        await ClockCycles(dut.clk, 2, FallingEdge)
        dut.rst_n.value = 1

        packed = sum(owner << (2 * b) for b, owner in enumerate(self.owners))
        await self.transaction(0, host.REG_BLOCKS_LO, packed.to_bytes(2, "little"))
        for engine, prog in self.programs.items():
            words = [byte for word in prog.words for byte in word.to_bytes(2, "big")]
            await self.transaction(0, host.REG_PROG_ADDR, [prog.origin])
            await self.transaction(0, host.REG_PROG_DATA, words)
            await self.transaction(engine, host.REG_CLKDIV_L, host.settings(prog))
        assert self.chip.owners == self.owners
        if start:
            await self.transaction(0, host.REG_CTRL, host.ctrl(start=self.programs))
        self._compare()

    def send(self, data: bytes, engine: int | None = None) -> None:
        self.outbox[self.engine if engine is None else engine].extend(data)

    # --- one engine's ticks ---------------------------------------------

    async def tick(self, ui: int = 0, uio: int = 0, pop: bool = True, careless: bool = False, clear_flags: int = 0) -> None:
        """Advance the program's engine by one tick, then compare everything.

        The host makes at most one register access per clock, on the tick's
        last clocks: a write to the TX FIFO, a read of the RX FIFO, and a
        clear of the flags, which lands on the tick's own edge. When the tick
        is too short for all of them, the clear comes first, and the write and
        the read take turns. Each is decided from the FIFOs before the tick.

        A careless host also writes when the TX FIFO is full and reads when the
        RX FIFO is empty. Both must be ignored.

        `clear_flags` is a mask of flags the host clears on this tick. A flag
        the program sets on the same tick stays set.
        """
        dut, chip, emu, e = self.dut, self.chip, self.emu, self.engine
        clocks = self.prog.clkdiv
        assert chip.div[e] == 0, "ticks are counted from the program's own edges"
        full = len(emu.tx_fifo) >= emu.fifo_depth
        empty = not emu.rx_fifo

        ops = []  # (access, what it is for)
        if self.to_send and not full:
            ops.append((("write", e, host.REG_FIFO, self.to_send[0]), "send"))
        elif careless and full:
            ops.append((("write", e, host.REG_FIFO, 0xEE), "write while full"))
        if pop and not empty:
            ops.append((("read", e, host.REG_FIFO), "receive"))
        elif careless and empty:
            ops.append((("read", e, host.REG_FIFO), "read while empty"))
        room = clocks - (1 if clear_flags else 0)
        if room < len(ops):  # no room for both: the read and the write take turns
            ops = [ops[self.ticks % 2]] if room == 1 else []
        if clear_flags:
            ops.append((("write", e, host.REG_FLAGS, clear_flags), "clear"))

        chip.ui_in, chip.uio_in = ui, uio
        dut.ui_in.value = ui
        dut.rxd_half.value = (ui >> 3) & 1
        dut.uio_in.value = uio

        executing = isa.decode(emu.fetch()) if emu.delay == 0 else None
        pc_before = emu.pc
        await self.idle(clocks - len(ops))
        for op, purpose in ops:
            value = await self.access(op, sel=False, careless=purpose == "read while empty")
            if purpose == "send":
                self.to_send.popleft()
            elif purpose == "receive":
                self.received.append(value)
            elif purpose != "clear":
                self.coverage[purpose] += 1
        if executing is not None:
            self._cover(executing, pc_before)
        self.ticks += 1
        self._compare()

    # --- all engines, a clock at a time -----------------------------------

    async def clock(self, ui: int | None = None, uio: int | None = None, half: int | None = None) -> None:
        """Advance one clock. The host makes at most one access, taking turns between the engines.

        `half` is the level of ui[3] half a clock earlier, for the Manchester decoder; None: as `ui` has it.
        """
        dut, chip = self.dut, self.chip
        if ui is not None:
            chip.ui_in = ui
            dut.ui_in.value = ui
        if uio is not None:
            chip.uio_in = uio
            dut.uio_in.value = uio
        chip.rxd_half = half
        dut.rxd_half.value = (chip.ui_in >> 3) & 1 if half is None else half
        op = None
        for turn in range(NUM_ENGINES):
            e = (chip.clocks + turn) % NUM_ENGINES
            engine = chip.engines[e]
            if engine.rx_fifo:
                op = ("read", e, host.REG_FIFO)
            elif self.outbox[e] and len(engine.tx_fifo) < engine.fifo_depth:
                op = ("write", e, host.REG_FIFO, self.outbox[e].popleft())
            if op:
                break
        if op is None:
            await self.idle(1)
        elif op[0] == "read":
            self.inbox[op[1]].append(await self.access(op, sel=False))
        else:
            await self.access(op, sel=False)
        self._compare()

    # --- comparing ------------------------------------------------------

    def _where(self, what: str) -> str:
        return f"{self.label} clock {self.chip.clocks}: {what}"

    def _compare(self) -> None:
        chip, dut = self.chip, self.dut
        expected = {"uo_out": chip.uo_out, "uio_out": chip.uio_out, "uio_oe": chip.uio_oe, "summary": chip.summary()}
        signals = {"uo_out": dut.uo_out, "uio_out": dut.uio_out, "uio_oe": dut.uio_oe, "summary": dut.summary}
        expected["link_wide"], signals["link_wide"] = chip.link, dut.link_wide
        expected["bus_room"], signals["bus_room"] = int(chip.room(int(dut.bus_engine.value))), dut.bus_room
        decoder = dut.u_cluster.u_manchester
        for name in ("last", "count", "bit", "waiting", "shown", "data", "strobe", "carrier"):
            expected[f"decoder {name}"] = getattr(chip.decoder, name) & 0xFF
            signals[f"decoder {name}"] = getattr(decoder, "bit_q" if name == "bit" else name)
        for e, emu in enumerate(chip.engines):
            core = self.engine_dut[e]
            if chip.running[e]:
                expected[f"crc_ok[{e}]"] = int(emu.crc == emu.prog.crc_check)
                signals[f"crc_ok[{e}]"] = core.u_engine.crc_ok
                eng = core.u_engine
                for name in ("pc", "x", "y", "isr", "osr", "delay", "crc", "timed_out"):
                    expected[f"{name}[{e}]"] = getattr(emu, name)
                    signals[f"{name}[{e}]"] = getattr(eng, name)
            if chip.running[e] or e == self.engine:
                expected[f"tx fifo level[{e}]"] = len(emu.tx_fifo)
                expected[f"rx fifo level[{e}]"] = len(emu.rx_fifo)
                expected[f"flags[{e}]"] = emu.flags
                signals[f"tx fifo level[{e}]"] = core.u_tx_fifo.count
                signals[f"rx fifo level[{e}]"] = core.u_rx_fifo.count
                signals[f"flags[{e}]"] = core.flags
        actual = {name: str(sig.value) for name, sig in signals.items()}
        wrong = [
            f"{name}: model {expected[name]:#x}, RTL {actual[name]}"
            for name in expected
            if not actual[name].isdigit() or int(actual[name], 2) != expected[name]
        ]
        if wrong:
            progs = "\n  ".join(
                f"engine {e} at {p.origin}: {' '.join(f'{w:04x}' for w in p.words)} {p}" for e, p in self.programs.items()
            )
            raise AssertionError(self._where("RTL differs from the model\n  " + "\n  ".join(wrong)) + "\n  " + progs)

    def _cover(self, ins: Instr, pc_before: int) -> None:
        emu, cover = self.emu, self.coverage
        size = len(self.prog.words)
        name = describe(ins)
        cover[name] += 1
        stalled = name in STALLERS and size > 1 and emu.pc == pc_before
        if stalled:
            cover[name + " stalled"] += 1
        if name == "wait" and emu._escaped:
            cover["wait escaped"] += 1
        if name == "watch" and emu.watch_ticks == 0:  # it has ended
            cover["watch gave up" if emu.timed_out else "watch saw a change"] += 1
        if name == "crc":
            cover["crc ones" if ins.arg & isa.CRC_ONES else "crc zero"] += 1
        if ins.op == isa.OP_JMP:
            cond = "pin" if ins.cond & isa.COND_PIN else isa.CONDS[ins.cond]
            fall_through = emu.start if pc_before == emu.last else pc_before + 1
            if ins.arg != fall_through:  # otherwise taken and not taken look alike
                cover[f"jmp {cond} {'taken' if emu.pc == ins.arg else 'not taken'}"] += 1
            return
        if pc_before == emu.last and emu.pc == emu.start and size > 1 and not stalled:
            cover["wrap to the start"] += 1
        if ins.side:
            cover["side " + isa.LEVELS[ins.side - 1] + (" while stalled" if stalled else "")] += 1
        if ins.op in (isa.OP_OUT, isa.OP_PIN):
            pin = ins.arg & 0xF
            if pin >= 8 and (self.prog.opendrain >> (pin - 8)) & 1:
                cover["open-drain write"] += 1


def start_clock(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 20, unit="ns").start())  # 50 MHz


def load(name: str, clkdiv: int | None, defines: dict | None = None) -> Program:
    prog = assemble((ROOT / "sw" / "programs" / name).read_text(), defines)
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
@cocotb.parametrize(clkdiv=[None, 1], mode=[0, 1, 2, 3])
async def test_spi_controller(dut, clkdiv, mode):
    cs_bit, mosi_bit, miso_bit, sck_bit = 0, 1, 2, 3
    start_clock(dut)
    ls = Lockstep(dut, load("spi_controller.s", clkdiv, spi_controller_mode(mode)), label=f"spi_controller mode {mode}")
    await ls.reset_and_load()
    responses = bytes(range(0xA0, 0xA6))
    target = SpiTarget(responses, mode)
    sent = [bytes([0x9F]), bytes([0x00, 0x80, 0x01]), bytes([0xFF, 0x55])]
    for data in sent:
        ls.send(bytes([len(data) - 1]) + data)

    for _ in range(400):
        await ls.tick(uio=target.miso << miso_bit)
        cs = uio_drive(ls.emu, cs_bit)
        sck = uio_drive(ls.emu, sck_bit)
        target.step(1 if cs is None else cs, mode >> 1 if sck is None else sck, uio_drive(ls.emu, mosi_bit) or 0)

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


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_jtag(dut, clkdiv):
    tms_bit, tdi_bit, tdo_bit, tck_bit = 0, 1, 2, 3
    start_clock(dut)
    ls = Lockstep(dut, load("jtag.s", clkdiv), label="jtag")
    await ls.reset_and_load()
    a, b = Tap(0x2BADC0DF, user_length=20), Tap(0x1F00D5E1, ir_length=5)
    chain = TapChain(a, b)
    j = Jtag()
    j.reset()
    ids = j.dr_scan(0, 64)
    j.ir_scan((Tap.USER << 5) | 0b11111, 9)  # b in BYPASS, a selects USER
    j.dr_scan((0xC0FFE << 1) | 1, 21)
    back = j.dr_scan(0, 21)
    ls.send(j.commands())

    for _ in range(3000):
        tdo = 1 if chain.tdo is None else chain.tdo
        await ls.tick(uio=tdo << tdo_bit)
        tms, tdi, tck = (uio_drive(ls.emu, bit) for bit in (tms_bit, tdi_bit, tck_bit))
        chain.step(tck or 0, 1 if tms is None else tms, tdi or 0)
        if len(ls.received) == j.reply_length:
            break

    values = j.decode(bytes(ls.received))
    assert values[ids] == (0x2BADC0DF << 32) | 0x1F00D5E1
    assert values[back] >> 1 == 0xC0FFE
    assert a.state == b.state == "Run-Test/Idle"


# The programs below were written with the instruction set frozen. Their bus
# models count time in ticks of the program's own clock divider, so at
# clkdiv=1 they see the same protocol, only faster.


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_ws2812(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("ws2812.s", clkdiv), label="ws2812")
    await ls.reset_and_load()
    chain = Ws2812Chain(2, tick_ns=120)
    colours = [(0xFF, 0x00, 0x80), (0x01, 0xFE, 0x55)]
    ls.send(bytes(c for colour in colours for c in colour))
    for _ in range(80 * 6 + 500):  # the bits, then a 60 us reset
        await ls.tick()
        chain.step(ls.emu.uo_out & 1)
    assert chain.colours == colours


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_onewire(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("onewire.s", clkdiv), label="onewire")
    await ls.reset_and_load()
    device = OneWireDevice(0x1B81C, family=0x02, hold_us=15)
    bus = OneWireBus(device, tick_us=2.0)
    # READ ROM, with the CRC checked on the chip: a good ROM, then one with a bit wrong
    read_rom = onewire.RESET + onewire.touch(0x33) + onewire.CRC + onewire.touch(0xFF) * 8 + onewire.CRC
    good = device.rom
    for rom in (good, good[:7] + bytes([good[7] ^ 0x40])):
        device.rom = rom
        ls.received.clear()
        ls.send(read_rom)
        for _ in range(4000):
            await ls.tick(uio=bus.level())
            bus.step(uio_drive(ls.emu, 0) == 0)
            if len(ls.received) == 12:
                break
        assert onewire.present(ls.received[0])
        assert bytes(onewire.touched(r) for r in ls.received[3:11]) == rom
        assert onewire.crc_good(ls.received[11]) == (rom == good)


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_ps2_host(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("ps2_host.s", clkdiv), label="ps2_host")
    await ls.reset_and_load()
    device = Ps2Device(tick_us=1.0, half_us=30, send=b"\x1c\xf0")
    ls.send(b"\xed")  # a command, while the keyboard has keys to send
    for _ in range(5000):
        clk, data = device.lines()
        await ls.tick(uio=clk | (data << 1))
        device.step(uio_drive(ls.emu, 0) == 0, uio_drive(ls.emu, 1) == 0)
        if len(ls.received) == 3:
            break
    assert device.received == [0xED]
    assert sorted(ls.received) == sorted(b"\x1c\xf0\xfa")
    assert ls.emu.flags == 0


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_swd(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("swd.s", clkdiv), label="swd")
    await ls.reset_and_load()
    target = SwdTarget()
    ones = swd.drive((1 << 56) - 1, 56)
    stream = ones + swd.drive(swd.JTAG_TO_SWD, 16) + ones + swd.drive(0, 8)
    # Read DPIDR, write CTRL/STAT, read it back; the target always answers OK.
    stream += swd.drive(swd.request(swd.DP, True, swd.DPIDR), 8) + swd.read(4) + swd.read(34) + swd.drive(0, 8)
    stream += swd.drive(swd.request(swd.DP, False, swd.CTRL_STAT), 8) + swd.read(4)
    stream += swd.read(1) + swd.drive(0x5000_0000, 33) + swd.drive(0, 8)
    stream += swd.drive(swd.request(swd.DP, True, swd.CTRL_STAT), 8) + swd.read(4) + swd.read(34) + swd.drive(0, 8)
    ls.send(stream)
    for _ in range(4000):
        await ls.tick(uio=target.swdio() << 1)
        target.step(1 if uio_drive(ls.emu, 0) is None else uio_drive(ls.emu, 0), uio_drive(ls.emu, 1))
        if len(ls.received) == 14 and not ls.to_send and not ls.emu.tx_fifo:
            break
    assert target.transfers == [
        ("DP", "r", 0x0, target.dpidr, 1),
        ("DP", "w", 0x4, 0x5000_0000, 1),
        ("DP", "r", 0x4, 0xF000_0000, 1),
    ]
    assert swd.bits_of(bytes(ls.received[1:6]), 34) & 0xFFFF_FFFF == target.dpidr


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 2])  # its own is 1
async def test_usb_host(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("usb_host.s", clkdiv), label="usb_host")
    await ls.reset_and_load()
    device = UsbDevice(tick_ns=1000 / 48, rate=0.99, jitter_ns=40, reports=[b"\x00\x00\x04\x00\x00\x00\x00\x00"])

    async def tick(clear_flags: int = 0) -> None:
        dp, dm = device.lines()
        await ls.tick(uio=dp | (dm << 1), clear_flags=clear_flags)
        device.step(uio_drive(ls.emu, 0), uio_drive(ls.emu, 1))

    async def exchange(commands: bytes) -> tuple[bytes, int]:
        start = len(ls.received)
        ls.send(commands)
        for _ in range(100_000):
            await tick()
            if not ls.to_send and not ls.emu.tx_fifo and ls.emu.pc == ls.prog.origin and not ls.emu.delay:
                break
        for _ in range(64):  # four bit times
            await tick()
        flags = ls.emu.flags
        await tick(clear_flags=flags)
        return bytes(ls.received[start:]), flags

    host_ = usb.UsbHost()
    await usb.drive_async(host_.bus_reset(), exchange)
    assert await usb.drive_async(host_.get_descriptor(0, usb.DESC_DEVICE, 18), exchange) == USB_DEVICE_DESCRIPTOR
    await usb.drive_async(host_.set_address(0, 3), exchange)
    assert await usb.drive_async(host_.interrupt_in(3, 1), exchange) == b"\x00\x00\x04\x00\x00\x00\x00\x00"
    assert await usb.drive_async(host_.interrupt_in(3, 1), exchange) is None  # NAK
    assert device.address == 3 and device.missed_handshakes == 0
    device.unplug = True  # during the EOP of its next NAK: the bus stays in SE0
    try:
        await usb.drive_async(host_.interrupt_in(3, 1), exchange)
        raise AssertionError("an unplugged device was not reported")
    except usb.UsbError as error:
        assert "gone" in str(error)


@cocotb.test()
async def test_the_slowest_clock_divider(dut):
    """clkdiv at its largest, 65,536 clocks a tick, so that every bit of the divider counts and
    of its setting is set; then back to one clock a tick, which clears them again."""
    start_clock(dut)
    ls = Lockstep(dut, replace(assemble("pin toggle, uo0"), clkdiv=65536), label="slowest clock")
    await ls.reset_and_load()
    for _ in range(2):
        await ls.tick()
    assert ls.chip.uo_out & 1 == 0  # toggled twice
    e = ls.engine
    await ls.transaction(0, host.REG_CTRL, host.ctrl(stop=[e]))
    await ls.transaction(e, host.REG_CLKDIV_L, [0, 0])
    await ls.transaction(0, host.REG_CTRL, host.ctrl(start=[e]))
    ls.prog = replace(ls.prog, clkdiv=1)
    for _ in range(4):
        await ls.tick()


@cocotb.test()
async def test_usb_device(dut):
    """A low-speed USB device on two engines, usb_dev_rx.s and usb_dev.s, with pemu.usb_dev as their
    host, against a USB host model: enumeration (with the restart a new address needs), a NAK, a report."""
    start_clock(dut)
    ls = Lockstep(dut, {0: load("usb_dev_rx.s", None), 1: load("usb_dev.s", None)}, label="usb device")
    await ls.reset_and_load()
    chip = ls.chip
    usb_host = LowSpeedHost(tick_ns=1000 / 48, rate=1.004, jitter_ns=40, seed=3)
    function = usb_dev.UsbFunction({(1, 0): USB_DEVICE_DESCRIPTOR, (2, 0): USB_CONFIG_DESCRIPTOR})
    ops, outbox = deque(), deque(b"\x00")  # register writes to make; bytes for usb_dev.s (the address, 0)
    got = {0: bytearray(), 1: bytearray()}
    flags = 0

    def lines(driven) -> tuple[int, int]:
        oe, out = chip.uio_oe, chip.uio_out
        if driven is not None:
            assert not oe & 3, "the host and the device both drive the bus"
            return driven
        return tuple((out >> bit) & 1 if (oe >> bit) & 1 else idle for bit, idle in ((0, 0), (1, 1)))

    async def clock() -> None:
        nonlocal flags
        driven = usb_host.drive()
        dp, dm = lines(driven)
        chip.uio_in = dp | (dm << 1)
        dut.uio_in.value = chip.uio_in
        r, t = chip.engines[0], chip.engines[1]
        op, sel = None, False
        if ops:
            op, sel = ops.popleft(), True
        elif r.flags:
            flags |= r.flags
            op = ("write", 0, host.REG_FLAGS, r.flags)
        elif r.rx_fifo:  # the receiver's bytes before usb_dev.s's events
            op = ("read", 0, host.REG_FIFO)
        elif t.rx_fifo:
            op = ("read", 1, host.REG_FIFO)
        elif outbox and len(t.tx_fifo) < t.fifo_depth:
            op = ("write", 1, host.REG_FIFO, outbox.popleft())
        if op is None:
            await ls.idle(1)
        else:
            value = await ls.access(op, sel=sel)
            if sel:
                dut.bus_sel.value = 0
                chip.deselect()
            if op[0] == "read":
                got[op[1]].append(value)
        ls._compare()
        usb_host.step(*lines(driven))
        if chip.clocks % 16 == 0 and not ops:
            actions = function.take(bytes(got[0]), bytes(got[1]), flags)
            got[0].clear()
            got[1].clear()
            flags = 0
            for kind, arg in actions:
                if kind == "arm":
                    outbox.extend(arg)
                else:  # restart both engines, then the new address
                    ops.extend([("write", 0, host.REG_CTRL, host.ctrl(stop=[0, 1])[0]),
                                ("write", 0, host.REG_CLEAR, host.mask([0, 1])),
                                ("write", 0, host.REG_CTRL, host.ctrl(start=[0, 1])[0])])
                    outbox.clear()
                    outbox.append(arg)

    async def run(gen):
        usb_host.start(gen)
        while not usb_host.done:
            await clock()
        return usb_host.result

    await run(usb_host.bus_reset())
    assert await run(usb_host.get_descriptor(0, 1, 18)) == USB_DEVICE_DESCRIPTOR
    assert await run(usb_host.set_address(0, 3)) == "ACK"
    for _ in range(320):
        await clock()
    assert await run(usb_host.get_descriptor(3, 2, 9)) == USB_CONFIG_DESCRIPTOR[:9]
    assert await run(usb_host.set_configuration(3, 1)) == "ACK"
    assert await run(usb_host.interrupt_in(3, 1)) == "NAK"
    function.reports.append(b"\x00\x00\x04\x00\x00\x00\x00\x00")
    for _ in range(320):
        await clock()
    assert await run(usb_host.interrupt_in(3, 1)) == ("DATA0", b"\x00\x00\x04\x00\x00\x00\x00\x00")
    assert usb_host.timeouts == 0 and function.address == 3
    assert all(2.5 <= gap <= 3.5 for gap in usb_host.response_gaps)  # the host jitters


DALI_TICK_US = 1302 / 50  # the models count each engine tick as 26 us, whatever the clock divider


@cocotb.test()
@cocotb.parametrize(clkdiv=[1, 3])
async def test_dali_controller(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("dali.s", clkdiv), label="dali controller")
    await ls.reset_and_load()
    gear = [DaliGear(DALI_TICK_US, short_address=1, level=0x5A, reply_ms=10.4, rate=1.1, jitter_us=20, seed=1),
            DaliGear(DALI_TICK_US, short_address=2, level=0xA5, reply_ms=5.6, rate=0.9, seed=2)]

    async def exchange(command: bytes) -> bytes:
        start = len(ls.received)
        ls.send(command)
        for _ in range(3000):
            level = gear[0].drive() & gear[1].drive()
            await ls.tick(uio=level)
            chip = uio_drive(ls.emu, 0)
            bus = level & (1 if chip is None else chip)
            for g in gear:
                g.step(bus)
            if len(ls.received) >= start + 2:
                return bytes(ls.received[start:start + 2])
        raise AssertionError("no reply")

    async def send(*data):
        return await dali.drive_async(dali.Controller().send(*data), exchange)

    assert await send(dali.short(1), dali.QUERY_ACTUAL_LEVEL) == 0x5A  # answered at 10.4 ms, 10% fast
    assert await send(dali.short(2), dali.QUERY_ACTUAL_LEVEL) == 0xA5  # at 5.6 ms, 10% slow
    assert await send(dali.short(2, command=False), 0x0F) is None
    assert await send(dali.short(2), dali.QUERY_ACTUAL_LEVEL) == 0x0F
    assert await send(dali.BROADCAST, dali.QUERY_CONTROL_GEAR_PRESENT) is dali.GARBLED_REPLY  # both at once
    assert await send(0xC1, 0x00, 0x00) is None  # a 24-bit frame
    assert await send(dali.short(7), dali.QUERY_ACTUAL_LEVEL) is None  # nobody


@cocotb.test()
@cocotb.parametrize(clkdiv=[1, 3])
async def test_dali_gear(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("dali_gear.s", clkdiv), label="dali gear")
    await ls.reset_and_load()
    controller = DaliController(DALI_TICK_US, rate=1.08, jitter_us=20, seed=4, check_gear=False)
    other = DaliGear(DALI_TICK_US, short_address=6, level=0x11, reply_ms=9.0, check_controller=False)
    gear = dali.Gear(short_address=5)

    async def run(gen):
        controller.start(gen)
        while not controller.done:
            level = controller.drive() & other.drive()
            flags = ls.emu.flags
            await ls.tick(uio=level, clear_flags=flags)
            if flags & 1:
                gear.dropped()
            chip = uio_drive(ls.emu, 0)
            bus = level & (1 if chip is None else chip)
            controller.step(bus)
            other.step(bus)
            while len(ls.received) >= 2:
                ls.send(gear.take(bytes(ls.received[:2])))
                del ls.received[:2]
        return controller.result

    assert await run(controller.send(dali.short(5), dali.QUERY_CONTROL_GEAR_PRESENT)) == dali.YES
    assert await run(controller.send(dali.short(5, command=False), 0x77)) is None
    assert await run(controller.send(dali.short(5), dali.QUERY_ACTUAL_LEVEL)) == 0x77
    assert await run(controller.send(dali.short(6), dali.QUERY_ACTUAL_LEVEL)) == 0x11  # the other gear's
    assert await run(controller.send(0xC1, 0x01, 0x02)) is None  # a 24-bit frame, dropped
    assert await run(controller.send(dali.BROADCAST, dali.QUERY_CONTROL_GEAR_PRESENT)) == "garbled"
    assert await run(controller.send(dali.short(5, command=False), 0x21, gap_ms=2.4)) is None
    assert gear.level == 0x21
    assert all(5.5 <= d <= 10.5 for d in controller.reply_delays)


def can_frames_from(data: bytes, count: int) -> list:
    receiver = can.Receiver()
    receiver.take(b"", 0)
    receiver._bytes += data
    return [receiver._frame() for _ in range(count)]


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_can_rx(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("can_rx.s", clkdiv), label="can_rx")
    await ls.reset_and_load()
    ls.send(b"\x01")  # the constant it PEEKs
    frames = [can.Frame(0x123, b"\x01\x02\x03"), can.Frame(0x7FF, b"\xff" * 8), can.Frame(0, b"\x00" * 8),
              can.Frame(0x2AA, b"\x55", dlc=None), can.Frame(0x18FF1234, b"x", extended=True), can.Frame(0x40)]
    node, listener = CanNode(40, rate=1.003, jitter_ns=40, seed=1), CanNode(40, rate=0.998, name="listener")
    node.queue += frames
    for _ in range(25 * 130 * len(frames)):
        level = node.drive() & listener.drive()
        await ls.tick(uio=level)
        chip = uio_drive(ls.emu, 0)
        bus = level & (1 if chip is None else chip)
        node.step(bus)
        listener.step(bus)
    standard = [f for f in frames if not f.extended]
    assert node.sent == frames and node.errors == []
    # Its bytes, less the extended frame's two before it skipped it.
    data = bytes(ls.received)
    skipped_at = sum(len(f.data) + 6 for f in frames[:4])
    assert can_frames_from(data[:skipped_at] + data[skipped_at + 2 :], len(standard)) == standard


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_can_tx(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("can_tx.s", clkdiv), label="can_tx")
    await ls.reset_and_load()
    frames = [can.Frame(0x123, b"\x01\x02\x03"), can.Frame(0x7FF, b"\xff" * 8), can.Frame(0, b"\x00" * 8),
              can.Frame(0x1ABCDE5, extended=True, remote=True, dlc=4), can.Frame(0x18FF1234, b"\x11\x22", True)]
    node = CanNode(40, rate=0.997, jitter_ns=40, seed=2)
    for frame in frames:
        ls.send(can.tx_command(frame))
    for _ in range(25 * 140 * len(frames)):
        level = node.drive()
        await ls.tick(uio=level)
        chip = uio_drive(ls.emu, 0)
        node.step(level & (1 if chip is None else chip))
    assert node.received == frames and node.errors == []
    assert ls.emu.flags == can.FLAG_SENT


# --- random programs --------------------------------------------------------

# Everything the random programs must have exercised for the test to count.
REQUIRED = (
    ["jmp", "wait", "in", "out", "set", "pull", "push", "mov", "peek", "flag", "wait escaped"]
    + ["watch", "watch saw a change", "watch gave up", "in timeout", "crc zero", "crc ones"]
    + ["pin " + action for action in isa.PIN_ACTIONS]
    + [name + " stalled" for name in STALLERS]
    + ["jmp always taken"]
    + [
        f"jmp {cond} {way}"
        for cond in ("xz", "xdec", "yz", "ydec", "osr", "xney", "empty", "timeout", "crcok", "pin")
        for way in ("taken", "not taken")
    ]
    + ["side low", "side high", "side low while stalled", "side high while stalled", "open-drain write"]
    + ["write while full", "read while empty", "flag cleared by the host", "wrap to the start"]
)


def random_program(rng: random.Random) -> Program:
    """A program of random valid instructions, including the bits that instructions ignore."""
    crc32 = rng.random() < 0.25
    size = rng.randint(1, RANDOM_SIZE)
    words = []
    for _ in range(size):
        op = rng.choices(
            [isa.OP_JMP, isa.OP_WAIT, isa.OP_IN, isa.OP_OUT, isa.OP_PIN, isa.OP_SET, isa.OP_MISC, isa.OP_WATCH],
            weights=[4, 1, 2, 2, 2, 2, 4, 1],
        )[0]
        if op == isa.OP_JMP:
            cond = rng.choice(list(range(len(isa.CONDS))) + [isa.COND_PIN | rng.randrange(16)] * 2)
            ins = Instr(op, rng.randrange(size), cond=cond)
        else:
            arg = rng.randrange(256)
            if op == isa.OP_SET and rng.random() < 0.5:  # small counts, so that loops run out
                arg = (arg & 0x80) | rng.randrange(3)
            if op == isa.OP_MISC:
                sub = rng.choice([isa.MISC_PULL, isa.MISC_PUSH, isa.MISC_MOV, isa.MISC_PEEK, isa.MISC_FLAG, isa.MISC_CRC])
                arg = (sub << 4) | rng.randrange(16)
            ins = Instr(op, arg, delay=rng.choice([0, 0, 0, 1, 2, 7]), side=rng.randrange(3))
        words.append(isa.encode(ins))
    return Program(
        words,
        clkdiv=rng.choice([1, 1, 2, 3]),
        msb_first=rng.random() < 0.5,
        opendrain=rng.randrange(256),
        side_pin=rng.randrange(16),
        escape_pin=rng.randrange(16),
        escape_addr=rng.randrange(size),
        timeout=256 if rng.random() < 0.05 else rng.choice([1, 2, 3, 5, 8, 13]),  # 256 is written as 0
        crc_poly=isa.CRC32_POLY if crc32 else rng.choice([0xA001, 0x14, 0x8C, 0x4CD1, rng.randrange(1, 0x10000)]),
        crc_check=isa.CRC32_CHECK if crc32 else rng.choice([0, 0, 0xFFFF, rng.randrange(0x10000)]),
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
        prog = random_program(rng)
        ls = Lockstep(dut, prog, coverage, label=f"random program {index} (PEMU_SEED={seed})",
                      engine=rng.randrange(NUM_ENGINES), origin=rng.randrange(isa.PROG_SIZE - len(prog.words) + 1))
        await ls.reset_and_load()
        # Each program gets its own kind of host and pins: eager or slow to
        # write, eager or slow to read, pins that change often or rarely.
        write_rate = rng.choice([0.0, 0.02, 0.05, 0.4, 1.0])
        read_rate = rng.choice([0.02, 0.5, 1.0])
        pin_rate = rng.choice([0.1, 1.0])
        careless_rate = rng.choice([0.0, 0.0, 0.3])
        ui = uio = 0
        for _ in range(400):
            if len(ls.to_send) < 2 and rng.random() < write_rate:
                ls.send(bytes([rng.choice([0x00, 0xFF, rng.randrange(256)])]))
            if rng.random() < pin_rate:
                ui, uio = rng.randrange(256), rng.randrange(256)
            clear = rng.randrange(16) if rng.random() < 0.05 else 0
            if clear & ls.emu.flags:
                coverage["flag cleared by the host"] += 1
            await ls.tick(
                ui=ui, uio=uio, pop=rng.random() < read_rate, careless=rng.random() < careless_rate, clear_flags=clear
            )
        ticks += ls.ticks

    dut._log.info("%d random programs, %d ticks compared", count, ticks)
    for name in REQUIRED:
        dut._log.info("  %-28s %6d", name, coverage[name])
    missing = [name for name in REQUIRED if coverage[name] < 50]
    assert not missing, f"the random programs never exercised: {missing}"


@cocotb.test()
async def test_engine_started_just_after_a_write(dut):
    """An engine started on the clock after a word of its program is written.

    Program memory holds each write for a clock before it goes in, so this is
    when the engine's first word has to come from the held write if that write
    was to the first word, and from the memory if it was to any other word.
    The program is loaded, one word is written again (the first word, which
    was loaded with a different value, or the last word), and the engine is
    started on the very next clock.
    """
    start_clock(dut)
    for index in range(16):
        rng = random.Random(f"started after a write {index}")
        value = rng.randrange(isa.SET_MAX + 1)
        first, other = (isa.encode(Instr(isa.OP_SET, v)) for v in (value, value ^ 0x55))
        prog = random_program(rng)
        prog = replace(prog, clkdiv=1, words=[first] + prog.words[1:-1] + [other])
        rewrite_first = index % 2 == 0
        loaded = replace(prog, words=[other] + prog.words[1:]) if rewrite_first else prog
        ls = Lockstep(dut, loaded, label=f"started after a write {index}", engine=index % NUM_ENGINES,
                      origin=rng.randrange(isa.PROG_SIZE - len(prog.words) + 1))
        await ls.reset_and_load(start=False)
        address = ls.prog.origin if rewrite_first else ls.prog.last
        word = first if rewrite_first else other
        await ls.transaction(0, host.REG_PROG_ADDR, [address])
        await ls.transaction(0, host.REG_PROG_DATA, word.to_bytes(2, "big"))
        await ls.transaction(0, host.REG_CTRL, host.ctrl(start=[ls.engine]))
        ls.prog = ls.programs[ls.engine] = replace(ls.prog, words=prog.words)
        ls._compare()
        await ls.clock()
        assert ls.emu.x == value, ls._where("the model did not start with the first word")
        for _ in range(8):
            await ls.clock()


@cocotb.test()
async def test_watch_timeouts(dut):
    """WATCH at its longest timeout, 256 (written as 0), and next to it and at the shortest.

    The random programs' pins change too often for a long watch to give up.
    Each watch gives up twice on a still pin, then the pin changes.
    """
    start_clock(dut)
    for timeout in (256, 255, 1):
        prog = assemble(f".timeout {timeout}\ntop: watch ui0\nin timeout\npush\njmp top")
        ls = Lockstep(dut, prog, label=f"watch, timeout {timeout}")
        await ls.reset_and_load()
        for _ in range(2 * (timeout + 3)):
            await ls.tick()
        assert list(ls.received) == [0x80, 0xC0], ls._where("two watches should have given up")
        await ls.tick()  # the third watch's first tick: the pin is still low
        for _ in range(6):
            await ls.tick(ui=1)
        # A watch of one tick gives up on the tick it takes the level, so it cannot see a change.
        assert ls.received[2] == (0xE0 if timeout == 1 else 0x60), ls._where("the third watch")


# --- receive-side firmware ---------------------------------------------------


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_uart_rx(dut, clkdiv):
    start_clock(dut)
    ls = Lockstep(dut, load("uart_rx.s", clkdiv), label="uart_rx")
    await ls.reset_and_load()
    message = b"Hi\x00\xff\x55"
    for level in uart_line(message, start=20.5, gap=3.3):
        await ls.tick(ui=level << 3)
    assert bytes(ls.received) == message


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 3], mode=[0, 1, 2, 3])
async def test_spi_target(dut, clkdiv, mode):
    cs_bit, mosi_bit, miso_bit, sck_bit = 0, 1, 2, 3
    start_clock(dut)
    ls = Lockstep(dut, load("spi_target.s", clkdiv, spi_target_mode(mode)), label=f"spi_target mode {mode}")
    await ls.reset_and_load()
    sent = [bytes([0x9F, 0x00]), bytes([0x55])]
    replies = bytes([0xA0, 0x5A, 0xC3])
    ls.send(replies)

    miso_bits = []
    for cs, sck, mosi, sample in spi_controller_steps(sent, half=12, mode=mode):
        if sample:  # the sampling edge: the controller reads MISO as it is now
            level = uio_drive(ls.emu, miso_bit)
            miso_bits.append(1 if level is None else level)
        await ls.tick(uio=(cs << cs_bit) | (mosi << mosi_bit) | (sck << sck_bit))

    assert bytes(ls.received) == b"".join(sent)
    assert bytes(int("".join(map(str, miso_bits[i : i + 8])), 2) for i in range(0, 24, 8)) == replies


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 1])
async def test_i2c_target(dut, clkdiv):
    """The I2C target, fed what it saw when the controller firmware talked to it in the emulator."""
    from test_i2c_target import Link, read, write, WRITE

    link = Link()
    replies = b"\xc3\x3c"
    link.target.host_write(replies)
    link.transfer(write(WRITE, b"\x20\x55", stop=False) + read(2))
    assert bytes(link.received) == b"\x20\x55"

    start_clock(dut)
    ls = Lockstep(dut, load("i2c_target.s", clkdiv), label="i2c_target")
    await ls.reset_and_load()
    ls.send(replies)
    for scl, sda in link.target_inputs:
        await ls.tick(uio=(scl << 2) | (sda << 3))
    assert bytes(ls.received) == b"\x20\x55"
    assert not ls.to_send and not ls.emu.tx_fifo, "both bytes were read by the controller"


# --- several engines at once ---------------------------------------------------


@cocotb.test()
async def test_random_programs_on_four_engines(dut):
    """Four random programs at once, on shared pins, with a host feeding all of them."""
    start_clock(dut)
    seed = os.environ.get("PEMU_SEED", "1")
    count = max(1, int(os.environ.get("PEMU_RANDOM_PROGRAMS", "300")) // 10)
    coverage: Counter = Counter()
    for index in range(count):
        rng = random.Random(f"{seed}/four/{index}")
        programs = {e: random_program(rng) for e in range(NUM_ENGINES)}
        ls = Lockstep(dut, programs, label=f"four random programs {index} (PEMU_SEED={seed})")
        await ls.reset_and_load()
        for reg in (host.REG_LINK, host.REG_DECODE):  # half of them read what the decoder finds
            await ls.access(("write", rng.randrange(NUM_ENGINES), reg, rng.randrange(256)))
            for engine in range(NUM_ENGINES):
                await ls.access(("read", engine, reg))
        ui = uio = 0
        for _ in range(300):
            for e in range(NUM_ENGINES):
                if len(ls.outbox[e]) < 2 and rng.random() < 0.1:
                    ls.send(bytes([rng.randrange(256)]), engine=e)
            if rng.random() < 0.2:
                ui, uio = rng.randrange(256), rng.randrange(256)
            await ls.clock(ui, uio, half=rng.randrange(2) if rng.random() < 0.2 else None)
            coverage["the decoder shows a bit"] += ls.chip.decoder.shown
            engines = ls.chip.engines
            for name, bits in (("uo", [e.uo_out for e in engines]), ("uio", [e.uio_oe for e in engines])):
                if any(a & b for i, a in enumerate(bits) for b in bits[i + 1 :]):
                    coverage[f"two engines drive one {name} pin"] += 1
            if any(e.uio_oe & e.uio_out & other.uio_oe & ~other.uio_out for e in engines for other in engines):
                coverage["a uio pin driven high and low at once"] += 1
    dut._log.info("%d sets of four random programs: %s", count, dict(coverage))
    assert all(coverage[name] >= 50 for name in (
        "two engines drive one uo pin", "two engines drive one uio pin", "a uio pin driven high and low at once",
        "the decoder shows a bit"))


# --- Ethernet: the Manchester decoder, CRC-32 and the two programs ----------


@cocotb.test()
@cocotb.parametrize(jitter=[0, 13.5, 40])
async def test_manchester_decoder(dut, jitter):
    """The decoder alone, on frames whose edges are off by up to `jitter` ns. At 40 it often loses
    its place, which takes it through its rarest paths; it only has to do what the model does."""
    start_clock(dut)
    ls = Lockstep(dut, assemble("idle: jmp idle"), label="decoder")
    await ls.reset_and_load()
    await ls.access(("write", 0, host.REG_DECODE, 1))
    seen: Counter = Counter()
    for run in range(12):
        rng = random.Random(f"{jitter}/{run}")
        data = rng.randbytes(20)
        talker = EthernetTalker(ppm=rng.choice([-200, 0, 200]), jitter=jitter, idle=rng.randrange(2), rng=rng)
        end = talker.send(eth.PREAMBLE + data, at=400)
        time, bits = rng.uniform(0, 25), []
        while time < end + 500:
            time += 25
            half, full = talker.level(time - 12.5), talker.level(time)
            decoder = ls.chip.decoder
            changed, before = (half != decoder.last, full != half), decoder.carrier
            await ls.clock(full << 3, half=half)
            seen["a bit waited"] += decoder.waiting
            seen["carrier lost"] += before and not decoder.carrier
            seen["two edges in a clock"] += all(changed)
            if decoder.shown:
                bits.append(decoder.data)
        want = [(byte >> bit) & 1 for byte in data for bit in range(8)]
        if jitter < 14:
            assert "".join(map(str, want)) in "".join(map(str, bits))
    dut._log.info("jitter %s: %s", jitter, dict(seen))
    assert seen["carrier lost"] >= 12
    if jitter > 14:
        assert seen["a bit waited"] and seen["two edges in a clock"]
    # Off: it finds nothing and the programs read the pins again.
    await ls.access(("write", 0, host.REG_DECODE, 0xFE))
    for _ in range(40):
        await ls.clock(rng.randrange(256))


class EthernetCable:
    """The two pairs of a cable, a clock at a time, around the programs of a Lockstep."""

    TXD, TXEN = 1, 2  # bits of uo

    def __init__(self, ls: Lockstep, talker: EthernetTalker, phase: float = 3):
        self.ls, self.talker, self.time = ls, talker, phase
        self.listener = EthernetListener(25)

    async def clock(self) -> None:
        self.time += 25
        await self.ls.clock(self.talker.level(self.time) << 3, half=self.talker.level(self.time - 12.5))
        out = self.ls.chip.uo_out
        self.listener.step(int(bool(out & self.TXD)), int(bool(out & self.TXEN)))


def ethernet_frame(rng: random.Random, size: int = 64) -> bytes:
    return eth.build(b"\x02\0\0\0\0\x01", b"\x02\0\0\0\0\x02", 0x0800, rng.randbytes(size - 18))


@cocotb.test()
async def test_ethernet(dut):
    """A station: it receives a good and a damaged frame, waits for quiet, sends one, and jams on a collision."""
    TX, RX = 1, 2
    start_clock(dut)
    ls = Lockstep(dut, {TX: load("eth_tx.s", None), RX: load("eth_rx.s", None)}, label="ethernet")
    await ls.reset_and_load(start=False)
    for reg in (host.REG_CRC_POLY_L, host.REG_CRC_POLY_H, host.REG_CRC_CHECK_L, host.REG_CRC_CHECK_H):
        await ls.access(("write", RX, reg, 0x5A))  # CRC-32 takes no notice of these
    await ls.access(("write", 0, host.REG_DECODE, 1))
    await ls.transaction(0, host.REG_CTRL, host.ctrl(start=[TX, RX]))
    rng = random.Random(7)
    talker = EthernetTalker(ppm=100, jitter=10, rng=rng)
    good, bad, mine = ethernet_frame(rng), bytearray(ethernet_frame(rng)), ethernet_frame(rng, 70)
    bad[30] ^= 0x10
    end = talker.send(eth.PREAMBLE + good, at=500)
    end = talker.send(eth.PREAMBLE + bad, at=end + 9_300)
    cable = EthernetCable(ls, talker)
    chip = ls.chip

    async def until_flag(engine: int, clocks: int = 9_000) -> int:
        for _ in range(clocks):
            await cable.clock()
            if chip.engines[engine].flags:
                flags = chip.engines[engine].flags
                await ls.access(("write", engine, host.REG_FLAGS, flags), sel=False)
                cable.time += 25
                return flags
        raise AssertionError("no flag")

    for data, flag in ((good, eth.RX_GOOD), (bytes(bad), eth.RX_BAD)):
        flags = await until_flag(RX)
        for _ in range(8):
            await cable.clock()
        assert (bytes(ls.inbox[RX]), flags) == (data, flag)
        ls.inbox[RX].clear()

    ls.send(eth.to_send(mine), engine=TX)
    assert await until_flag(TX) == eth.TX_SENT
    for _ in range(20):
        await cable.clock()
    assert cable.listener.frames == [mine]
    assert cable.listener.starts[0] >= end - 300 + 9_600

    ls.send(eth.to_send(mine), engine=TX)
    talker.send(eth.PREAMBLE + good, at=cable.time + 14_000)  # the chip waits 9.7 us
    assert await until_flag(TX) == eth.TX_COLLISION
    for _ in range(40):
        await cable.clock()
    assert len(cable.listener.jammed) == 1 and cable.listener.frames == [mine]


@cocotb.test()
async def test_i2c_controller_and_target_on_one_chip(dut):
    """The I2C controller and target firmware talking to each other through the chip's own pins."""
    start_clock(dut)
    controller = load("i2c_controller.s", 10)
    ls = Lockstep(dut, {0: controller, 1: load("i2c_target.s", None)}, label="i2c pair")
    await ls.reset_and_load()
    ls.send(b"\xc3\x3c", engine=1)  # the target's answers to a read
    from test_i2c_target import read, write, WRITE

    frames = write(WRITE, b"\x20\x55", stop=False) + read(2)
    ls.send(b"".join(bytes([flags, data]) for data, flags in frames), engine=0)
    for _ in range(40000):
        await ls.clock(uio=0xFF)  # pull-ups
        assert not ls.chip.uio_oe & ls.chip.uio_out & 0b1100, "nothing may drive an I2C line high"
        if len(ls.inbox[0]) == 2 * len(frames):
            break
    assert bytes(ls.inbox[1]) == b"\x20\x55"
    assert bytes(ls.inbox[0][0::2]) == bytes([WRITE, 0x20, 0x55, WRITE | 1, 0xC3, 0x3C])


@cocotb.test()
async def test_debugging_a_bus(dut):
    """The I2C controller and target, the recorder and the fault injector, all on one chip's pins."""
    from pemu.debug import I2cLog, force_low, stretch
    from test_i2c_target import read, write, READ, WRITE

    start_clock(dut)
    names = ("i2c_controller.s", "i2c_target.s", "i2c_spy.s", "i2c_fault.s")
    ls = Lockstep(dut, {e: load(name, 13 if e == 0 else None) for e, name in enumerate(names)}, label="bus debugging")
    await ls.reset_and_load()
    ls.send(b"\xff\xff", engine=1)  # the target's answers to a read
    frames = write(WRITE, b"\x20\xff", stop=False) + read(2)
    plain = "S 50w+ 20+ ff+ S 50r+ ff+ ff- P"
    for command, text in (
        (b"", plain),
        (force_low(0x50, False, 2, 3), plain.replace("20+ ff+", "20+ f7+")),
        (force_low(0x50, True, 1, 0), plain.replace("50r+ ff+", "50r+ fe+")),
        (stretch(0x50, False, 1, 7, 20), plain),
        (force_low(0x50, False, 4, 0), plain),  # the transfer is over before that
        (force_low(0x51, False, 0, None), plain),  # and nothing has this address
    ):
        ls.send(command, engine=3)
        for engine in (0, 2):
            ls.inbox[engine].clear()
        ls.send(b"".join(bytes([flags, data]) for data, flags in frames), engine=0)
        ls.send(b"\xff\xff", engine=1)
        for _ in range(25000):
            await ls.clock(uio=0xFF)  # pull-ups
            assert not ls.chip.uio_oe & ls.chip.uio_out & 0b1100, "nothing may drive an I2C line high"
            if len(ls.inbox[0]) == 2 * len(frames) and ls.inbox[2].endswith(b"\x03"):
                break
        log = I2cLog()
        log.feed(bytes(ls.inbox[2]))
        assert str(log) == text
        assert log.events[-2] == (0xFF, False) and READ == 0xA1
    assert ls.chip.engines[3].flags == 0b11, "done, and too late"


@cocotb.test()
@cocotb.parametrize(clkdiv=[None, 3])
async def test_edges(dut, clkdiv):
    """The timer of unknown lines, on levels of random lengths."""
    from pemu.debug import levels

    start_clock(dut)
    ls = Lockstep(dut, load("edges.s", clkdiv), label="edges")
    await ls.reset_and_load()
    rng = random.Random("edges")
    lengths = [rng.choice([rng.randrange(6, 40), rng.randrange(6, 700), rng.randrange(250, 270)]) for _ in range(60)]
    for n, length in enumerate([5, *lengths, 20]):
        for _ in range(length):
            await ls.tick(ui=((n + 1) & 1) << 3)
    found = levels(bytes(ls.received), tick_ns=1)
    assert len(found) == len(lengths)
    assert all(abs(a - b) <= 5 for a, b in zip(lengths, found))


@cocotb.test()
async def test_four_protocols_at_once(dut):
    """UART out and back in, an SPI controller and WS2812 LEDs, each on its own engine."""
    start_clock(dut)
    uart_tx, uart_rx = load("uart_tx.s", 6), load("uart_rx.s", 6)
    spi, leds = load("spi_controller.s", 2), load("ws2812.s", None)
    ls = Lockstep(dut, {0: uart_tx, 1: uart_rx, 2: spi, 3: leds}, label="four protocols")
    await ls.reset_and_load()
    target = SpiTarget(b"\xa0\xa1")
    chain = Ws2812Chain(1, tick_ns=20)
    ls.send(b"Hi", engine=0)
    ls.send(b"\x01\x9f\x00", engine=2)
    ls.send(b"\x12\x34\x56", engine=3)
    ui = uio = 0
    for _ in range(8000):
        await ls.clock(ui, uio)
        chip = ls.chip
        ui = ((chip.uo_out >> 4) & 1) << 3  # UART TX looped back to UART RX
        cs = uio_drive(chip, 0)
        sck = uio_drive(chip, 3)
        target.step(1 if cs is None else cs, sck or 0, uio_drive(chip, 1) or 0)
        uio = target.miso << 2
        chain.step(chip.uo_out & 1)
    # The receiver starts with the transmitter, so it sees the line rise from low first.
    assert bytes(ls.inbox[1]).endswith(b"Hi")
    assert bytes(ls.inbox[2]) == b"\xa0\xa1"
    assert target.transactions == [b"\x9f\x00"]
    assert chain.colours == [(0x12, 0x34, 0x56)]
