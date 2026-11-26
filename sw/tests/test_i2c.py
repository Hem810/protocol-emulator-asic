import math
from pathlib import Path

import pytest

from bus_models import I2cTarget, PulledUp, set_uio_in, uio_drive
from pemu.asm import assemble
from pemu.emu import Emu

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "i2c_controller.s").read_text()
SCL, SDA = 2, 3  # uio bits, as in i2c_controller.s

# Flags, see the host protocol in i2c_controller.s.
START = 0x80  # START or repeated START before this byte
NACK = 0x40  # release SDA in the ACK slot: always for a write, NACK for a read
ACK = 0x00  # pull SDA low in the ACK slot: ACK a read
STOP = 0x20

ADDR = 0x50
WRITE, READ = ADDR << 1, (ADDR << 1) | 1

# Minimum times in microseconds, from the I2C specification.
# The longest rise time it allows, 30% to 70% of the supply, is 1 us in standard mode and 0.3 us
# in fast mode. An RC line takes 1.42 times that from a let go to the 0.7 x Vdd that reads high.
RISE_US = {"standard": 1.42, "fast": 0.43}
TIMING = {
    "standard": dict(high=4.0, low=4.7, hd_sta=4.0, su_sta=4.7, su_sto=4.0, buf=4.7, su_dat=0.25),
    "fast": dict(high=0.6, low=1.3, hd_sta=0.6, su_sta=0.6, su_sto=0.6, buf=1.3, su_dat=0.1),
}


