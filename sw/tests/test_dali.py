"""DALI: dali.s, an application controller, against control gear modelled from
IEC 62386, on a bus that any device pulls low (uio0, open drain)."""

from dataclasses import replace
from pathlib import Path

import pytest

from bus_models import DALI_TE_US, DaliController, DaliGear, set_uio_in, uio_drive
from pemu import dali, host
from pemu.asm import assemble
from pemu.chip import Chip
from pemu.dali import GARBLED_REPLY, YES, short
from pemu.emu import Emu

PROGRAMS = Path(__file__).resolve().parent.parent / "programs"
CONTROLLER = assemble((PROGRAMS / "dali.s").read_text())
GEAR = assemble((PROGRAMS / "dali_gear.s").read_text())
TICK_US = CONTROLLER.clkdiv / 50  # 26.04 us at 50 MHz: Te is 16 ticks


class Bench:
    """dali.s in the emulator on a bus with model control gear, and a host that waits for each reply."""

    def __init__(self, *gear: DaliGear, prog=CONTROLLER):
        self.emu = Emu(prog)
        self.gear = list(gear)
        self.ticks = 0

    def bus(self) -> int:
        level = 1
        for g in self.gear:
            level &= g.drive()
        chip = uio_drive(self.emu, 0)
        return level & (1 if chip is None else chip)

    def tick(self) -> None:
        set_uio_in(self.emu, 0, self.bus())
        self.emu.tick()
        bus = self.bus()
        for g in self.gear:
            g.step(bus)
        self.ticks += 1

    def exchange(self, command: bytes, limit: int = 4000) -> bytes:
        self.emu.host_write(command)
        reply = bytearray()
        for _ in range(limit):
            self.tick()
            reply += self.emu.host_read()
            if len(reply) == 2 and not self.emu.tx_fifo and self.emu.pc == self.emu.start and not self.emu.delay:
                return bytes(reply)
        raise AssertionError(f"no reply after {limit} ticks (got {reply.hex()})")

    def controller(self):
        return dali.blocking(self.exchange)


def test_query_and_set_a_level():
    gear = DaliGear(TICK_US, short_address=3, level=100, seed=1)
    d = Bench(gear).controller()
    assert d.send(short(3), dali.QUERY_ACTUAL_LEVEL) == 100
    assert d.send(short(3), dali.QUERY_CONTROL_GEAR_PRESENT) == YES
    assert d.send(short(3, command=False), 200) is None  # a level: no answer
    assert d.send(short(3), dali.QUERY_ACTUAL_LEVEL) == 200
    assert d.send(short(3), dali.OFF) is None
    assert d.send(dali.BROADCAST, dali.QUERY_STATUS) == 0x00  # off, and it has a short address
    assert d.send(short(4), dali.QUERY_ACTUAL_LEVEL) is None  # nobody there
    assert gear.level == 0


@pytest.mark.parametrize("reply_ms", [5.5, 8.0, 10.5])  # the window a gear must answer in
def test_answers_anywhere_in_the_window(reply_ms):
    gear = DaliGear(TICK_US, short_address=0, level=0x5A, reply_ms=reply_ms)
    d = Bench(gear).controller()
    for _ in range(3):
        assert d.send(short(0), dali.QUERY_ACTUAL_LEVEL) == 0x5A


@pytest.mark.parametrize("rate, jitter_us", [(0.9, 0), (1.1, 0), (0.9, 25), (1.1, 25), (1.0, 40),
                                             (DALI_TE_US / 500, 0), (DALI_TE_US / 333.4, 0)])
def test_a_gear_off_speed_and_jittery(rate, jitter_us):
    # A transmitter's half bits may be 366.7 to 466.7 us, and a receiver must
    # take 333.3 to 500 us: the last two cases are a gear at those ends.
    gear = DaliGear(TICK_US, short_address=9, level=0, rate=rate, jitter_us=jitter_us, seed=7)
    d = Bench(gear).controller()
    for level in (0x00, 0xFF, 0x55, 0xAA, 0x0F, 0xF0, 0x01, 0x80):
        gear.level = level
        assert d.send(short(9), dali.QUERY_ACTUAL_LEVEL) == level


