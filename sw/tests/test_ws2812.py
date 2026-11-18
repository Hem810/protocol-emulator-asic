from pathlib import Path

import pytest

from bus_models import Ws2812Chain
from pemu.asm import assemble
from pemu.emu import Emu

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "ws2812.s").read_text()
DOUT = 0  # uo bit, as in ws2812.s


class Bench:
    def __init__(self, leds: int, clock_mhz: float = 50, clkdiv: int | None = None):
        prog = assemble(SOURCE)
        if clkdiv is not None:
            prog.clkdiv = clkdiv
        self.emu = Emu(prog)
        self.chain = Ws2812Chain(leds, tick_ns=prog.clkdiv * 1000 / clock_mhz)
        self.trace: list[int] = []

    def run(self, ticks: int) -> None:
        for _ in range(ticks):
            self.emu.tick()
            level = (self.emu.uo_out >> DOUT) & 1
            self.chain.step(level)
            self.trace.append(level)

    def frame(self, colours) -> None:
        """Send (green, red, blue) for each LED, then rest long enough to latch."""
        self.emu.host_write(bytes(c for colour in colours for c in colour))
        self.run(80 * 3 * len(colours) + int(60_000 / self.chain.tick_ns))


COLOURS = [(0xFF, 0x00, 0x80), (0x01, 0xFE, 0x55), (0xAA, 0x0F, 0xF0)]


@pytest.mark.parametrize("clock_mhz, clkdiv", [(50, 6), (60, 7), (25, 3)])
def test_frame_reaches_every_led(clock_mhz, clkdiv):
    bench = Bench(3, clock_mhz, clkdiv)
    bench.frame(COLOURS)
    assert bench.chain.colours == COLOURS
    assert bench.chain.frames == 1


def test_bit_shape():
    bench = Bench(1)
    bench.frame([(0b1010_0000, 0, 0xFF)])
    runs, level, length = [], 0, 0
    for sample in bench.trace:
        if sample == level:
            length += 1
        else:
            runs.append((level, length))
            level, length = sample, 1
    pulses = [n for lvl, n in runs if lvl == 1]
    assert pulses[:4] == [7, 3, 7, 3], "1 is high 7 ticks, 0 is high 3"
    lows = [n for lvl, n in runs[1:] if lvl == 0]
    assert lows[:3] == [3, 7, 3]
    assert all(high + low == 10 for high, low in zip(pulses[:23], lows[:23])), "every bit is 10 ticks, across bytes too"


def test_second_frame_replaces_the_first():
    bench = Bench(3)
    bench.frame(COLOURS)
    bench.frame(list(reversed(COLOURS)))
    assert bench.chain.colours == list(reversed(COLOURS))
    assert bench.chain.frames == 2


def test_short_frame_sets_only_the_first_leds():
    bench = Bench(3)
    bench.frame(COLOURS[:1])
    assert bench.chain.colours == [COLOURS[0], None, None]


def test_long_frame_runs_off_the_end_of_the_chain():
    bench = Bench(2)
    bench.frame(COLOURS)
    assert bench.chain.colours == COLOURS[:2]


def test_pause_mid_frame_latches_early():
    # If the host lets the FIFO run dry for 50 us, the LEDs latch what they have.
    bench = Bench(2)
    bench.emu.host_write(bytes(COLOURS[0]))
    bench.run(80 * 3 + int(60_000 / bench.chain.tick_ns))
    bench.emu.host_write(bytes(COLOURS[1]))
    bench.run(80 * 3 + int(60_000 / bench.chain.tick_ns))
    assert bench.chain.colours == [COLOURS[1], None], "the second write starts a new frame"
    assert bench.chain.frames == 2
