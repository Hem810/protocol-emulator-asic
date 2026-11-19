"""The MicroPython board driver (sw/board/pemu_board.py), run on a PC.

Its register layer runs against the chip model, with the clock running while
each transaction is on the wire; its bit-level SPI runs against a fake demo
board with a mode-0 target on the pins.
"""

import sys
from pathlib import Path

import pytest

from pemu import host, isa
from pemu.asm import assemble
from pemu.chip import Chip
from pemu.image import image, module
from test_multi import UartMonitor

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "board"))
import pemu_board  # noqa: E402

PROGRAMS = Path(__file__).resolve().parents[1] / "programs"
ECHO = "loop: pull\nmov isr, osr\npush\njmp loop"


def firmware(name: str, defines: dict | None = None) -> isa.Program:
    return assemble((PROGRAMS / name).read_text(), defines)


class ModelSpi:
    """transfer() into the chip model; the chip clocks on while the transaction's bytes go by."""

    def __init__(self, chip: Chip, devices=(), clocks_per_byte: int = 64):
        self.chip, self.devices, self.clocks_per_byte = chip, list(devices), clocks_per_byte
        self.transactions: list[bytes] = []

    def transfer(self, data: bytes) -> bytes:
        self.transactions.append(bytes(data))
        reply = self.chip.transact(bytes(data))
        self.run(self.clocks_per_byte * len(data))
        return reply

    def run(self, clocks: int) -> None:
        for _ in range(clocks):
            self.chip.clock()
            for device in self.devices:
                device(self.chip)


def test_relocation_matches_the_assembler_tools():
    for path in sorted(PROGRAMS.glob("*.s")):
        prog = assemble(path.read_text())
        for origin in range(0, isa.PROG_SIZE - len(prog.words) + 1, isa.BLOCK_SIZE):
            assert pemu_board.relocate(prog.words, origin) == isa.relocate(prog, origin).words, path.name


def test_loading_matches_host_layout():
    # Three programs loaded by the board driver and by sw/pemu/host.py leave the same chip.
    programs = {0: firmware("usb_host.s"), 2: firmware("uart_tx.s"), 3: firmware("i2c_target.s")}
    by_board, by_host = Chip(), Chip()
    board = pemu_board.Pemu(ModelSpi(by_board, clocks_per_byte=0))
    layout = host.Layout()
    for engine, prog in programs.items():
        board.load(engine, image(prog))
        for transaction in layout.load(engine, prog):
            by_host.transact(transaction)
    assert by_board.memory == by_host.memory
    assert by_board.owners == by_host.owners
    assert by_board.regs == by_host.regs


def test_a_program_that_does_not_fit():
    board = pemu_board.Pemu(ModelSpi(Chip(), clocks_per_byte=0))
    board.load(0, image(firmware("usb_host.s")))  # five blocks
    board.load(1, image(firmware("ps2_host.s")))  # two
    with pytest.raises(pemu_board.PemuError, match="no room"):
        board.load(2, image(firmware("usb_host.s")))
    board.load(0, image(firmware("uart_tx.s")))  # engine 0's blocks are free again
    board.load(2, image(firmware("ps2_host.s")))


def test_uart_out_through_the_driver():
    chip = Chip()
    prog = firmware("uart_tx.s")
    monitor = UartMonitor(8 * prog.clkdiv)
    spi = ModelSpi(chip, [lambda c: monitor.step((c.uo_out >> 4) & 1)])
    board = pemu_board.Pemu(spi)
    assert board.id() == host.ID
    board.load(0, image(prog))
    board.start(0)
    assert board.running() == 0b0001
    board.send(0, b"Hello, chip")
    spi.run(12 * 10 * 8 * prog.clkdiv)
    assert bytes(monitor.data) == b"Hello, chip"


def test_exchange_and_flags_through_the_driver():
    chip = Chip()
    board = pemu_board.Pemu(ModelSpi(chip))
    board.load(2, image(assemble(ECHO)))
    board.load(1, image(assemble("flag 2\nloop: jmp loop")))
    board.start(1, 2)
    assert board.exchange(2, bytes(range(20)), 20) == bytes(range(20))
    assert board.summary() == (0, 0b0010)
    assert board.status(1) == (True, 0, True, 0)
    assert board.flags(1) == 0b0100
    board.clear_flags(1)
    assert board.flags(1) == 0
    board.stop(1, 2)
    assert board.running() == 0