def test_two_gear_answering_at_once():
    early = DaliGear(TICK_US, short_address=1, reply_ms=5.6)
    late = DaliGear(TICK_US, short_address=2, reply_ms=8.0)
    d = Bench(early, late).controller()
    assert d.send(dali.BROADCAST, dali.QUERY_CONTROL_GEAR_PRESENT) is GARBLED_REPLY
    together = [DaliGear(TICK_US, short_address=n, reply_ms=7.0) for n in (1, 2)]
    d = Bench(*together).controller()
    assert d.send(dali.BROADCAST, dali.QUERY_CONTROL_GEAR_PRESENT) == YES  # the same frame at the same time


def test_a_backward_frame_with_an_edge_missing_is_garbled():
    gear = DaliGear(TICK_US, short_address=1, level=0x5A, broken=1)
    d = Bench(gear).controller()
    assert d.send(short(1), dali.QUERY_ACTUAL_LEVEL) is GARBLED_REPLY
    assert d.send(short(1), dali.QUERY_ACTUAL_LEVEL) == 0x5A


def test_a_24_bit_frame_goes_out_and_gear_ignore_it():
    gear = DaliGear(TICK_US, short_address=1)
    d = Bench(gear).controller()
    assert d.send(0xC1, 0x02, 0x03) is None
    assert gear.log[-1] == "24-bit frame ignored"


def test_commission_four_gear():
    gear = [DaliGear(TICK_US, seed=n, jitter_us=20) for n in range(4)]
    bench = Bench(*gear)
    d = bench.controller()
    found = d.commission()
    assert sorted(found) == sorted((g.random_address, g.short_address) for g in gear)
    assert [a for _, a in found] == [0, 1, 2, 3]
    assert [r for r, _ in found] == sorted(g.random_address for g in gear)  # lowest first
    for g in gear:
        g.level = 10 + g.short_address
    for n in range(4):
        assert d.send(short(n), dali.QUERY_ACTUAL_LEVEL) == 10 + n
    # Several gear answered each COMPARE at once, at different times: the
    # controller took that as a yes, and the gear saw a framing error.
    assert any("framing error" in line for g in gear for line in g.log)


# --- the chip as control gear ----------------------------------------------------


class GearBench:
    """dali_gear.s in the emulator with pemu.dali.Gear as its host, which answers
    `answer_after` ticks after a frame comes in; a controller model on the bus,
    and any other gear models."""

    def __init__(self, controller: DaliController, gear: dali.Gear, *others: DaliGear, answer_after: int = 0):
        self.emu = Emu(GEAR)
        self.controller, self.gear, self.others = controller, gear, list(others)
        self.answer_after = answer_after
        self.frames = bytearray()
        self.answers: list = []  # (tick, bytes) to write
        self.ticks = 0
        self.late = self.dropped = 0

    def bus(self) -> int:
        level = self.controller.drive()
        for g in self.others:
            level &= g.drive()
        chip = uio_drive(self.emu, 0)
        return level & (1 if chip is None else chip)

    def tick(self) -> None:
        set_uio_in(self.emu, 0, self.bus())
        self.emu.tick()
        bus = self.bus()
        self.controller.step(bus)
        for g in self.others:
            g.step(bus)
        self.ticks += 1
        self.frames += self.emu.host_read()
        if self.emu.flags & 1:
            self.dropped += 1
            self.gear.dropped()
        if self.emu.flags & 2:  # the answer came too late: take it back
            self.late += 1
            self.emu.tx_fifo.clear()
            self.answers.clear()
        self.emu.flags = 0
        while len(self.frames) >= 2:
            self.answers.append((self.ticks + self.answer_after, self.gear.take(bytes(self.frames[:2]))))
            del self.frames[:2]
        while self.answers and self.answers[0][0] <= self.ticks:
            self.emu.host_write(self.answers.pop(0)[1])

    def run(self, gen, limit: int = 2_000_000):
        self.controller.start(gen)
        for _ in range(limit):
            if self.controller.done:
                return self.controller.result
            self.tick()
        raise AssertionError("the controller never finished")

    def exchange(self, command: bytes) -> bytes:
        """pemu.dali's exchange, carried out by the controller model."""
        reply = self.run(self.controller.send(*command[1:]))
        if reply is None:
            return bytes([dali.NO_ANSWER, 0])
        if reply == "garbled":
            return bytes([dali.GARBLED, 0])
        return bytes([dali.ANSWER, reply])


