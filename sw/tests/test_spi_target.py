from pathlib import Path

import pytest

from bus_models import spi_controller_steps, uio_drive
from pemu.asm import assemble
from pemu.emu import Emu

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "spi_target.s").read_text()
CS, MOSI, MISO, SCK = 0, 1, 2, 3  # uio bits, as in spi_target.s
IDLE = (1, 0, 0, False)  # CS high


class Bench:
    def __init__(self):
        self.emu = Emu(assemble(SOURCE))
        self.received = bytearray()  # what the target passed to its host
        self.miso_bits: list[int] = []  # what the controller read on each rising edge
        self.released_when_idle = True

    def miso(self) -> int | None:
        return uio_drive(self.emu, MISO)

    def run(self, steps) -> None:
        cs_high_for = 0
        for cs, sck, mosi, sample in steps:
            if sample:  # SCK rises on this tick: the controller reads MISO as it is now
                level = self.miso()
                self.miso_bits.append(1 if level is None else level)  # pull-up when released
            self.emu.uio_in = (cs << CS) | (mosi << MOSI) | (sck << SCK)
            self.emu.tick()
            self.received += self.emu.host_read()
            cs_high_for = cs_high_for + 1 if cs else 0
            if cs_high_for > 4 and self.miso() is not None:
                self.released_when_idle = False

    def miso_bytes(self) -> bytes:
        bits = self.miso_bits
        return bytes(int("".join(map(str, bits[i : i + 8])), 2) for i in range(0, len(bits) - 7, 8))


def test_exchange():
    bench = Bench()
    sent = [bytes([0x9F, 0x00, 0x01]), bytes([0xFF])]
    replies = bytes([0xA0, 0x5A, 0xC3, 0x01])
    bench.emu.host_write(replies)
    bench.run(spi_controller_steps(sent, half=12))

    assert bytes(bench.received) == b"".join(sent)
    assert bench.miso_bytes() == replies
    assert bench.released_when_idle, "MISO must be released while CS is high"


@pytest.mark.parametrize("half, gap", [(6, 0), (3, 6)])
@pytest.mark.parametrize("setup", range(8, 18))
def test_fastest_supported_clock(half, gap, setup):
    # Every SCK phase lasts `half` ticks, with `gap` extra ticks between bytes.
    # `setup` moves the first edge relative to the program's polling loop.
    # These are the measured limits: one tick less in either case fails.
    bench = Bench()
    sent = [bytes([0xA5, 0x3C, 0xFF, 0x00])]
    replies = bytes([0x81, 0x7E, 0x00, 0xFF])
    bench.emu.host_write(replies)
    bench.run(spi_controller_steps(sent, half=half, setup=setup, gap=gap))

    assert bytes(bench.received) == sent[0]
    assert bench.miso_bytes() == replies


def test_transaction_cut_short_does_not_upset_the_next():
    bench = Bench()
    bench.emu.host_write(bytes([0x22, 0x33]))
    half = 12
    cut = spi_controller_steps([b"\xaa"], half=half)[: 20 + 3 * 2 * half]  # three bits, then CS rises
    bench.run(cut + [IDLE] * 20)
    assert bytes(bench.received) == b""
    assert bench.released_when_idle

    bench.miso_bits.clear()
    bench.run(spi_controller_steps([b"\x12\x34"], half=half))
    assert bytes(bench.received) == b"\x12\x34"
    assert bench.miso_bytes() == b"\x22\x33", "the byte that was cut short is sent again in full"
    assert bench.emu.flags == 0


def test_sends_zeros_and_raises_a_flag_when_nothing_is_queued():
    bench = Bench()
    bench.emu.host_write(bytes([0x10]))  # one reply for a two-byte transaction
    bench.run(spi_controller_steps([b"\x01\x02"], half=12))
    assert bytes(bench.received) == b"\x01\x02", "both bytes are still received"
    assert bench.miso_bytes() == b"\x10\x00"
    assert bench.emu.flags == 0b0001
    assert bench.released_when_idle

    bench.emu.flags = 0
    bench.emu.host_write(bytes([0x20, 0x30]))
    bench.miso_bits.clear()
    bench.run(spi_controller_steps([b"\x03\x04"], half=12))
    assert bytes(bench.received) == b"\x01\x02\x03\x04"
    assert bench.miso_bytes() == b"\x20\x30"
    assert bench.emu.flags == 0, "no flag when every byte had a reply"


def test_reply_queued_during_a_transaction_goes_out_in_the_next_byte():
    bench = Bench()
    steps = spi_controller_steps([b"\x01\x02\x03"], half=12)
    first_byte_done = 20 + 8 * 24
    bench.run(steps[: first_byte_done - 30])
    bench.emu.host_write(bytes([0xC7]))  # arrives while the first byte (zeros) is going out
    bench.run(steps[first_byte_done - 30 :])
    assert bench.miso_bytes() == b"\x00\xc7\x00"
    assert not bench.emu.tx_fifo
