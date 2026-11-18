from pathlib import Path

import pytest

from bus_models import SpiTarget, set_uio_in, uio_drive
from pemu.asm import assemble
from pemu.emu import Emu

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "spi_controller.s").read_text()
CS, MOSI, MISO, SCK = 0, 1, 2, 3  # uio bits, as in spi_controller.s
MODES = range(4)


def mode_defines(mode: int) -> dict:
    """The defines that build spi_controller.s for an SPI mode (see the table in it)."""
    idle, shift = mode >> 1, (mode >> 1) ^ (mode & 1)
    level = ["low", "high"]
    return {"IDLE": level[idle], "SHIFT": level[shift], "SAMPLE": level[1 - shift]}


class Bench:
    def __init__(self, target: SpiTarget, mode: int = 0):
        self.emu = Emu(assemble(SOURCE, mode_defines(mode)))
        self.target = target
        self.idle = mode >> 1
        self.trace: list[tuple[int, int]] = []  # (cs, sck) after every tick
        self.rx = bytearray()

    def start(self, length: int) -> None:
        """Open a transaction of `length` bytes."""
        self.emu.host_write(bytes([length - 1]))

    def transaction(self, data: bytes) -> None:
        self.start(len(data))
        self.emu.host_write(data)

    def run(self, ticks: int) -> None:
        for _ in range(ticks):
            set_uio_in(self.emu, MISO, self.target.miso)
            self.emu.tick()
            cs = uio_drive(self.emu, CS)
            sck = uio_drive(self.emu, SCK)
            mosi = uio_drive(self.emu, MOSI)
            # Pull-up on CS, SCK pulled to its idle level, pull-down on MOSI.
            pins = (1 if cs is None else cs, self.idle if sck is None else sck, mosi or 0)
            self.target.step(*pins)
            self.trace.append(pins[:2])
            self.rx += self.emu.host_read()


def sck_runs(trace, idle: int = 0):
    """Lengths of the SCK active and idle periods while CS is low."""
    highs, lows = [], []
    level, length = 0, 0
    for cs, sck in trace:
        sck ^= idle
        if cs:
            level, length = 0, 0
            continue
        if sck == level:
            length += 1
        else:
            if length:
                (highs if level else lows).append(length)
            level, length = sck, 1
    return highs, lows


@pytest.mark.parametrize("mode", MODES)
def test_spi_transactions_of_different_lengths(mode):
    responses = bytes(range(0xA0, 0xA6))
    bench = Bench(SpiTarget(responses, mode), mode)
    sent = [bytes([0x9F]), bytes([0x00, 0x80, 0x01]), bytes([0xFF, 0x55])]
    for data in sent:
        bench.transaction(data)
    bench.run(400)

    assert bench.target.transactions == sent
    assert bytes(bench.rx) == responses
    assert bench.trace[-1] == (1, mode >> 1), "bus must end idle: CS high, SCK at its idle level"


@pytest.mark.parametrize("mode", MODES)
def test_spi_long_transaction(mode):
    data = bytes(range(256))  # the longest the one-byte length allows
    bench = Bench(SpiTarget(bytes(reversed(data)), mode), mode)
    bench.transaction(data)
    bench.run(256 * 40)

    assert bench.target.transactions == [data]
    assert bytes(bench.rx) == bytes(reversed(data))


@pytest.mark.parametrize("mode", MODES)
def test_spi_clock_shape(mode):
    bench = Bench(SpiTarget(mode=mode), mode)
    bench.transaction(bytes(4))
    bench.run(200)

    highs, lows = sck_runs(bench.trace, mode >> 1)
    assert highs == [2] * 32, "SCK away from idle for 2 ticks on every bit"
    # lows[0] is CS setup; after that every eighth low period is the gap between bytes.
    assert min(lows) == 2
    assert [n for i, n in enumerate(lows[1:]) if i % 8 != 7] == [2] * 28
    sck_hz = 50e6 / bench.emu.prog.clkdiv / (highs[0] + lows[1])
    assert 1.0e6 < sck_hz < 1.1e6


@pytest.mark.parametrize("mode", MODES)
def test_spi_slow_host_pauses_clock_with_cs_low(mode):
    bench = Bench(SpiTarget(b"\x11\x22\x33\x44", mode), mode)
    sent = b"\xde\xad\xbe\xef"
    bench.start(len(sent))
    for byte in sent:
        bench.run(150)  # far longer than one byte takes
        bench.emu.host_write(bytes([byte]))
    bench.run(150)

    assert bench.target.transactions == [sent]
    assert bytes(bench.rx) == b"\x11\x22\x33\x44"


@pytest.mark.parametrize("mode, built", [(m, b) for m in MODES for b in MODES if m != b])
def test_a_program_built_for_another_mode_is_caught(mode, built):
    """The target model must tell the modes apart, or the tests above prove nothing."""
    sent = [bytes([0x9F, 0x35]), bytes([0xC6])]
    responses = bytes([0xA0, 0x5A, 0x3C])
    bench = Bench(SpiTarget(responses, mode), built)
    bench.idle = mode >> 1  # the bus rests where the target expects it until the program drives SCK
    for data in sent:
        bench.transaction(data)
    with pytest.raises(AssertionError):
        bench.run(400)
        assert bench.target.transactions == sent
        assert bytes(bench.rx) == responses


def test_the_source_as_written_is_mode_0():
    assert assemble(SOURCE) == assemble(SOURCE, mode_defines(0))