def gear_bench(*others, rate=1.0, jitter_us=0.0, answer_after=0, short_address=3):
    controller = DaliController(TICK_US, rate=rate, jitter_us=jitter_us, seed=5, check_gear=not others)
    return GearBench(controller, dali.Gear(short_address, seed=1), *others, answer_after=answer_after)


def test_the_chip_as_gear_answers():
    bench = gear_bench()
    c = bench.controller
    assert bench.run(c.send(short(3), dali.QUERY_CONTROL_GEAR_PRESENT)) == YES
    assert bench.run(c.send(short(3, command=False), 0x7F)) is None
    assert bench.run(c.send(short(3), dali.QUERY_ACTUAL_LEVEL)) == 0x7F
    assert bench.run(c.send(short(3), dali.RECALL_MAX_LEVEL)) is None
    assert bench.run(c.send(short(3), dali.QUERY_ACTUAL_LEVEL)) == 254
    assert bench.run(c.send(short(5), dali.QUERY_ACTUAL_LEVEL)) is None  # not this gear
    assert bench.gear.level == 254
    # The controller model checked the answers' timing: each began 5.5 to 10.5 ms after the frame.
    assert all(5.5 <= d <= 7.0 for d in c.reply_delays), c.reply_delays


@pytest.mark.parametrize("rate, jitter_us", [(0.9, 25), (1.1, 25), (1.0, 40), (DALI_TE_US / 500, 0),
                                             (DALI_TE_US / 333.4, 0)])
def test_the_chip_as_gear_with_a_controller_off_speed(rate, jitter_us):
    bench = gear_bench(rate=rate, jitter_us=jitter_us)
    c = bench.controller
    for level in (0x00, 0xFE, 0x55, 0xAA, 0x01, 0x80):
        assert bench.run(c.send(short(3, command=False), level)) is None
        assert bench.run(c.send(short(3), dali.QUERY_ACTUAL_LEVEL)) == level
    assert bench.dropped == 0


def test_the_chip_as_gear_drops_24_bit_frames_and_others_answers():
    other = DaliGear(TICK_US, short_address=9, level=0x42)
    bench = gear_bench(other)
    c = bench.controller
    assert bench.run(c.send(0xC1, 0x01, 0x02)) is None  # a 24-bit frame: for control devices
    assert bench.dropped == 1
    assert bench.run(c.send(short(9), dali.QUERY_ACTUAL_LEVEL)) == 0x42  # the other gear's answer
    assert bench.dropped == 2  # which the chip saw, as an 8-bit frame
    assert bench.run(c.send(short(3), dali.QUERY_CONTROL_GEAR_PRESENT)) == YES
    # A 24-bit frame whose first 16 bits are a query to this gear, and whose
    # third byte starts with a 1, so that the bus is high after its 17th bit's
    # middle edge: still not a 16-bit frame.
    assert bench.run(c.send(short(3), dali.QUERY_CONTROL_GEAR_PRESENT, 0x80)) is None
    assert bench.dropped == 3


def test_an_answer_part_way_through_the_window_is_sent():
    bench = gear_bench(answer_after=250)  # 6.5 ms after the frame, more than the 5.5 ms the gear waits anyway
    c = bench.controller
    assert bench.run(c.send(short(3), dali.QUERY_CONTROL_GEAR_PRESENT)) == YES
    assert bench.late == 0
    assert 7.0 <= c.reply_delays[-1] <= 10.5


def test_an_answer_too_late_is_not_sent():
    bench = gear_bench(answer_after=400)  # 10.4 ms
    c = bench.controller
    assert bench.run(c.send(short(3), dali.QUERY_CONTROL_GEAR_PRESENT)) is None
    assert bench.late == 1
    bench.answer_after = 0
    assert bench.run(c.send(short(3), dali.QUERY_CONTROL_GEAR_PRESENT)) == YES


