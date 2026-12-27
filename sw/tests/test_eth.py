"""10 Mbit/s Ethernet: eth_tx.s and eth_rx.s on the chip model, against a model of the
station at the other end of the cable."""

import random
from pathlib import Path

import pytest

from bus_models import EthernetListener, EthernetTalker
from pemu import eth, host
from pemu.asm import assemble
from pemu.chip import Chip
from pemu.emu import Emu

PROGRAMS = Path(__file__).resolve().parent.parent / "programs"
CLOCK_NS = 1e9 / eth.CLOCK_HZ
TX, RX = 1, 2  # engines
TXD, TXEN = 1, 2  # bits of uo
BYTE_CLOCKS = 17  # the wide link moves a byte in two SCKs, 16 clocks at its fastest
A, B = bytes.fromhex("020000000001"), bytes.fromhex("020000000002")


def frame(size: int, rng: random.Random) -> bytes:
    """A frame of `size` bytes, FCS included."""
    return eth.build(B, A, 0x0800, rng.randbytes(size - 18))


class Station:
    """The chip as an Ethernet station, with the host on its wide link and `talker` on its receive pair."""

    def __init__(self, talker: EthernetTalker | None = None, byte_clocks: int = BYTE_CLOCKS, phase: float = 0):
        self.chip = Chip()
        self.talker = talker or EthernetTalker()
        self.listener = EthernetListener(CLOCK_NS)
        self.byte_clocks = byte_clocks
        self.time = phase
        layout = host.Layout()
        for engine, name in ((TX, "eth_tx.s"), (RX, "eth_rx.s")):
            for transaction in layout.load(engine, assemble((PROGRAMS / name).read_text())):
                self.chip.transact(transaction)
        self.chip.transact(host.write(host.REG_LINK, [host.LINK_WIDE]))
        self.chip.transact(host.write(host.REG_DECODE, [1]))
        self.chip.transact(host.write(host.REG_CTRL, host.ctrl(start=[TX, RX])))

    def clock(self, op=None):
        self.time += CLOCK_NS
        self.chip.rxd_half = self.talker.level(self.time - CLOCK_NS / 2)
        self.chip.ui_in = self.talker.level(self.time) << 3
        value = self.chip.clock(op)
        out = self.chip.uo_out
        self.listener.step(int(bool(out & TXD)), int(bool(out & TXEN)))
        return value

    def run(self, clocks: int) -> None:
        for _ in range(clocks):
            self.clock()

    def flags(self, engine: int) -> int:
        return self.chip.engines[engine].flags

    def send(self, data: bytes, limit: int = 60_000) -> int:
        """Stream a frame to eth_tx.s as the host does: a byte whenever there is room. Returns its flags."""
        for byte in eth.to_send(data):
            self.run(self.byte_clocks - 1)
            while not self.chip.room(TX):
                self.clock()
            self.clock(("write", TX, host.REG_FIFO, byte))
        for _ in range(limit):
            if self.flags(TX):
                break
            self.clock()
        flags = self.flags(TX)
        self.clock(("write", TX, host.REG_FLAGS, flags))
        return flags

    def receive(self, count: int, limit: int = 200_000) -> list[tuple[bytes, int]]:
        """Read `count` frames as the host does: reading all the time, taking what is real."""
        frames, data = [], bytearray()
        for _ in range(limit // self.byte_clocks):
            if self.chip.engines[RX].rx_fifo:
                data.append(self.clock(("read", RX, host.REG_FIFO)))
            elif self.flags(RX):
                flags = self.flags(RX)
                self.clock(("write", RX, host.REG_FLAGS, flags))
                frames.append((bytes(data), flags))
                data.clear()
                if len(frames) == count:
                    return frames
            self.run(self.byte_clocks - 1)
        raise AssertionError(f"{len(frames)} of {count} frames, and {len(data)} bytes")


def heard(data: bytes) -> bytes:
    return eth.PREAMBLE + data


# --- sending -----------------------------------------------------------------


@pytest.mark.parametrize("size", [64, 65, 333, 1518])
def test_sends_a_frame(size):
    station, data = Station(), frame(size, random.Random(size))
    assert station.send(data) == eth.TX_SENT
    station.run(40)
    assert station.listener.frames == [data] and not station.listener.jammed


def test_sends_frames_back_to_back_with_the_gap_the_standard_asks_for():
    rng = random.Random(1)
    station, frames = Station(), [frame(rng.randrange(64, 200), rng) for _ in range(4)]
    for data in frames:
        assert station.send(data) == eth.TX_SENT
    station.run(40)
    assert station.listener.frames == frames
    gaps = [start - end for start, end in zip(station.listener.starts[1:], station.listener.ends)]
    assert all(9_600 <= gap < 12_000 for gap in gaps), gaps


def test_waits_for_a_quiet_line():
    rng = random.Random(2)
    talker = EthernetTalker()
    end = talker.send(heard(frame(100, rng)), at=2_000)
    station, data = Station(talker), frame(64, rng)
    station.run(200)  # the other station has started
    assert station.send(data) == eth.TX_SENT
    station.run(40)
    assert station.listener.frames == [data]
    assert end - 300 + 9_600 <= station.listener.starts[0] <= end + 11_000


def test_waits_again_when_another_station_starts_during_the_wait():
    """A carrier at every tick of the wait, short ones like a link pulse's too, and one that ends at every
    tick of the program's loop: 9.6 us must pass after its end."""
    prog, carrier = assemble((PROGRAMS / "eth_tx.s").read_text()), 1 << 2
    cases = [(gap, length) for length in (6, 100, 500) for gap in range(1, 380)]
    cases += [(100, length) for length in range(400, 800)]
    for gap, length in cases:
        emu = Emu(prog)
        emu.tx_fifo.append(0xAA)
        end = 300 + gap + length
        for tick in range(end + 450):
            emu.levels = carrier if tick < 300 or 300 + gap <= tick < end else 0
            emu.tick()
            if emu.uo_out & TXEN:
                break
        assert end + 384 <= tick < end + 440, f"gap {gap}, carrier {length}: starts {tick - end} ticks after its end"


@pytest.mark.parametrize("late", [0, 700, 3_333, 6_400, 20_000, 49_000])
def test_jams_on_a_collision_and_sends_again_after_a_restart(late):
    rng = random.Random(late)
    talker, data = EthernetTalker(), frame(64, rng)
    station = Station(talker)
    first = Station()  # when would this frame start on a quiet line?
    first.send(data)
    first.run(40)
    talker.send(heard(frame(64, rng)), at=first.listener.starts[0] + late)
    assert station.send(data) == eth.TX_COLLISION
    station.run(40)
    assert station.listener.frames == [] and len(station.listener.jammed) == 1
    bits = station.listener.jammed[0]
    assert bits * 100 - late <= 100 * (32 + 8 + 8), f"{bits} bits sent; it must stop 32 after it notices"
    assert bits * 100 - late >= 3_200
    chip = station.chip
    chip.transact(host.write(host.REG_CTRL, host.ctrl(stop=[TX])))
    chip.transact(host.write(host.REG_CLEAR, [host.mask([TX])]))
    chip.transact(host.write(host.REG_CTRL, host.ctrl(start=[TX])))
    assert station.send(data) == eth.TX_SENT
    station.run(40)
    assert station.listener.frames == [data]


def test_a_host_that_is_too_slow_cuts_the_frame_short():
    station = Station(byte_clocks=40)
    station.send(frame(200, random.Random(3)))
    station.run(3_000)
    assert station.listener.frames == [] and station.listener.jammed


def test_link_pulses():
    emu = Emu(assemble((PROGRAMS / "eth_tx.s").read_text()))
    listener = EthernetListener(CLOCK_NS)
    for _ in range(1_300_000):
        emu.tick()
        listener.step(emu.uo_out & 1, (emu.uo_out >> 1) & 1)
    assert len(listener.pulses) == 2


# --- receiving ---------------------------------------------------------------


@pytest.mark.parametrize("size", [64, 65, 333, 1518])
def test_receives_a_frame(size):
    talker, data = EthernetTalker(), frame(size, random.Random(size))
    talker.send(heard(data), at=5_000)
    [(got, flags)] = Station(talker).receive(1)
    assert flags == eth.RX_GOOD and got == data
    assert eth.parse(got).source == A


@pytest.mark.parametrize("ppm", [-200, 200])  # both stations 100 ppm off, opposite ways
@pytest.mark.parametrize("phase", [0, 3, 6, 9])
def test_receives_with_the_clock_off_and_jitter(ppm, phase):
    rng = random.Random(phase)
    talker = EthernetTalker(ppm=ppm, jitter=13.5, rng=rng)  # what a CS8900A allows a receiver to see
    frames, time = [frame(size, rng) for size in (64, 1518, 128, 300)], 5_000.0
    for data in frames:
        time = talker.send(heard(data), at=time) + 9_300  # 9.6 us from the last bit
    assert Station(talker, phase=phase).receive(4) == [(data, eth.RX_GOOD) for data in frames]


@pytest.mark.parametrize("idle", [0, 1])
def test_receives_after_link_pulses_and_with_either_idle_level(idle):
    rng = random.Random(4)
    talker, data = EthernetTalker(idle=idle), frame(80, rng)
    if not idle:
        for at in (1_000, 4_000, 9_000):
            talker.link_pulse(at)
    talker.send(heard(data), at=20_000)
    talker.send(heard(data), at=talker.busy_until + 9_300)
    assert Station(talker).receive(2) == [(data, eth.RX_GOOD)] * 2


def test_flags_a_damaged_frame():
    rng = random.Random(5)
    data = bytearray(frame(100, rng))
    talker = EthernetTalker()
    for bit in (0, 333, 799):
        bad = bytearray(data)
        bad[bit // 8] ^= 1 << (bit % 8)
        talker.send(heard(bytes(bad)), at=talker.busy_until + 9_300)
    talker.send(heard(bytes(data)), at=talker.busy_until + 9_300)
    assert [flags for _, flags in Station(talker).receive(4)] == [eth.RX_BAD] * 3 + [eth.RX_GOOD]


def test_a_host_that_is_too_slow_gets_a_bad_frame_and_then_a_good_one():
    rng = random.Random(6)
    talker = EthernetTalker()
    talker.send(heard(frame(300, rng)), at=5_000)
    station = Station(talker, byte_clocks=40)
    assert station.receive(1)[0][1] == eth.RX_BAD
    data = frame(64, rng)
    talker.send(heard(data), at=max(talker.busy_until, station.time) + 9_300)
    station.byte_clocks = BYTE_CLOCKS
    assert station.receive(1) == [(data, eth.RX_GOOD)]


def test_two_chips_talk():
    """Each chip's line driver on the other's receive pair: a frame there, and one back."""
    rng = random.Random(7)
    one, two = Station(), Station()

    class Wire:
        def __init__(self, sender):
            self.sender = sender

        def level(self, time):
            out = self.sender.chip.uo_out
            return int(bool(out & TXD and out & TXEN))

    one.talker, two.talker = Wire(two), Wire(one)
    for sender, receiver in ((one, two), (two, one)):
        data = frame(200, rng)
        queue, got = list(eth.to_send(data)), bytearray()
        for clock in range(12_000):
            op = None
            if clock % BYTE_CLOCKS == 0 and queue and sender.chip.room(TX):
                op = ("write", TX, host.REG_FIFO, queue.pop(0))
            sender.clock(op)
            op = None
            if clock % BYTE_CLOCKS == 0 and receiver.chip.engines[RX].rx_fifo:
                op = ("read", RX, host.REG_FIFO)
            value = receiver.clock(op)
            if op:
                got.append(value)
        assert bytes(got) == data and receiver.flags(RX) == eth.RX_GOOD
