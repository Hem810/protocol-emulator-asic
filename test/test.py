# SPDX-License-Identifier: Apache-2.0
"""End-to-end tests of the chip through its pins.

A host drives the SPI interface on ui[5..7] / uo[7]: it loads firmware, starts
it and exchanges FIFO bytes. Device models are attached to the program's pins.
Only the chip's ports are used, so the same tests run on the gate-level netlist.
"""

import random
import sys
from pathlib import Path

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ClockCycles, FallingEdge, Timer
from cocotb.utils import get_sim_time

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "sw"), str(ROOT / "sw" / "tests")]

import test_i2c_target as i2c_link  # noqa: E402
from bus_models import (  # noqa: E402
    CanNode,
    DaliGear,
    EthernetListener,
    EthernetTalker,
    I2cTarget,
    OneWireBus,
    OneWireDevice,
    Ps2Device,
    SpiTarget,
    SwdTarget,
    Tap,
    TapChain,
    USB_DEVICE_DESCRIPTOR,
    LowSpeedHost,
    UsbDevice,
    Ws2812Chain,
    set_uio_in,
    spi_controller_steps,
    uio_drive,
)
from pemu import can, dali, debug, eth, onewire, swd, usb, usb_dev  # noqa: E402
from pemu import host  # noqa: E402
from pemu.asm import assemble  # noqa: E402
from pemu.emu import Emu  # noqa: E402
from pemu.jtag import Jtag  # noqa: E402
from test_i2c import ADDR, REGISTER_READ  # noqa: E402
from test_spi import mode_defines as spi_controller_mode  # noqa: E402

CS_N, SCK, MOSI = 5, 6, 7  # ui_in bits of the host SPI
MISO = 7  # uo_out bit of the host SPI
HANDSHAKE = 3  # uo_out bit of the wide link
UART_TX = 4  # uo_out bit, as in uart_tx.s
UART_RX = 3  # ui_in bit, as in uart_rx.s

ECHO = "loop: pull\nmov isr, osr\npush\njmp loop"  # returns every byte it is sent


def firmware(name: str, defines: dict | None = None):
    return assemble((ROOT / "sw" / "programs" / name).read_text(), defines)


class Chip:
    """The chip as its host sees it."""

    def __init__(self, dut, half_ns: int = 170):
        self.dut = dut
        self.half_ns = half_ns  # half an SCK period; not a multiple of the 20 ns clock on purpose
        self.ui = 1 << CS_N  # CS idles high
        self.layout = host.Layout()  # where each engine's program sits

    def _ui(self, bit: int, value: int) -> None:
        self.ui = (self.ui & ~(1 << bit)) | (value << bit)
        self.dut.ui_in.value = self.ui

    async def reset(self, clock_ns: int = 20) -> None:
        dut = self.dut
        cocotb.start_soon(Clock(dut.clk, clock_ns, unit="ns").start())  # 50 MHz, unless told otherwise
        dut.ena.value = 1
        dut.ui_in.value = self.ui
        dut.uio_in.value = 0
        dut.rst_n.value = 0
        await ClockCycles(dut.clk, 10)
        dut.rst_n.value = 1
        await ClockCycles(dut.clk, 2)

    async def transfer(self, data: bytes, stall: tuple[int, int] | None = None, abort_after: int | None = None) -> bytes:
        """One SPI transaction; returns what came back on MISO.

        stall=(bits, clocks) pauses for `clocks` after that many bits.
        abort_after=bits raises CS early, in the middle of a byte.
        """
        half = self.half_ns
        self._ui(CS_N, 0)
        await Timer(half, unit="ns")
        reply = bytearray()
        bits = 0
        for byte in data:
            value = 0
            for bit in range(7, -1, -1):
                if bits == abort_after:
                    break
                self._ui(MOSI, (byte >> bit) & 1)
                await Timer(half, unit="ns")
                value = (value << 1) | ((int(self.dut.uo_out.value) >> MISO) & 1)
                self._ui(SCK, 1)
                await Timer(half, unit="ns")
                self._ui(SCK, 0)
                bits += 1
                if stall and bits == stall[0]:
                    await ClockCycles(self.dut.clk, stall[1])
            reply.append(value)
        await Timer(half, unit="ns")
        self._ui(CS_N, 1)
        await Timer(2 * half, unit="ns")
        return bytes(reply)

    # --- the wide link: four bits of a data byte per SCK

    async def open(self, command: int) -> None:
        """Start a transaction: CS falls and the command byte goes in, one bit at a time."""
        self._ui(CS_N, 0)
        await Timer(self.half_ns, unit="ns")
        for bit in range(7, -1, -1):
            self._ui(MOSI, (command >> bit) & 1)
            await Timer(self.half_ns, unit="ns")
            self._ui(SCK, 1)
            await Timer(self.half_ns, unit="ns")
            self._ui(SCK, 0)

    async def close(self) -> None:
        await Timer(self.half_ns, unit="ns")
        self._ui(CS_N, 1)
        await Timer(2 * self.half_ns, unit="ns")

    async def wide(self, byte: int = 0, wait: bool = False) -> tuple[int, int]:
        """One data byte each way; returns what came back and the handshake that came with it.

        With `wait`, SCK stays low until the handshake says that there is room for the byte.
        """
        got = ready = 0
        for shift in (4, 0):
            nibble = (byte >> shift) & 0xF
            self.ui = (self.ui & ~0x87) | ((nibble & 8) << (MOSI - 3)) | (nibble & 7)
            self.dut.ui_in.value = self.ui
            await Timer(self.half_ns, unit="ns")
            out = int(self.dut.uo_out.value)
            if shift:
                while wait and not (out >> HANDSHAKE) & 1:
                    await Timer(50, unit="ns")
                    out = int(self.dut.uo_out.value)
                ready = (out >> HANDSHAKE) & 1
            got |= (out >> 4) << shift
            self._ui(SCK, 1)
            await Timer(self.half_ns, unit="ns")
            self._ui(SCK, 0)
        return got, ready

    async def wide_transfer(self, data: bytes) -> list[tuple[int, int]]:
        """A transaction on the wide link; `data` is the command and the data bytes."""
        await self.open(data[0])
        got = [await self.wide(byte) for byte in data[1:]]
        await self.close()
        return got

    async def status(self, engine: int = 0) -> host.Status:
        return host.parse_status((await self.transfer(host.read(host.REG_STATUS, 1, engine)))[1])

    async def summary(self) -> host.Summary:
        """The byte that comes back during any command byte."""
        return host.parse_summary((await self.transfer(host.read(host.REG_ID, 0)))[0])

    async def load(self, prog, engine: int = 0) -> None:
        """Halt the engine, empty its FIFOs and load `prog` on it, in blocks no other program uses."""
        for transaction in self.layout.load(engine, prog):
            await self.transfer(transaction)

    async def run(self, *engines: int) -> None:
        await self.transfer(host.write(host.REG_CTRL, host.ctrl(start=engines)))

    async def start(self, prog, engine: int = 0) -> None:
        """Load `prog` on an engine and run it."""
        await self.load(prog, engine)
        await self.run(engine)

    async def drain(self, engine: int = 0) -> bytes:
        """What the engine's RX FIFO holds now, for a program that cannot wait for its host."""
        level = (await self.status(engine)).rx_level
        assert level < host.FIFO_DEPTH, "a full FIFO may have lost something"
        return (await self.transfer(host.read(host.REG_FIFO, level, engine)))[1:] if level else b""

    async def exchange(self, send: bytes, expect: int, engine: int = 0) -> bytes:
        """Feed `send` to an engine's program and collect `expect` bytes from it, as the FIFOs allow."""
        to_send = bytearray(send)
        received = bytearray()
        for _ in range(800):
            if not to_send and len(received) == expect:
                return bytes(received)
            status = await self.status(engine)
            if to_send and status.tx_room:
                chunk = bytes(to_send[: status.tx_room])
                del to_send[: len(chunk)]
                await self.transfer(host.write(host.REG_FIFO, chunk, engine))
            want = min(status.rx_level, expect - len(received))
            if want:
                received += (await self.transfer(host.read(host.REG_FIFO, want, engine)))[1:]
        raise AssertionError(
            f"gave up with {len(to_send)} bytes unsent and {len(received)} of {expect} received: {bytes(received).hex(' ')}"
        )