def test_the_chip_as_gear_is_commissioned_with_others():
    others = [DaliGear(TICK_US, seed=n) for n in (11, 12)]
    bench = gear_bench(*others, short_address=None)
    found = dali.drive(dali.Controller().commission(), bench.exchange)
    assert sorted(a for _, a in found) == [0, 1, 2]
    assert bench.gear.short_address in (0, 1, 2)
    assert sorted([bench.gear.short_address] + [g.short_address for g in others]) == [0, 1, 2]
    d = dali.blocking(bench.exchange)
    assert d.send(short(bench.gear.short_address), dali.QUERY_CONTROL_GEAR_PRESENT) == YES


# --- both on one chip --------------------------------------------------------------


def test_the_chip_commissions_itself():
    """dali.s on engine 0 and dali_gear.s on engine 1, sharing one pin with two
    model gear: the chip's controller gives all three short addresses, its own
    gear among them. Each clock stands for a tick (26 us), as at clkdiv 1."""
    chip = Chip()
    layout = host.Layout()
    for engine, prog in ((0, CONTROLLER), (1, GEAR)):
        for transaction in layout.load(engine, replace(prog, clkdiv=1)):
            chip.transact(transaction)
    chip.transact(host.write(host.REG_CTRL, host.ctrl(start=[0, 1])))
    models = [DaliGear(TICK_US, seed=n) for n in (21, 22)]
    gear = dali.Gear(seed=3)
    replies = bytearray()
    frames = bytearray()

    def chip_pulls() -> bool:
        return bool(chip.uio_oe & 1) and not chip.uio_out & 1

    def service() -> None:
        for engine, sink in ((0, replies), (1, frames)):
            level = host.parse_status(chip.transact(host.read(host.REG_STATUS, 1, engine))[1]).rx_level
            if level:
                sink += chip.transact(host.read(host.REG_FIFO, level, engine))[1:]
        flags = chip.transact(host.read(host.REG_FLAGS, 1, 1))[1]
        if flags:
            chip.transact(host.write(host.REG_FLAGS, [flags], 1))
            if flags & 1:
                gear.dropped()
            assert not flags & 2, "the host answered too late"
        while len(frames) >= 2:
            chip.transact(host.write(host.REG_FIFO, gear.take(bytes(frames[:2])), 1))
            del frames[:2]

    def exchange(command: bytes) -> bytes:
        chip.transact(host.write(host.REG_FIFO, command, 0))
        for n in range(4000):
            models_level = 1
            for m in models:
                models_level &= m.drive()
            chip.uio_in = (chip.uio_in & ~1) | models_level
            chip.clock()
            bus = models_level & (0 if chip_pulls() else 1)
            for m in models:
                m.step(bus)
            if n % 8 == 0:
                service()
                if len(replies) >= 2:
                    reply = bytes(replies[:2])
                    del replies[:2]
                    return reply
        raise AssertionError("no reply")

    found = dali.drive(dali.Controller().commission(), exchange)
    assert sorted(a for _, a in found) == [0, 1, 2]
    addresses = sorted([gear.short_address] + [m.short_address for m in models])
    assert addresses == [0, 1, 2]
    d = dali.blocking(exchange)
    d.send(short(gear.short_address, command=False), 0x33)
    assert d.send(short(gear.short_address), dali.QUERY_ACTUAL_LEVEL) == 0x33
    assert gear.level == 0x33


def test_the_chip_as_gear_hears_a_frame_2_4_ms_after_a_collision():
    # Both gear answer a broadcast, at different times, so the bus carries no
    # good frame; the controller may send again 2.4 ms after the bus goes quiet,
    # and the chip's gear must be listening by then.
    other = DaliGear(TICK_US, short_address=9, reply_ms=9.0)
    bench = gear_bench(other)
    c = bench.controller
    assert bench.run(c.send(dali.BROADCAST, dali.QUERY_CONTROL_GEAR_PRESENT)) == "garbled"
    assert bench.run(c.send(short(3, command=False), 0x21, gap_ms=2.4)) is None
    assert bench.gear.level == 0x21