class FakeDemoBoard:
    """Enough of the SDK's DemoBoard for SdkSpi and connect(), with a mode-0 SPI target on the pins.

    The target shifts in MOSI on SCK rising edges and answers each byte with
    the one before it (the first with 0xA5), changing MISO while SCK is low.
    It fails the test if MOSI changes while SCK is high.
    """

    class Port:
        def __init__(self, board, name):
            self.board, self.name, self._value = board, name, 0

        @property
        def value(self):
            return self._value

        @value.setter
        def value(self, v):
            for bit in range(8):
                self[bit] = (v >> bit) & 1

        def __getitem__(self, bit):
            if self.name == "uo_out":
                return self.board.miso if bit == 7 else 0
            return (self._value >> bit) & 1

        def __setitem__(self, bit, level):
            old = self._value
            self._value = (old & ~(1 << bit)) | (level << bit)
            self.board.pins_changed(old, self._value)

    class Project:
        def __init__(self, board):
            self.board = board

        def enable(self):
            self.board.calls.append("enable")

    class Shuttle:
        def __init__(self, board):
            self.tt_um_hem810_protocol_emulator = FakeDemoBoard.Project(board)

    def __init__(self):
        self.calls = []
        self.miso = 0
        self.received = bytearray()
        self.transactions = []
        self._shift = self._bits = 0
        self._answer = 0xA5
        self._selected = False
        self.ui_in = self.Port(self, "ui_in")
        self.uo_out = self.Port(self, "uo_out")
        self.shuttle = self.Shuttle(self)

    def clock_project_PWM(self, hz):
        self.calls.append(("clock", hz))

    def reset_project(self, held):
        self.calls.append(("reset", held))

    def pins_changed(self, old, new):
        cs, sck, mosi = (new >> 5) & 1, (new >> 6) & 1, (new >> 7) & 1
        was_cs, was_sck, was_mosi = (old >> 5) & 1, (old >> 6) & 1, (old >> 7) & 1
        if was_cs and not cs:
            self._shift, self._bits, self.received = 0, 0, bytearray()
            self._set_miso()
        if cs:
            if not was_cs and self._selected:
                self.transactions.append(bytes(self.received))
            self._selected = False
            return
        self._selected = True
        assert not (sck and was_sck and mosi != was_mosi), "MOSI changed while SCK was high"
        if sck and not was_sck:  # rising edge: sample
            self._shift = ((self._shift << 1) | mosi) & 0xFF
            self._bits += 1
            if self._bits % 8 == 0:
                self.received.append(self._shift)
        if was_sck and not sck:  # falling edge: next MISO bit
            if self._bits % 8 == 0:
                self._answer = self.received[-1]
            self._set_miso()

    def _set_miso(self):
        self.miso = (self._answer >> (7 - self._bits % 8)) & 1


def test_sdk_spi_bits():
    tt = FakeDemoBoard()
    spi = pemu_board.SdkSpi(tt)
    assert spi.transfer(b"\x9f\x00\x12\xff") == b"\xa5\x9f\x00\x12"
    assert spi.transfer(b"\x01") == b"\xff"
    assert tt.transactions == [b"\x9f\x00\x12\xff", b"\x01"]


def test_connect_checks_the_id():
    tt = FakeDemoBoard()
    with pytest.raises(pemu_board.PemuError, match="not 0x53"):
        pemu_board.connect(tt, fast=False)  # the loopback target answers 0x9f
    assert tt.calls == ["enable", ("clock", 50_000_000), ("reset", True), ("reset", False)]


def test_fast_spi_is_for_the_board_only():
    with pytest.raises(pemu_board.PemuError):
        pemu_board.FastSpi()


def test_image_module_round_trips():
    prog = firmware("spi_controller.s", {"IDLE": "high"})
    source = module(prog, "spi_controller.s", {"IDLE": "high"})
    namespace = {}
    exec(source, namespace)
    assert namespace["IMAGE"] == image(prog)
    assert "-D IDLE=high" in source