# --- things attached to the program's pins ---------------------------------


async def uart_receive(dut, count: int, clocks_per_bit: int) -> bytes:
    """Decode `count` 8N1 bytes from the UART TX pin, sampling mid-bit."""

    def tx() -> int:
        return (int(dut.uo_out.value) >> UART_TX) & 1

    while not tx():  # the pin is low until the program starts
        await FallingEdge(dut.clk)
    data = bytearray()
    for _ in range(count):
        while tx():
            await FallingEdge(dut.clk)
        await ClockCycles(dut.clk, clocks_per_bit // 2)
        assert tx() == 0, "start bit did not hold low"
        byte = 0
        for bit in range(8):
            await ClockCycles(dut.clk, clocks_per_bit)
            byte |= tx() << bit
        await ClockCycles(dut.clk, clocks_per_bit)
        assert tx() == 1, "stop bit is not high"
        data.append(byte)
    return bytes(data)


def uio_level(dut, bit: int, pull: int) -> int:
    """Level on uio[bit]; `pull` when the chip is not driving it."""
    if (int(dut.uio_oe.value) >> bit) & 1:
        return (int(dut.uio_out.value) >> bit) & 1
    return pull


async def attach_spi_target(dut, target: SpiTarget) -> None:
    """SPI device on uio[0..3] (CS, MOSI, MISO, SCK), with a pull-up on CS and SCK pulled to its idle level."""
    while True:
        await FallingEdge(dut.clk)
        target.step(uio_level(dut, 0, 1), uio_level(dut, 3, target.cpol), uio_level(dut, 1, 0))
        dut.uio_in.value = target.miso << 2


async def attach_jtag_chain(dut, chain: TapChain) -> None:
    """JTAG chain on uio[0..3] (TMS, TDI, TDO, TCK), with a pull-up on TMS and on TDO."""
    while True:
        await FallingEdge(dut.clk)
        chain.step(uio_level(dut, 3, 0), uio_level(dut, 0, 1), uio_level(dut, 1, 0))
        dut.uio_in.value = (1 if chain.tdo is None else chain.tdo) << 2


async def attach_ws2812(dut, chain: Ws2812Chain) -> None:
    """WS2812 LEDs on uo[0]."""
    while True:
        await FallingEdge(dut.clk)
        chain.step(int(dut.uo_out.value) & 1)


async def attach_onewire(dut, bus: OneWireBus) -> None:
    """1-Wire bus on uio[0], with a pull-up."""
    while True:
        await FallingEdge(dut.clk)
        bus.step(uio_level(dut, 0, 1) == 0)
        dut.uio_in.value = bus.level()


async def attach_ps2(dut, device: Ps2Device) -> None:
    """PS/2 device on uio[0] (CLK) and uio[1] (DATA), with pull-ups."""
    while True:
        await FallingEdge(dut.clk)
        device.step(uio_level(dut, 0, 1) == 0, uio_level(dut, 1, 1) == 0)
        clk, data = device.lines()
        dut.uio_in.value = clk | (data << 1)


async def attach_swd(dut, target: SwdTarget) -> None:
    """SWD target on uio[0] (SWCLK) and uio[1] (SWDIO), with a pull-up on SWDIO."""
    while True:
        await FallingEdge(dut.clk)
        driven = (int(dut.uio_oe.value) >> 1) & 1
        target.step(uio_level(dut, 0, 1), (int(dut.uio_out.value) >> 1) & 1 if driven else None)
        dut.uio_in.value = target.swdio() << 1


async def attach_usb(dut, device: UsbDevice) -> None:
    """Low-speed USB device on uio[0] (D+) and uio[1] (D-): its pull-up on D-, and pull-downs."""
    while True:
        await FallingEdge(dut.clk)
        oe, out = int(dut.uio_oe.value), int(dut.uio_out.value)
        device.step(*[(out >> bit) & 1 if (oe >> bit) & 1 else None for bit in (0, 1)])
        dp, dm = device.lines()
        dut.uio_in.value = dp | (dm << 1)


def usb_link(chip: "Chip", bit_clocks: int):
    """exchange(commands) for pemu.usb, over SPI: keep the FIFOs moving until the commands are
    taken (and, if there is a RECEIVE among them, until a flag is up), then a few bit times more."""

    async def exchange(commands: bytes) -> tuple[bytes, int]:
        to_send, received = bytearray(commands), bytearray()
        reply = usb.expects_reply(commands)
        for _ in range(2000):
            status = await chip.status()
            if to_send and status.tx_room:
                chunk = bytes(to_send[: status.tx_room])
                del to_send[: len(chunk)]
                await chip.transfer(host.write(host.REG_FIFO, chunk))
            if status.rx_level:
                received += (await chip.transfer(host.read(host.REG_FIFO, status.rx_level)))[1:]
            if not to_send and status.tx_level == 0 and (status.flagged or not reply):
                break
        else:
            raise AssertionError("the firmware never finished the commands")
        await ClockCycles(chip.dut.clk, 30 * bit_clocks)  # a handshake, or the last EOP
        status = await chip.status()
        if status.rx_level:
            received += (await chip.transfer(host.read(host.REG_FIFO, status.rx_level)))[1:]
        flags = (await chip.transfer(host.read(host.REG_FLAGS, 1)))[1]
        await chip.transfer(host.write(host.REG_FLAGS, [flags]))
        return bytes(received), flags

    return exchange


async def attach_can(dut, *nodes: CanNode) -> None:
    """A CAN bus on uio[0] with a pull-up and model nodes on it; the chip pulls it low or lets
    go. uio[1] reads back as the chip drives it (TXING, between its two engines)."""
    while True:
        await FallingEdge(dut.clk)
        level = 1
        for node in nodes:
            level &= node.drive()
        bus = level & uio_level(dut, 0, 1)
        for node in nodes:
            node.step(bus)
        dut.uio_in.value = bus | (uio_level(dut, 1, 0) << 1)


async def attach_i2c_target(dut, target: I2cTarget) -> None:
    """I2C device on uio[2] (SCL) and uio[3] (SDA), with pull-ups."""

    def bus() -> list[int]:
        levels = []
        for bit, target_low in ((2, target.scl_low), (3, target.sda_low)):
            assert not (uio_level(dut, bit, 0) == 1), "the chip must never drive an I2C line high"
            levels.append(0 if target_low else uio_level(dut, bit, 1))
        return levels

    while True:
        await FallingEdge(dut.clk)
        target.step(*bus())
        scl, sda = bus()
        dut.uio_in.value = (scl << 2) | (sda << 3)


# --- the host interface -------------------------------------------------------


@cocotb.test(timeout_time=5, timeout_unit="ms")
@cocotb.parametrize(half_ns=[90, 170, 1000])
async def test_link(dut, half_ns):
    chip = Chip(dut, half_ns)
    await chip.reset()

    # SUMMARY comes back during the command byte, then the register.
    assert await chip.transfer(host.read(host.REG_ID, 1)) == bytes([0x00, host.ID])
    # ID is above PROG_DATA, so the register number stays put.
    assert await chip.transfer(host.read(host.REG_ID, 3)) == bytes([0x00, host.ID, host.ID, host.ID])
    # A transaction cut short in the middle of a byte does not upset the next one.
    await chip.transfer(host.write(host.REG_CTRL, host.ctrl(start=[0])), abort_after=13)
    assert await chip.transfer(host.read(host.REG_ID, 1)) == bytes([0x00, host.ID])


@cocotb.test(timeout_time=5, timeout_unit="ms")
@cocotb.parametrize(half_ns=[80, 90, 170])
async def test_wide_link(dut, half_ns):
    chip = Chip(dut, half_ns)
    await chip.reset()
    await chip.start(assemble(ECHO), engine=2)
    # The write that turns it on still has its data one bit at a time; what follows has not.
    await chip.transfer(host.write(host.REG_LINK, [host.LINK_WIDE] * 2))
    assert await chip.wide_transfer(host.read(host.REG_ID, 2)) == [(host.ID, 0)] * 2
    assert await chip.wide_transfer(host.read(host.REG_LINK, 1)) == [(1, 0)]

    # Several registers in a row, and the byte's two halves in the right order
    settings = [0xA1, 0x92, 0x35, 0x5A, 0x06, 0xC7]
    await chip.wide_transfer(host.write(host.REG_CLKDIV_L, settings, engine=1))
    assert [byte for byte, _ in await chip.wide_transfer(host.read(host.REG_CLKDIV_L, 6, engine=1))] == settings

    # Reading FIFO: the handshake says which bytes are real.
    data = bytes([0x0F, 0xE1, 0x5A])
    await chip.wide_transfer(host.write(host.REG_FIFO, data, engine=2))
    await ClockCycles(dut.clk, 40)
    assert await chip.wide_transfer(host.read(host.REG_FIFO, 5, engine=2)) == [(b, 1) for b in data] + [(0, 0)] * 2

    # Writing FIFO: it says whether there is room; engine 1 is halted and takes four.
    sent = await chip.wide_transfer(host.write(host.REG_FIFO, bytes(range(1, 7)), engine=1))
    assert [ready for _, ready in sent] == [1, 1, 1, 1, 0, 0]

    # Cut short after half a byte: nothing is written, and the next transaction is whole.
    await chip.open(host.write(host.REG_CLKDIV_L, [], engine=1)[0])
    chip.ui |= 0x87
    dut.ui_in.value = chip.ui
    await Timer(half_ns, unit="ns")
    chip._ui(SCK, 1)
    await Timer(half_ns, unit="ns")
    chip._ui(SCK, 0)
    await chip.close()
    assert (await chip.wide_transfer(host.read(host.REG_CLKDIV_L, 1, engine=1)))[0][0] == 0xA1

    # And off again
    await chip.wide_transfer(host.write(host.REG_LINK, [0]))
    assert await chip.transfer(host.read(host.REG_ID, 1)) == bytes([0b0000, host.ID])


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_settings(dut):
    chip = Chip(dut)
    await chip.reset()
    chip.layout.place(0, assemble(ECHO))  # block 0 is in use, so engine 2's program goes after it
    prog = firmware("i2c_target.s")  # it uses every setting but the v4 ones, which are set here
    prog.timeout, prog.crc_poly, prog.crc_check = 21, 0xA001, 0xB001
    await chip.load(prog, engine=2)
    placed = chip.layout.programs[2]
    assert (placed.origin, placed.last) == (32, 32 + len(prog.words) - 1)  # blocks 1 and 2
    # CLKDIV low and high, PINCFG, OPENDRAIN, ESC_PIN, ESC_ADDR, START, LAST,
    # CRC_POLY low and high, CRC_CHECK low and high, TIMEOUT
    expected = [1, 0, 0x10, 0x0C, 11, placed.escape_addr, placed.origin, placed.last, 0x01, 0xA0, 0x01, 0xB0, 21]
    assert expected == host.settings(placed)
    assert list(await chip.transfer(host.read(host.REG_CLKDIV_L, 13, engine=2))) == [0x00] + expected

    # While an engine runs, its settings cannot be changed; another engine's can.
    await chip.run(2)
    await chip.transfer(host.write(host.REG_CLKDIV_L, [0xA1, 0xA2, 0x05, 0xA4, 0x06, 0x07, 0x08, 0x09, 1, 2, 3, 4, 5], engine=2))
    assert list(await chip.transfer(host.read(host.REG_CLKDIV_L, 13, engine=2))) == [0x00] + expected
    await chip.transfer(host.write(host.REG_CLKDIV_L, [0xA1, 0xA2, 0xF5], engine=3))
    assert list(await chip.transfer(host.read(host.REG_CLKDIV_L, 3, engine=3))) == [0x00, 0xA1, 0xA2, 0x35]
    # CTRL holds the run bits; blocks 1 and 2 belong to engine 2, the rest to engine 0.
    assert list(await chip.transfer(host.read(host.REG_CTRL, 4))) == [0x00, 0b0100, 0, 0b00_10_10_00, 0]
    # STATUS, then FIFO, which stays put.
    assert list(await chip.transfer(host.read(host.REG_STATUS, 3, engine=2))) == [0x00, 0x80, 0x00, 0x00]


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_fifo_echo(dut):
    chip = Chip(dut)
    await chip.reset()
    await chip.start(assemble(ECHO))
    data = bytes([0x00, 0xFF, 0x5A, 0xC3, 0x01, 0x80, 0x7E])
    assert await chip.exchange(data, len(data)) == data


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_fifo_limits(dut):
    chip = Chip(dut)
    await chip.reset()
    await chip.load(assemble(ECHO), engine=1)  # loaded, not running

    await chip.transfer(host.write(host.REG_FIFO, b"\x11\x22\x33\x44\x55\x66", engine=1))  # only four fit
    assert await chip.status(1) == host.Status(run=False, rx_level=0, tx_level=4)
    # Reading the empty RX FIFO returns zeros and changes nothing.
    assert await chip.transfer(host.read(host.REG_FIFO, 2, engine=1)) == bytes([0x00, 0x00, 0x00])
    assert await chip.status(1) == host.Status(run=False, rx_level=0, tx_level=4)

    await chip.run(1)
    assert await chip.exchange(b"", 4, engine=1) == b"\x11\x22\x33\x44"

    # CLEAR empties both FIFOs of the engines it names.
    await chip.transfer(host.write(host.REG_CTRL, host.ctrl(stop=[1])))
    await chip.transfer(host.write(host.REG_FIFO, b"\xaa\xbb", engine=1))
    assert (await chip.status(1)).tx_level == 2
    await chip.transfer(host.write(host.REG_CLEAR, [0b1101]))
    assert await chip.status(1) == host.Status(run=False, rx_level=0, tx_level=2)
    await chip.transfer(host.write(host.REG_CLEAR, [0b0010]))
    assert await chip.status(1) == host.Status(run=False, rx_level=0, tx_level=0)


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_byte_arriving_during_an_empty_read_is_not_lost(dut):
    chip = Chip(dut)
    await chip.reset()
    await chip.start(assemble(".clkdiv 2000\n" + ECHO), engine=3)  # takes thousands of clocks to echo
    await chip.transfer(host.write(host.REG_FIFO, b"\x77", engine=3))

    # Start reading while the RX FIFO is still empty, then stall in the middle
    # of the byte until the program has pushed its reply.
    reply = await chip.transfer(host.read(host.REG_FIFO, 1, engine=3), stall=(12, 10000))
    assert reply[1] == 0x00, "the FIFO was empty when the read began"

    assert (await chip.status(3)).rx_level == 1, "the byte must still be there"
    assert (await chip.transfer(host.read(host.REG_FIFO, 1, engine=3)))[1] == 0x77


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_a_running_programs_blocks_cannot_be_written(dut):
    chip = Chip(dut)
    await chip.reset()
    chip.layout.place(0, assemble(ECHO))
    await chip.start(assemble(ECHO), engine=2)  # in block 1
    await chip.transfer(host.write(host.REG_PROG_ADDR, [32] + [0x00] * 8))  # must be ignored
    assert (await chip.transfer(host.read(host.REG_PROG_ADDR, 1)))[1] == 32, "and the address does not move"
    assert await chip.exchange(b"\x42\x99", 2, engine=2) == b"\x42\x99"


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_half_an_instruction_is_dropped(dut):
    chip = Chip(dut)
    await chip.reset()
    await chip.transfer(host.write(host.REG_PROG_DATA, [0xAA]))  # one byte of an instruction, then CS rises
    await chip.start(assemble(ECHO))  # its first byte must start a new instruction
    assert await chip.exchange(b"\x42", 1) == b"\x42"


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_flags(dut):
    chip = Chip(dut)
    await chip.reset()
    await chip.start(assemble("flag 0\nflag 2\nhalt: jmp halt"), engine=1)
    await ClockCycles(dut.clk, 10)

    assert (await chip.status(1)).flagged
    assert await chip.transfer(host.read(host.REG_FLAGS, 1, engine=1)) == bytes([0x20, 0b0101])  # SUMMARY, then FLAGS
    await chip.transfer(host.write(host.REG_FLAGS, [0b0001], engine=1))  # writing 1 clears that flag only
    assert (await chip.transfer(host.read(host.REG_FLAGS, 1, engine=1)))[1] == 0b0100
    assert await chip.summary() == host.Summary(rx_ready=0, flagged=0b0010)

    await chip.transfer(host.write(host.REG_CLEAR, [0b0010]))  # so does emptying the FIFOs
    assert await chip.transfer(host.read(host.REG_FLAGS, 1, engine=1)) == bytes([0x00, 0x00])


PINS = "\n".join(
    [".order lsb",
     "; Every pin both ways, so that every bit of the top level's wiring is used: a command byte",
     "; of 1 reads ui[0..7] and uio[0..7], 2 drives uo[0..6] and uio[0..7] from the next two",
     "; bytes, and anything else lets the uio pins go.",
     "loop: pull", "jmp osr, read", "jmp osr, drive"]
    + [f"pin float, uio{n}" for n in range(8)] + ["jmp loop"]
    + ["read: in ui0"] + [f"in ui{n}" for n in range(1, 8)] + ["push"] + [f"in uio{n}" for n in range(8)]
    + ["push", "jmp loop"]
    + ["drive: pull"] + [f"out uo{n}" for n in range(7)] + ["pull"] + [f"out uio{n}" for n in range(8)]
    + ["jmp loop"])


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def test_every_pin_both_ways(dut):
    """Each input bit read and each output bit driven, high then low, through the top level and
    its input synchronisers; and a flag from each of the four engines in the summary byte."""
    chip = Chip(dut)
    await chip.reset()
    await chip.start(assemble(PINS), engine=0)
    walk = [1 << n for n in range(8)] + [0xFF ^ (1 << n) for n in range(8)] + [0]

    for pattern in walk:  # ui[0..4]: ui[5..7] carry the SPI
        for bit in range(5):
            chip._ui(bit, (pattern >> bit) & 1)
        ui, _ = await chip.exchange(b"\x01", 2)
        assert ui & 0x1F == pattern & 0x1F, f"ui[0..4] {pattern & 0x1F:05b} read as {ui & 0x1F:05b}"
    for pattern in walk:
        dut.uio_in.value = pattern
        _, uio = await chip.exchange(b"\x01", 2)
        assert uio == pattern, f"uio {pattern:08b} read as {uio:08b}"
    dut.uio_in.value = 0
    for pattern in walk:
        await chip.exchange(bytes([2, pattern & 0x7F, pattern]), 0)
        await ClockCycles(dut.clk, 40)
        assert int(dut.uo_out.value) & 0x7F == pattern & 0x7F
        assert (int(dut.uio_out.value), int(dut.uio_oe.value)) == (pattern, 0xFF)
    await chip.exchange(b"\x00", 0)
    await ClockCycles(dut.clk, 40)
    assert int(dut.uio_oe.value) == 0

    for engine in (1, 2, 3):
        await chip.start(assemble(f"flag {engine}\nhalt: jmp halt"), engine=engine)
    await ClockCycles(dut.clk, 10)
    assert (await chip.summary()).flagged == 0b1110
    for engine in (1, 2, 3):
        await chip.transfer(host.write(host.REG_FLAGS, [0xF], engine=engine))
    assert (await chip.summary()).flagged == 0


# --- firmware, end to end ------------------------------------------------------
# --- firmware, end to end ------------------------------------------------------


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_uart_tx(dut):
    chip = Chip(dut)
    await chip.reset()
    prog = firmware("uart_tx.s")
    await chip.start(prog)
    receiver = cocotb.start_soon(uart_receive(dut, 2, clocks_per_bit=8 * prog.clkdiv))
    await chip.exchange(b"Hi", 0)
    assert await receiver == b"Hi"
    assert 115200 * 0.98 < 50e6 / (8 * prog.clkdiv) < 115200 * 1.02


@cocotb.test(timeout_time=5, timeout_unit="ms")
@cocotb.parametrize(mode=[0, 1, 2, 3])
async def test_spi_controller(dut, mode):
    chip = Chip(dut)
    await chip.reset()
    responses = b"\xa0\xa1\xa2"
    target = SpiTarget(responses, mode)
    cocotb.start_soon(attach_spi_target(dut, target))
    await chip.start(firmware("spi_controller.s", spi_controller_mode(mode)))

    sent = b"\x9f\x00\x01"
    assert await chip.exchange(bytes([len(sent) - 1]) + sent, len(sent)) == responses
    await ClockCycles(dut.clk, 200)  # let CS rise
    assert target.transactions == [sent]


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_jtag(dut):
    chip = Chip(dut)
    await chip.reset()
    a, b = Tap(0x2BADC0DF, user_length=20), Tap(0x1F00D5E1, ir_length=5)
    cocotb.start_soon(attach_jtag_chain(dut, TapChain(a, b)))
    await chip.start(firmware("jtag.s"))

    j = Jtag()
    j.reset()
    ids = j.dr_scan(0, 64)
    j.ir_scan((Tap.USER << 5) | 0b11111, 9)  # b in BYPASS, a selects USER
    j.dr_scan((0xC0FFE << 1) | 1, 21)
    back = j.dr_scan(0, 21)
    values = j.decode(await chip.exchange(j.commands(), j.reply_length))
    assert values[ids] == (0x2BADC0DF << 32) | 0x1F00D5E1
    assert values[back] >> 1 == 0xC0FFE
    assert a.user == 0 and a.state == b.state == "Run-Test/Idle"


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_ws2812(dut):
    chip = Chip(dut)
    await chip.reset()
    chain = Ws2812Chain(2, tick_ns=20)  # stepped every clock
    cocotb.start_soon(attach_ws2812(dut, chain))
    await chip.start(firmware("ws2812.s"))
    colours = [(0xFF, 0x00, 0x80), (0x01, 0xFE, 0x55)]
    # The host keeps the FIFO topped up through the SPI interface; a gap would fail the LED model.
    await chip.exchange(bytes(c for colour in colours for c in colour), 0)
    await ClockCycles(dut.clk, 80 * 6 * 6 + 60_000 // 20)
    assert chain.colours == colours


# 1-Wire and PS/2 run at a tenth of their clock divider here, and their bus
# models count each 20 ns clock as 200 ns: the chip as it would run from a
# 5 MHz clock. The protocol timing is the same; the simulation is ten times shorter.


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_onewire(dut):
    chip = Chip(dut)
    await chip.reset()
    device = OneWireDevice(0x1B81C, family=0x02)
    cocotb.start_soon(attach_onewire(dut, OneWireBus(device, tick_us=0.2)))
    prog = firmware("onewire.s")
    prog.clkdiv //= 10
    await chip.start(prog)
    # READ ROM, with the chip checking its CRC
    reply = await chip.exchange(onewire.RESET + onewire.touch(0x33) + onewire.CRC + onewire.touch(0xFF) * 8 + onewire.CRC, 12)
    assert onewire.present(reply[0])
    assert bytes(onewire.touched(r) for r in reply[3:11]) == device.rom
    assert onewire.crc_good(reply[11])


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_ps2_host(dut):
    chip = Chip(dut)
    await chip.reset()
    device = Ps2Device(tick_us=0.2, half_us=40)
    cocotb.start_soon(attach_ps2(dut, device))
    prog = firmware("ps2_host.s")
    prog.clkdiv //= 10
    await chip.start(prog)
    device.queue += [0x1C, 0xF0]  # keys pressed once the program runs; earlier ones would be lost
    reply = await chip.exchange(b"\xed", 3)  # a command, while the keyboard has keys to send
    assert device.received == [0xED]
    assert sorted(reply) == sorted(b"\x1c\xf0\xfa")


@cocotb.test(timeout_time=20, timeout_unit="ms")
async def test_usb_host(dut):
    # At about a fifth of its speed (a bit is 160 clocks, 3.2 us), so that the SPI host keeps the
    # FIFOs moving.
    chip = Chip(dut)
    await chip.reset()
    prog = firmware("usb_host.s")
    prog.clkdiv *= 5
    bit_clocks = 32 * prog.clkdiv
    device = UsbDevice(tick_ns=20, bit_ns=20 * bit_clocks, rate=1.01, jitter_ns=20 * bit_clocks * 0.06)
    cocotb.start_soon(attach_usb(dut, device))
    await chip.start(prog)
    exchange = usb_link(chip, bit_clocks)
    host_ = usb.UsbHost()
    await usb.drive_async(host_.bus_reset(), exchange)
    assert device.resets == 1
    assert await usb.drive_async(host_.get_descriptor(0, usb.DESC_DEVICE, 18), exchange) == USB_DEVICE_DESCRIPTOR
    await usb.drive_async(host_.set_address(0, 9), exchange)
    assert device.address == 9 and device.missed_handshakes == 0
    device.unplug = True  # during the EOP of its next packet, a NAK: the bus stays in SE0
    try:
        await usb.drive_async(host_.interrupt_in(9, 1), exchange)
        raise AssertionError("an unplugged device was not reported")
    except usb.UsbError as error:
        assert "gone" in str(error)


async def attach_usb_host(dut, usb_host: LowSpeedHost) -> None:
    """A USB host on uio[0] (D+) and uio[1] (D-), with a low-speed device's pull-up on D-."""
    while True:
        await FallingEdge(dut.clk)
        driven = usb_host.drive()
        oe, out = int(dut.uio_oe.value), int(dut.uio_out.value)
        if driven is not None:
            assert not oe & 3, "the host and the device both drive the bus"
            dp, dm = driven
        else:
            dp, dm = ((out >> bit) & 1 if (oe >> bit) & 1 else idle for bit, idle in ((0, 0), (1, 1)))
        usb_host.step(dp, dm)
        dut.uio_in.value = dp | (dm << 1)


@cocotb.test(timeout_time=60, timeout_unit="ms")
async def test_usb_device(dut):
    # A low-speed USB device of two engines, usb_dev_rx.s on engine 0 and usb_dev.s on engine 1,
    # with pemu.usb_dev as the chip's host, enumerated by a USB host model. At a fifth of its
    # speed (a bit is 160 clocks, 3.2 us), so that the SPI host keeps the FIFOs moving.
    chip = Chip(dut)
    await chip.reset()
    rx, dev = firmware("usb_dev_rx.s"), firmware("usb_dev.s")
    rx.clkdiv = dev.clkdiv = 5
    bit_ns = 20 * 32 * 5
    usb_host = LowSpeedHost(tick_ns=20, bit_ns=bit_ns, rate=1.003, jitter_ns=bit_ns * 0.04, seed=4,
                            jitter_limit_ns=bit_ns * 0.1)
    cocotb.start_soon(attach_usb_host(dut, usb_host))
    await chip.load(rx, engine=0)
    await chip.load(dev, engine=1)
    await chip.run(0, 1)
    function = usb_dev.UsbFunction({(1, 0): USB_DEVICE_DESCRIPTOR})
    outbox = bytearray(b"\x00")  # the address, 0

    async def service() -> None:
        got = {}
        for engine in (0, 1):  # the receiver's bytes before usb_dev.s's events
            status = await chip.status(engine)
            got[engine] = (await chip.transfer(host.read(host.REG_FIFO, status.rx_level, engine)))[1:] \
                if status.rx_level else b""
        flags = (await chip.transfer(host.read(host.REG_FLAGS, 1, 0)))[1]
        if flags:
            await chip.transfer(host.write(host.REG_FLAGS, [flags], 0))
        for kind, arg in function.take(got[0], got[1], flags):
            if kind == "arm":
                outbox.extend(arg)
            else:
                await chip.transfer(host.write(host.REG_CTRL, host.ctrl(stop=[0, 1])))
                await chip.transfer(host.write(host.REG_CLEAR, [host.mask([0, 1])]))
                await chip.transfer(host.write(host.REG_CTRL, host.ctrl(start=[0, 1])))
                outbox[:] = bytes([arg])
        room = (await chip.status(1)).tx_room
        if outbox and room:
            await chip.transfer(host.write(host.REG_FIFO, bytes(outbox[:room]), 1))
            del outbox[:room]

    async def run(gen):
        usb_host.start(gen)
        while not usb_host.done:
            await service()
        return usb_host.result

    await run(usb_host.bus_reset(us=40))
    assert await run(usb_host.get_descriptor(0, 1, 8)) == USB_DEVICE_DESCRIPTOR[:8]
    assert await run(usb_host.set_address(0, 7)) == "ACK"
    await run(usb_host.idle(20))  # the time a device has to take its new address
    assert await run(usb_host.get_descriptor(7, 1, 18)) == USB_DEVICE_DESCRIPTOR
    assert await run(usb_host.set_configuration(7, 1)) == "ACK"
    function.reports.append(bytes([0, 0, 0x0B, 0, 0, 0, 0, 0]))
    reply = "NAK"
    while reply == "NAK":
        reply = await run(usb_host.interrupt_in(7, 1))
    assert reply == ("DATA0", bytes([0, 0, 0x0B, 0, 0, 0, 0, 0]))
    assert usb_host.timeouts == 0 and function.address == 7 and function.configuration == 1


async def attach_dali(dut, *gear: DaliGear) -> None:
    """A DALI bus on uio[0], with a pull-up, and model control gear on it."""
    while True:
        await FallingEdge(dut.clk)
        level = 1
        for g in gear:
            level &= g.drive()
        bus = level & uio_level(dut, 0, 1)
        for g in gear:
            g.step(bus)
        dut.uio_in.value = bus


@cocotb.test(timeout_time=60, timeout_unit="ms")
async def test_dali(dut):
    # A DALI controller (dali.s, engine 0) and control gear (dali_gear.s, engine
    # 1) on one pin with a model gear: the controller queries and sets both. At
    # ten times DALI's speed (a tick is 130 clocks), with the model counting each
    # clock as 200 ns.
    chip = Chip(dut)
    await chip.reset()
    controller, gear_prog = firmware("dali.s"), firmware("dali_gear.s")
    controller.clkdiv = gear_prog.clkdiv = 130
    other = DaliGear(tick_us=0.2, short_address=4, level=0x44, reply_ms=8.0)
    cocotb.start_soon(attach_dali(dut, other))
    await chip.load(controller, engine=0)
    await chip.load(gear_prog, engine=1)
    await chip.run(0, 1)
    gear = dali.Gear(short_address=3)
    replies, frames = bytearray(), bytearray()

    async def exchange(command: bytes) -> bytes:
        await chip.transfer(host.write(host.REG_FIFO, command, 0))
        for _ in range(3000):
            for engine, sink in ((0, replies), (1, frames)):
                status = await chip.status(engine)
                if status.rx_level:
                    sink += (await chip.transfer(host.read(host.REG_FIFO, status.rx_level, engine)))[1:]
            flags = (await chip.transfer(host.read(host.REG_FLAGS, 1, 1)))[1]
            if flags:
                await chip.transfer(host.write(host.REG_FLAGS, [flags], 1))
                assert not flags & 2, "the host answered too late"
                gear.dropped()
            while len(frames) >= 2:
                await chip.transfer(host.write(host.REG_FIFO, gear.take(bytes(frames[:2])), 1))
                del frames[:2]
            if len(replies) >= 2:
                reply = bytes(replies[:2])
                del replies[:2]
                return reply
        raise AssertionError("no reply")

    async def send(*data):
        return await dali.drive_async(dali.Controller().send(*data), exchange)

    assert await send(dali.short(3), dali.QUERY_CONTROL_GEAR_PRESENT) == dali.YES  # the chip's own gear
    assert await send(dali.short(3, command=False), 0x66) is None
    assert await send(dali.short(3), dali.QUERY_ACTUAL_LEVEL) == 0x66
    assert gear.level == 0x66
    assert await send(dali.BROADCAST, dali.QUERY_CONTROL_GEAR_PRESENT) is dali.GARBLED_REPLY  # both at once


@cocotb.test(timeout_time=30, timeout_unit="ms")
async def test_can_node(dut):
    # A CAN node of two engines, can_tx.s on engine 0 and can_rx.s on engine 1, on one pin with
    # another node, both sending. At 125 kbit/s (a bit is 400 clocks, 8 us), so that the SPI
    # host keeps both engines' FIFOs moving.
    chip = Chip(dut)
    await chip.reset()
    tx, rx = firmware("can_tx.s"), firmware("can_rx.s")
    tx.clkdiv = rx.clkdiv = 16
    ours = [can.Frame(0x123, b"\x11\x22"), can.Frame(0x18DA00F1, b"\x02\x10\x03", extended=True)]
    theirs = [can.Frame(0x7E8, b"\x06\x50\x03\x00\x32\x01\xf4\x00")]
    other = CanNode(tick_ns=20, bit_ns=8000, rate=1.004, jitter_ns=300, seed=1)
    cocotb.start_soon(attach_can(dut, other))
    await chip.load(tx, engine=0)
    await chip.load(rx, engine=1)
    await chip.run(0, 1)
    await ClockCycles(dut.clk, 12 * 400)  # the receiver joins the bus: 10 bit times idle
    other.queue += theirs

    receiver, queue, sent = can.Receiver(), list(ours), []
    to_send = {0: bytearray(can.tx_command(queue[0])), 1: bytearray(b"\x01")}  # 0x01: what can_rx PEEKs
    for _ in range(400):
        for engine in (0, 1):
            flags = (await chip.transfer(host.read(host.REG_FLAGS, 1, engine)))[1]
            if flags:
                await chip.transfer(host.write(host.REG_FLAGS, [flags], engine))
            status = await chip.status(engine)
            if to_send[engine] and status.tx_room:
                chunk = bytes(to_send[engine][: status.tx_room])
                del to_send[engine][: len(chunk)]
                await chip.transfer(host.write(host.REG_FIFO, chunk, engine))
            data = b""
            if status.rx_level:
                data = (await chip.transfer(host.read(host.REG_FIFO, status.rx_level, engine)))[1:]
            if engine == 1:
                receiver.take(data, flags)
            elif flags:
                if flags & can.FLAG_SENT:
                    sent.append(queue.pop(0))
                if queue:  # the next frame, or this one again
                    to_send[0] += can.tx_command(queue[0])
        if not queue and other.sent == theirs and len(receiver.frames) == 2:
            break
    await ClockCycles(dut.clk, 12 * 400)  # the last EOF: a frame counts as sent at its ACK slot
    assert sent == ours and other.received == ours
    assert other.sent == theirs and other.errors == []
    assert sorted(receiver.frames, key=str) == sorted([ours[0]] + theirs, key=str), "it hears the other node, and itself"


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_swd(dut):
    chip = Chip(dut)
    await chip.reset()
    target = SwdTarget()
    cocotb.start_soon(attach_swd(dut, target))
    await chip.start(firmware("swd.s"))
    ones = swd.drive((1 << 56) - 1, 56)
    stream = ones + swd.drive(swd.JTAG_TO_SWD, 16) + ones + swd.drive(0, 8)
    # Read DPIDR, write CTRL/STAT, read it back; the target always answers OK.
    stream += swd.drive(swd.request(swd.DP, True, swd.DPIDR), 8) + swd.read(4) + swd.read(34) + swd.drive(0, 8)
    stream += swd.drive(swd.request(swd.DP, False, swd.CTRL_STAT), 8) + swd.read(4)
    stream += swd.read(1) + swd.drive(0x5000_0000, 33) + swd.drive(0, 8)
    stream += swd.drive(swd.request(swd.DP, True, swd.CTRL_STAT), 8) + swd.read(4) + swd.read(34) + swd.drive(0, 8)
    reply = await chip.exchange(stream, 14)
    assert swd.bits_of(reply[1:6], 34) & 0xFFFF_FFFF == target.dpidr
    assert swd.bits_of(reply[9:14], 34) & 0xFFFF_FFFF == 0xF000_0000


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_i2c_controller(dut):
    chip = Chip(dut)
    await chip.reset()
    target = I2cTarget(ADDR, stretch=120)  # stretches every bit by 120 clocks
    target.mem[0x20:0x23] = b"\x11\xa5\x00"
    cocotb.start_soon(attach_i2c_target(dut, target))
    await chip.start(firmware("i2c_controller.s"))

    request = b"".join(bytes([flags, data]) for data, flags in REGISTER_READ)
    reply = await chip.exchange(request, len(request))
    assert reply[6::2] == b"\x11\xa5\x00", "the three bytes read from the device"
    assert [byte & 1 for byte in reply[1::2]] == [0, 0, 0, 0, 0, 1], "ACK levels"

    await ClockCycles(dut.clk, 2000)  # let the STOP finish
    assert target.events == [
        "start",
        ("addr", ADDR, "w"),
        ("write", 0x20),
        "start",
        ("addr", ADDR, "r"),
        ("read", 0x11),
        ("read", 0xA5),
        ("read", 0x00),
        "stop",
    ]


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_load_a_second_program_without_a_reset(dut):
    chip = Chip(dut)
    await chip.reset()
    await chip.start(assemble(ECHO))
    assert await chip.exchange(b"\x42", 1) == b"\x42"

    prog = firmware("uart_tx.s")
    await chip.start(prog)
    receiver = cocotb.start_soon(uart_receive(dut, 1, clocks_per_bit=8 * prog.clkdiv))
    await chip.exchange(b"A", 0)
    assert await receiver == b"A"


async def uart_send(chip: Chip, data: bytes, clocks_per_bit: int) -> None:
    """Send 8N1 bytes into the UART RX pin."""
    for byte in data:
        for bit in [0] + [(byte >> i) & 1 for i in range(8)] + [1]:
            chip._ui(UART_RX, bit)
            await ClockCycles(chip.dut.clk, clocks_per_bit)


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_uart_rx(dut):
    chip = Chip(dut)
    chip.ui |= 1 << UART_RX  # the line idles high
    await chip.reset()
    prog = firmware("uart_rx.s")
    await chip.start(prog)
    await ClockCycles(dut.clk, 4 * prog.clkdiv)  # like any UART, it must see the line idle before the first byte

    message = b"Hi\x00\xff"
    cocotb.start_soon(uart_send(chip, message, clocks_per_bit=8 * prog.clkdiv))
    assert await chip.exchange(b"", len(message)) == message


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_spi_target(dut):
    chip = Chip(dut)
    await chip.reset()
    dut.uio_in.value = 1  # CS (uio[0]) high
    await chip.start(firmware("spi_target.s"))

    sent = [bytes([0x9F, 0x00]), bytes([0x55])]
    replies = bytes([0xA0, 0x5A, 0xC3])
    await chip.exchange(replies, 0)  # queue what the target will send

    # An SPI controller on uio[0] (CS), uio[1] (MOSI) and uio[3] (SCK), reading uio[2] (MISO).
    miso_bits = []
    for cs, sck, mosi, sample in spi_controller_steps(sent, half=16):
        if sample:  # SCK rises on this step: the controller reads MISO as it is now
            miso_bits.append(uio_level(dut, 2, 1))
        dut.uio_in.value = cs | (mosi << 1) | (sck << 3)
        await FallingEdge(dut.clk)

    assert bytes(int("".join(map(str, miso_bits[i : i + 8])), 2) for i in range(0, 24, 8)) == replies
    assert await chip.exchange(b"", 3) == b"".join(sent)


async def attach_i2c_controller(dut, controller: Emu, replies: bytearray) -> None:
    """Our I2C controller firmware, running in the emulator, on uio[2] (SCL) and uio[3] (SDA)."""
    clock = 0
    while True:
        await FallingEdge(dut.clk)
        levels = []
        for bit in (2, 3):
            assert uio_level(dut, bit, 0) != 1, "the chip must never drive an I2C line high"
            chip_low = uio_level(dut, bit, 1) == 0
            levels.append(0 if chip_low or uio_drive(controller, bit) == 0 else 1)
        scl, sda = levels
        dut.uio_in.value = (scl << 2) | (sda << 3)
        if (clock + 1) % controller.prog.clkdiv == 0:
            set_uio_in(controller, 2, scl)
            set_uio_in(controller, 3, sda)
            controller.tick()
            replies += controller.host_read()
        clock += 1


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_i2c_target(dut):
    chip = Chip(dut)
    await chip.reset()
    dut.uio_in.value = 0b1100  # the bus idles high
    controller = Emu(firmware("i2c_controller.s"))
    replies = bytearray()  # what the controller reports to its own host
    cocotb.start_soon(attach_i2c_controller(dut, controller, replies))
    await chip.start(firmware("i2c_target.s"))
    await ClockCycles(dut.clk, 20)

    # The controller writes two bytes to the chip, then reads two back.
    frames = i2c_link.write(i2c_link.WRITE, b"\x20\x55", stop=False) + i2c_link.read(2)
    for data, flags in frames:
        controller.host_write(bytes([flags, data]))
    assert await chip.exchange(b"\xc3\x3c", 2) == b"\x20\x55"

    for _ in range(200):
        if len(replies) == 2 * len(frames):
            break
        await ClockCycles(dut.clk, 500)
    assert bytes(replies[0::2]) == bytes([i2c_link.WRITE, 0x20, 0x55, i2c_link.READ, 0xC3, 0x3C])
    assert [byte & 1 for byte in replies[1::2]] == [0, 0, 0, 0, 0, 1], "ACK levels the controller saw"


# --- several engines -----------------------------------------------------------


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_uart_out_and_back_on_two_engines(dut):
    chip = Chip(dut)
    await chip.reset()

    async def loopback() -> None:  # a wire from UART TX (uo[4]) to UART RX (ui[3])
        while True:
            await FallingEdge(dut.clk)
            chip._ui(UART_RX, (int(dut.uo_out.value) >> UART_TX) & 1)

    cocotb.start_soon(loopback())
    tx, rx = firmware("uart_tx.s"), firmware("uart_rx.s")
    await chip.start(tx, engine=0)
    await chip.load(rx, engine=1)
    await ClockCycles(dut.clk, 4 * rx.clkdiv)  # the line is idle (high) before the receiver starts
    await chip.run(1)

    await chip.exchange(b"Hi!", 0, engine=0)
    assert await chip.exchange(b"", 3, engine=1) == b"Hi!"


async def attach_pull_ups(dut) -> None:
    """Pull-ups on SCL (uio[2]) and SDA (uio[3]), and nothing else on the bus."""
    while True:
        await FallingEdge(dut.clk)
        for bit in (2, 3):
            assert uio_level(dut, bit, 0) != 1, "the chip must never drive an I2C line high"
        dut.uio_in.value = (uio_level(dut, 2, 1) << 2) | (uio_level(dut, 3, 1) << 3)


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_i2c_controller_and_target_on_one_chip(dut):
    chip = Chip(dut)
    await chip.reset()

    cocotb.start_soon(attach_pull_ups(dut))
    await chip.load(firmware("i2c_controller.s"), engine=0)
    await chip.load(firmware("i2c_target.s"), engine=1)
    await chip.run(0, 1)

    await chip.exchange(b"\xc3\x3c", 0, engine=1)  # what the target answers a read with
    frames = i2c_link.write(i2c_link.WRITE, b"\x20\x55", stop=False) + i2c_link.read(2)
    replies = await chip.exchange(b"".join(bytes([flags, data]) for data, flags in frames), 2 * len(frames))
    assert replies[0::2] == bytes([i2c_link.WRITE, 0x20, 0x55, i2c_link.READ, 0xC3, 0x3C])
    assert [byte & 1 for byte in replies[1::2]] == [0, 0, 0, 0, 0, 1], "ACK levels the controller saw"
    assert await chip.exchange(b"", 2, engine=1) == b"\x20\x55", "what the target received"


@cocotb.test(timeout_time=8, timeout_unit="ms")
async def test_debugging_a_bus(dut):
    """An I2C controller, a device, a recorder and a fault injector on one chip, on a bus of their own."""
    chip = Chip(dut, half_ns=90)  # the recorder's log has to be read as fast as it comes
    await chip.reset()
    cocotb.start_soon(attach_pull_ups(dut))
    CONTROLLER, TARGET, SPY, FAULT = range(4)
    for engine, name in enumerate(("i2c_controller.s", "i2c_target.s", "i2c_spy.s", "i2c_fault.s")):
        await chip.load(firmware(name), engine=engine)
    await chip.run(*range(4))

    async def transfer(frames: list) -> tuple[list, str]:
        """What the controller saw, and what the recorder wrote down."""
        command, seen, log = b"".join(bytes([flags, data]) for data, flags in frames), bytearray(), debug.I2cLog()
        while len(seen) < 2 * len(frames) or not log.events or log.events[-1] != "stop":
            log.feed(await chip.drain(SPY))
            status = await chip.status(CONTROLLER)
            if status.rx_level:
                seen += (await chip.transfer(host.read(host.REG_FIFO, status.rx_level, CONTROLLER)))[1:]
            elif command and status.tx_room:
                await chip.transfer(host.write(host.REG_FIFO, command[: status.tx_room], CONTROLLER))
                command = command[status.tx_room:]
        return [(seen[i], not seen[i + 1] & 1) for i in range(0, len(seen), 2)], str(log)

    write = i2c_link.write(i2c_link.WRITE, b"\x20\xff")
    assert await transfer(write) == ([(0xA0, True), (0x20, True), (0xFF, True)], "S 50w+ 20+ ff+ P")
    await chip.exchange(debug.force_low(ADDR, False, byte=2, bit=4), 0, engine=FAULT)
    assert await transfer(write) == ([(0xA0, True), (0x20, True), (0xEF, True)], "S 50w+ 20+ ef+ P")
    await chip.exchange(debug.force_low(0x33, False, byte=0, bit=None), 0, engine=FAULT)
    assert (await transfer(i2c_link.write(0x33 << 1, b"\x01")))[1] == "S 33w+ 01- P", "nothing has this address"
    assert (await chip.transfer(host.read(host.REG_FLAGS, 1, FAULT)))[1] == debug.DONE
    assert await chip.exchange(b"", 4, engine=TARGET) == b"\x20\xff\x20\xef", "what the device was told"


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_finds_the_speed_of_an_unknown_line(dut):
    """The timer measures a serial line; the host works out its speed and loads the receiver for it."""
    chip = Chip(dut, half_ns=90)
    await chip.reset()
    clocks = 434  # 115200 baud, which the program is not told
    chip._ui(UART_RX, 1)
    await chip.start(firmware("edges.s"))
    sender, data = cocotb.start_soon(uart_send(chip, b"Hi!", clocks)), bytearray()
    while not sender.done():
        data += await chip.drain()
    data += await chip.drain()
    found = debug.levels(bytes(data))
    assert len(found) == 19, "the levels of three bytes, up to the last rise"
    bit = debug.bit_time(found)
    assert abs(bit / (clocks * 20) - 1) < 0.005

    receiver = firmware("uart_rx.s")
    receiver.clkdiv = round(bit / 20 / 8)
    await chip.start(receiver)
    await ClockCycles(dut.clk, 500)
    sender = cocotb.start_soon(uart_send(chip, b"OK", clocks))
    assert await chip.exchange(b"", 2) == b"OK"
    await sender


@cocotb.test(timeout_time=5, timeout_unit="ms")
async def test_load_a_program_while_another_engine_runs(dut):
    chip = Chip(dut)
    await chip.reset()
    await chip.start(assemble(ECHO), engine=1)
    assert await chip.exchange(b"\x01", 1, engine=1) == b"\x01"

    prog = firmware("uart_tx.s")
    await chip.start(prog, engine=0)  # into a free block, while engine 1 runs
    assert chip.layout.owners()[:2] == [1, 0]
    receiver = cocotb.start_soon(uart_receive(dut, 2, clocks_per_bit=8 * prog.clkdiv))
    await chip.exchange(b"OK", 0, engine=0)
    assert await chip.exchange(b"\x02\x03", 2, engine=1) == b"\x02\x03", "engine 1 never stopped"
    assert await receiver == b"OK"


# --- Ethernet, at 40 MHz and on the wide link -------------------------------------

ETH_TX, ETH_RX = 1, 2  # engines
RXD = 3  # ui_in bit
TXD, TXEN = 0, 1  # uo_out bits


async def attach_ethernet(chip: Chip, talker: EthernetTalker, listener: EthernetListener) -> None:
    """The two pairs: the talker's edges at their own times, and a sample of the line driver per clock."""

    async def talk() -> None:
        done = 0
        while True:
            if done == len(talker.edges):
                await Timer(50, unit="ns")
                continue
            time, level = talker.edges[done]
            wait = round(time * 1000) - get_sim_time("ps")
            if wait > 0:
                await Timer(int(wait), unit="ps")
            chip._ui(RXD, level)
            done += 1

    cocotb.start_soon(talk())
    listener.time = get_sim_time("ns")
    while True:
        await FallingEdge(chip.dut.clk)
        out = int(chip.dut.uo_out.value)
        listener.step((out >> TXD) & 1, (out >> TXEN) & 1)


async def ethernet_receive(chip: Chip) -> tuple[bytes, int]:
    """One frame and its flag: the host reads all the time, and takes a pause after some bytes for the end."""
    data, quiet = bytearray(), 0
    await chip.open(host.read(host.REG_FIFO, 0, ETH_RX)[0])
    while not data or quiet < 4:
        byte, real = await chip.wide()
        if real:
            data.append(byte)
        quiet = 0 if real else quiet + 1
    await chip.close()
    [(flags, _)] = await chip.wide_transfer(host.read(host.REG_FLAGS, 1, ETH_RX))
    await chip.wide_transfer(host.write(host.REG_FLAGS, [flags], ETH_RX))
    return bytes(data), flags


async def ethernet_send(chip: Chip, frame: bytes) -> int:
    """Send a frame in one transaction, a byte whenever there is room; returns the flag."""
    await chip.open(host.write(host.REG_FIFO, [], ETH_TX)[0])
    for byte in eth.to_send(frame):
        await chip.wide(byte, wait=True)
    await chip.close()
    while True:
        [(flags, _)] = await chip.wide_transfer(host.read(host.REG_FLAGS, 1, ETH_TX))
        if flags:
            await chip.wide_transfer(host.write(host.REG_FLAGS, [flags], ETH_TX))
            return flags


@cocotb.test(timeout_time=8, timeout_unit="ms")
@cocotb.parametrize(size=[64, 1518])
async def test_ethernet(dut, size):
    """10BASE-T both ways: frames in, one damaged, with jitter and a clock 200 ppm off; frames out; a collision."""
    rng = random.Random(size)
    chip = Chip(dut, half_ns=100)  # SCK at 5 MHz, an eighth of the clock
    await chip.reset(clock_ns=25)
    await chip.load(firmware("eth_tx.s"), ETH_TX)
    await chip.load(firmware("eth_rx.s"), ETH_RX)
    await chip.transfer(host.write(host.REG_DECODE, [1]))
    await chip.transfer(host.write(host.REG_LINK, [host.LINK_WIDE]))
    await chip.wide_transfer(host.write(host.REG_CTRL, host.ctrl(start=[ETH_TX, ETH_RX])))
    talker = EthernetTalker(ppm=200, jitter=13.5, rng=rng)
    listener = EthernetListener(25)
    cocotb.start_soon(attach_ethernet(chip, talker, listener))
    one, two = b"\x02\0\0\0\0\x01", b"\x02\0\0\0\0\x02"

    def frame(size: int) -> bytes:
        return eth.build(one, two, 0x0800, rng.randbytes(size - 18))

    # Three frames in, as close together as the standard allows
    frames = [frame(size), bytearray(frame(64)), frame(65)]
    frames[1][20] ^= 0x04
    time = get_sim_time("ns") + 3_000
    for data in frames:
        time = talker.send(eth.PREAMBLE + data, at=time) + 9_300
    for data, flag in zip(frames, (eth.RX_GOOD, eth.RX_BAD, eth.RX_GOOD)):
        assert await ethernet_receive(chip) == (bytes(data), flag)

    # Two frames out
    mine = [frame(size), frame(64)]
    for data in mine:
        assert await ethernet_send(chip, data) == eth.TX_SENT
    assert listener.frames == mine and not listener.jammed

    # The other station starts while the chip is sending: it jams and stops, and sends again after a restart.
    talker.send(eth.PREAMBLE + frame(64), at=get_sim_time("ns") + 25_000)
    assert await ethernet_send(chip, mine[1]) == eth.TX_COLLISION
    assert len(listener.jammed) == 1
    await chip.wide_transfer(host.write(host.REG_CTRL, host.ctrl(stop=[ETH_TX])))
    await chip.wide_transfer(host.write(host.REG_CLEAR, [host.mask([ETH_TX])]))
    await chip.wide_transfer(host.write(host.REG_CTRL, host.ctrl(start=[ETH_TX])))
    assert await ethernet_send(chip, mine[1]) == eth.TX_SENT
    assert listener.frames == mine + [mine[1]] and len(listener.jammed) == 1