class Bench:
    def __init__(self, target: I2cTarget, source: str = SOURCE, rise_us: float = 0.0):
        self.emu = Emu(assemble(source))
        self.target = target
        self.trace: list[tuple[int, int]] = []  # (scl, sda) after every tick
        self.rx = bytearray()
        self.scl = self.sda = 1
        self.tick_us = self.emu.prog.clkdiv / 50  # 50 MHz clock
        rise = math.ceil(rise_us / self.tick_us - 1e-9)
        self.lines = (PulledUp(rise), PulledUp(rise))

    def _pulled(self) -> tuple[bool, bool]:
        """Wired-AND of the controller and the target."""
        pulled = []
        for bit, target_low in ((SCL, self.target.scl_low), (SDA, self.target.sda_low)):
            drive = uio_drive(self.emu, bit)
            assert drive != 1, "an I2C controller must never drive a line high"
            pulled.append(drive == 0 or target_low)
        return pulled[0], pulled[1]

    def _bus(self) -> tuple[int, int]:
        scl, sda = (line.level(pulled) for line, pulled in zip(self.lines, self._pulled()))
        return scl, sda

    def tick(self) -> None:
        set_uio_in(self.emu, SCL, self.scl)
        set_uio_in(self.emu, SDA, self.sda)
        self.emu.tick()
        other_pins = ~((1 << SCL) | (1 << SDA)) & 0xFF
        assert self.emu.uio_oe & other_pins == 0 and self.emu.uo_out == 0, "only SCL and SDA may be used"
        self.target.step(*self._bus())
        self.scl, self.sda = self._bus()  # includes the target's reaction
        for line, pulled in zip(self.lines, self._pulled()):
            line.commit(pulled)
        self.trace.append((self.scl, self.sda))
        self.rx += self.emu.host_read()

    def transfer(self, frames: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Send (byte, flags) frames; return (byte seen on the bus, ACK level) for each."""
        self.rx.clear()
        for data, flags in frames:
            self.emu.host_write(bytes([flags, data]))
        for _ in range(1000 * len(frames)):
            if len(self.rx) == 2 * len(frames):
                break
            self.tick()
        else:
            raise AssertionError(f"only {len(self.rx)} of {2 * len(frames)} bytes came back")
        for _ in range(40 + self.target.stretch):  # let a STOP finish
            self.tick()
        return [(self.rx[2 * i], self.rx[2 * i + 1] & 1) for i in range(len(frames))]


def check_timing(trace, tick_us: float, mode: str = "standard") -> int:
    """Check a bus trace against the I2C minimum times. Returns the shortest SCL period in ticks."""
    t = {name: math.ceil(us / tick_us - 1e-9) for name, us in TIMING[mode].items()}

    scl_edge = sda_edge = last_rise = last_stop = pending_start = None
    min_period = None
    prev_scl, prev_sda = 1, 1
    for now, (scl, sda) in enumerate(trace):
        if scl != prev_scl:
            if scl_edge is not None:
                assert now - scl_edge >= (t["low"] if scl else t["high"]), f"SCL pulse too short at tick {now}"
            if scl:
                assert sda == prev_sda, f"SDA changed on the SCL rising edge at tick {now}"
                assert sda_edge is None or now - sda_edge >= t["su_dat"], f"data setup at tick {now}"
                if last_rise is not None:
                    period = now - last_rise
                    min_period = period if min_period is None else min(min_period, period)
                last_rise = now
            elif pending_start is not None:
                assert now - pending_start >= t["hd_sta"], f"START hold too short at tick {now}"
                pending_start = None
            scl_edge = now
        if sda != prev_sda:
            if scl and prev_scl:
                if sda == 0:  # START
                    assert scl_edge is None or now - scl_edge >= t["su_sta"], f"START setup at tick {now}"
                    assert last_stop is None or now - last_stop >= t["buf"], f"bus free time at tick {now}"
                    pending_start = now
                else:  # STOP
                    assert now - scl_edge >= t["su_sto"], f"STOP setup too short at tick {now}"
                    last_stop = now
            sda_edge = now
        prev_scl, prev_sda = scl, sda
    return min_period


REGISTER_READ = [
    (WRITE, START | NACK),
    (0x20, NACK),
    (READ, START | NACK),
    (0xFF, ACK),
    (0xFF, ACK),
    (0xFF, NACK | STOP),
]


def test_i2c_write():
    bench = Bench(I2cTarget(ADDR))
    result = bench.transfer(
        [(WRITE, START | NACK), (0x10, NACK), (0xDE, NACK), (0xAD, NACK | STOP)]
    )

    assert result == [(WRITE, 0), (0x10, 0), (0xDE, 0), (0xAD, 0)]  # every byte ACKed
    assert bench.target.events == [
        "start",
        ("addr", ADDR, "w"),
        ("write", 0x10),
        ("write", 0xDE),
        ("write", 0xAD),
        "stop",
    ]
    assert bench.target.mem[0x10:0x12] == b"\xde\xad"
    assert bench.trace[-1] == (1, 1), "bus must end idle"


def test_i2c_register_read_with_repeated_start():
    bench = Bench(I2cTarget(ADDR))
    bench.target.mem[0x20:0x23] = b"\x11\xa5\x00"
    result = bench.transfer(REGISTER_READ)

    assert result == [(WRITE, 0), (0x20, 0), (READ, 0), (0x11, 0), (0xA5, 0), (0x00, 1)]
    assert bench.target.events == [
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


def test_i2c_two_transactions_back_to_back():
    bench = Bench(I2cTarget(ADDR))
    bench.transfer([(WRITE, START | NACK), (0x00, NACK), (0x77, NACK | STOP)])
    result = bench.transfer([(WRITE, START | NACK), (0x00, NACK | STOP)])
    result += bench.transfer([(READ, START | NACK), (0xFF, NACK | STOP)])

    assert result == [(WRITE, 0), (0x00, 0), (READ, 0), (0x77, 1)]
    assert bench.target.events.count("start") == 3
    assert bench.target.events.count("stop") == 3
    check_timing(bench.trace, bench.tick_us)


def test_i2c_nack_from_missing_device():
    bench = Bench(I2cTarget(ADDR))
    absent = 0x42 << 1
    result = bench.transfer([(absent, START | NACK | STOP)])

    assert result == [(absent, 1)]
    assert bench.target.events == ["start", ("addr", 0x42, "w"), "stop"]


def test_i2c_standard_mode_timing():
    bench = Bench(I2cTarget(ADDR))
    bench.transfer(REGISTER_READ)

    assert bench.tick_us == 1.0
    min_period = check_timing(bench.trace, bench.tick_us, "standard")
    assert 1000 / (min_period * bench.tick_us) == 100  # kHz


def test_i2c_fast_mode_timing():
    source = SOURCE.replace(".clkdiv 50", ".clkdiv 13")
    assert source != SOURCE
    bench = Bench(I2cTarget(ADDR), source)
    bench.target.mem[0x20:0x23] = b"\x11\xa5\x00"
    result = bench.transfer(REGISTER_READ)

    assert [byte for byte, _ in result[3:]] == [0x11, 0xA5, 0x00]
    min_period = check_timing(bench.trace, bench.tick_us, "fast")
    assert 380 < 1000 / (min_period * bench.tick_us) <= 400  # kHz


@pytest.mark.parametrize("stretch", [1, 7, 60])
def test_i2c_clock_stretching(stretch):
    bench = Bench(I2cTarget(ADDR, stretch=stretch))
    bench.target.mem[0x05] = 0xC3
    result = bench.transfer(
        [(WRITE, START | NACK), (0x05, NACK), (READ, START | NACK), (0xFF, NACK | STOP)]
    )

    assert result == [(WRITE, 0), (0x05, 0), (READ, 0), (0xC3, 1)]
    assert bench.target.events[-1] == "stop"
    check_timing(bench.trace, bench.tick_us)


@pytest.mark.parametrize("mode", ["standard", "fast"])
def test_i2c_with_the_slowest_rise_the_standard_allows(mode):
    # SCL's high time counts from when it reads high (the `wait 1, SCL` that
    # also waits out clock stretching), so a slow rise stretches the clock
    # instead of shortening the high time.
    source = SOURCE if mode == "standard" else SOURCE.replace(".clkdiv 50", ".clkdiv 13")
    bench = Bench(I2cTarget(ADDR, stretch=3), source, rise_us=RISE_US[mode])
    bench.target.mem[0x20:0x23] = b"\x11\xa5\x00"
    result = bench.transfer(REGISTER_READ)
    assert result == [(WRITE, 0), (0x20, 0), (READ, 0), (0x11, 0), (0xA5, 0), (0x00, 1)]
    assert bench.target.events[-1] == "stop"
    check_timing(bench.trace, bench.tick_us, mode)
