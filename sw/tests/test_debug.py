"""The bus debugging programs: an I2C recorder, an I2C fault injector and a timer of unknown lines.

The recorder is compared with an onlooker written from the I2C rules (I2cMonitor), on buses
drawn at the specification's shortest times and on real transfers. The injector is judged by what
the controller, the device and the onlooker make of the bus it has touched.
"""

import random

import pytest

import test_i2c_target as i2c
from bus_models import I2cMonitor, I2cTarget, PulledUp, i2c_wave
from pemu import debug, host
from pemu.debug import I2cLog, force_low, stretch
from pemu.emu import Emu
from test_i2c import ADDR, RISE_US, WRITE, check_timing
from test_multi import CLOCK_US, Board, firmware, pad

SCL, SDA = 2, 3  # uio bits in all four I2C programs


# --- the recorder, on buses drawn step by step ---------------------------------------------


def random_events(rng: random.Random) -> list:
    """A few transfers: bytes, repeated STARTs, empty ones, and bytes cut short."""
    events: list = []
    for _ in range(rng.randrange(1, 4)):
        events.append("start")
        events += [(rng.randrange(256), rng.random() < 0.6) for _ in range(rng.randrange(4))]
        if events[-1] != "start" and rng.random() < 0.4:
            events.append(("cut", rng.randrange(1, 8)))
        if rng.random() < 0.6:
            events.append("stop")
    return events if events[-1] == "stop" else events + ["stop"]


def spy_on(wave) -> tuple[list, list]:
    """What the recorder writes down and what the onlooker sees; one step is a clock of 20 ns."""
    prog = firmware("i2c_spy.s")
    emu, monitor, log = Emu(prog), I2cMonitor(), I2cLog()
    for clock, (scl, sda) in enumerate(wave):
        emu.uio_in = (scl << SCL) | (sda << SDA)
        if clock % prog.clkdiv == 0:
            emu.tick()
        assert emu.uio_oe == 0 and emu.uo_out == 0, "the recorder must never drive a pin"
        monitor.step(scl, sda)
        log.feed(emu.host_read())
    return log.events, monitor.events


# Fast mode: 0.6 us high, 1.3 us low, 100 ns of setup, data may move as SCL falls, and 1.3 us
# between a STOP and a START. Fast mode plus: 0.26, 0.5, 0.05 and 0.5 us.
SHORTEST = {"fast": dict(low=65, high=30, setup=5, free=65), "fast plus": dict(low=25, high=13, setup=3, free=25)}


@pytest.mark.parametrize("hold", ["shortest", "longest"])
@pytest.mark.parametrize("mode", SHORTEST)
def test_records_everything_at_the_shortest_times(mode, hold):
    t = SHORTEST[mode]
    rng = random.Random(f"{mode}/{hold}")
    for _ in range(40):
        events = random_events(rng)
        wave = i2c_wave(events, hold=0 if hold == "shortest" else t["low"] - t["setup"], **t)
        written, seen = spy_on(wave)
        assert seen == events
        assert written == events


@pytest.mark.parametrize("acknowledged", [True, False])
@pytest.mark.parametrize("bits", range(1, 9))
def test_records_a_start_or_stop_in_the_middle_of_a_byte(bits, acknowledged):
    # SDA moves while the clock after `bits` whole bits is high; the ninth is the ACK.
    wave = i2c_wave(["start", (0xA0, True)], low=65, high=30)
    for i in range(bits + 1):
        sda = int(not acknowledged) if i == bits else i & 1
        wave += [(0, sda)] * 65 + [(1, sda)] * 30
    wave += [(1, 1 - sda)] * 40
    written, seen = spy_on(wave)
    byte = [] if bits < 8 else [(0x55, acknowledged)]
    assert seen == ["start", (0xA0, True), *byte, ("cut", bits), "start" if sda else "stop"]
    assert written == seen


def test_joins_a_busy_bus_at_the_next_start():
    wave = i2c_wave(["start", (0x5A, True), (0xC3, True), "stop", "start", (0x77, False), "stop"], low=65, high=30)
    for skip in range(200, 1500, 97):  # somewhere in the first transfer
        assert spy_on(wave[skip:])[0] == ["start", (0x77, False), "stop"]


def test_a_host_that_is_too_slow_finds_the_fifo_full():
    wave = i2c_wave(["start"] + [(n, True) for n in range(6)] + ["stop"], low=65, high=30)
    emu = Emu(firmware("i2c_spy.s"))
    for scl, sda in wave:
        emu.uio_in = (scl << SCL) | (sda << SDA)
        emu.tick()
    assert len(emu.rx_fifo) == 4, "which is how the host knows that something may be missing"


def test_log_text():
    log = I2cLog()
    assert log.feed(bytes([2, 0])) == ["start"]
    assert log.feed(bytes([0xA0, 1, 0x20, 4, 4, 2, 0])) == [(0xA0, True), (0x20, False), ("cut", 3), "start"]
    log.feed(bytes([0xA1, 1, 0xC3, 3, 2, 3]))
    assert str(log) == "S 50w+ 20- /3 S 50r+ c3- P\nS P"
    with pytest.raises(ValueError, match="lost"):
        I2cLog().feed(b"\x05")


# --- the injector, between the controller firmware and a device ----------------------------


class Bus:
    """One chip with the controller on engine 0, the recorder on 2 and the injector on 3; the
    device is the target firmware on engine 1, or a model outside the chip."""

    def __init__(self, device: I2cTarget | None = None, rise_us: float = 0.0, clkdiv: int = 50):
        self.board = Board()
        self.device, self.monitor, self.log, self.trace = device, I2cMonitor(), I2cLog(), []
        self.lines = [PulledUp(round(rise_us / CLOCK_US)) for _ in (SCL, SDA)]
        controller = firmware("i2c_controller.s")
        controller.clkdiv = clkdiv
        programs = {0: controller, 2: firmware("i2c_spy.s"), 3: firmware("i2c_fault.s")}
        if device is None:
            programs[1] = firmware("i2c_target.s")
        for engine, prog in sorted(programs.items()):
            self.board.load(engine, prog)
        self.board.chip.uio_in = 0xFF
        self.board.devices.append(self._step)
        self.board.start(*programs)

    def _step(self, chip) -> None:
        assert not chip.uio_oe & chip.uio_out & 0b1100, "nothing on an I2C bus may drive a line high"
        chip.uio_in = 0
        now = []
        for line, bit in zip(self.lines, (SCL, SDA)):
            pulled = pad(chip, bit, 1) == 0
            if self.device:
                pulled |= self.device.scl_low if bit == SCL else self.device.sda_low
            now.append(line.level(pulled))
            line.commit(pulled)
            chip.uio_in |= now[-1] << bit
        if self.device:
            self.device.step(*now)
        self.monitor.step(*now)
        self.trace.append(tuple(now))

    def arm(self, command: bytes) -> None:
        self.board.send(3, command)
        self.board.run(400)

    def flags(self) -> int:
        chip = self.board.chip
        flags = chip.transact(host.read(host.REG_FLAGS, 1, 3))[1]
        chip.transact(host.write(host.REG_FLAGS, [flags], 3))
        return flags

    def transfer(self, frames) -> list[tuple[int, bool]]:
        """(byte, acknowledged) for each, as the controller saw them."""
        inbox = self.board.inbox[0]
        inbox.clear()
        self.board.send(0, b"".join(bytes([flags, data]) for data, flags in frames))
        self.board.run_until(lambda: len(inbox) == 2 * len(frames), 40_000 * len(frames))
        self.board.run(3000)  # the STOP, and the log
        self.log.feed(bytes(self.board.inbox[2]))
        self.board.inbox[2].clear()
        assert self.log.events == self.monitor.events, "the recorder and the onlooker disagree"
        return [(inbox[i], not inbox[i + 1] & 1) for i in range(0, len(inbox), 2)]

    def text(self) -> str:
        """The log since the last call."""
        text = str(self.log)
        self.log.events, self.monitor.events = [], []
        return text


def test_a_bus_a_device_a_recorder_and_an_injector_on_one_chip():
    bus = Bus()
    assert bus.board.layout.owners() == [0, 1, 1, 2, 2, 3, 3, 0]
    write = i2c.write(WRITE, b"\x20\xff\x55")
    assert bus.transfer(write) == [(WRITE, True), (0x20, True), (0xFF, True), (0x55, True)]
    assert bus.text() == "S 50w+ 20+ ff+ 55+ P"
    assert bus.flags() == 0

    bus.arm(force_low(ADDR, False, byte=2, bit=4))
    assert bus.transfer(write)[2] == (0xEF, True), "the controller reads its own byte back wrong"
    assert bus.text() == "S 50w+ 20+ ef+ 55+ P"
    assert bytes(bus.board.inbox[1]) == b"\x20\xff\x55" + b"\x20\xef\x55", "the target firmware took the spoiled byte"
    assert bus.flags() == debug.DONE

    assert bus.transfer(write)[2] == (0xFF, True), "once only"
    check_timing(bus.trace, CLOCK_US, "standard")


@pytest.mark.parametrize("clkdiv, mode", [(50, "standard"), (13, "fast")])
def test_every_bit_of_a_byte_can_be_forced_low(clkdiv, mode):
    bus = Bus(I2cTarget(ADDR), rise_us=RISE_US[mode], clkdiv=clkdiv)
    for byte in (1, 2):
        for bit in range(8):
            bus.arm(force_low(ADDR, False, byte, bit))
            data = [0xFF, 0xFF]
            bus.transfer(i2c.write(WRITE, bytes(data)))
            data[byte - 1] ^= 1 << bit
            assert bus.device.events[-3:] == [("write", data[0]), ("write", data[1]), "stop"]
            assert bus.flags() == debug.DONE
    check_timing(bus.trace, CLOCK_US, mode)


def test_a_bit_that_is_low_already_stays_low():
    bus = Bus(I2cTarget(ADDR))
    bus.arm(force_low(ADDR, False, 1, 0))
    assert bus.transfer(i2c.write(WRITE, b"\x10"))[1] == (0x10, True)
    assert bus.flags() == debug.DONE


def test_spoils_what_a_device_sends():
    bus = Bus(I2cTarget(ADDR))
    bus.device.mem[0:3] = b"\xff\xff\xff"
    bus.arm(force_low(ADDR, True, byte=2, bit=0))
    bus.transfer(i2c.write(WRITE, b"\x00", stop=False) + i2c.read(3))
    assert bus.text() == "S 50w+ 00+ S 50r+ ff+ fe+ ff- P", "in the read, not in the write to the same device"


def test_makes_a_missing_device_look_present():
    bus = Bus(I2cTarget(ADDR))
    missing = 0x33 << 1
    assert bus.transfer(i2c.write(missing, b"\x01"))[0] == (missing, False)
    bus.arm(force_low(0x33, False, byte=0, bit=None))
    assert bus.transfer(i2c.write(missing, b"\x01")) == [(missing, True), (0x01, False)]
    bus.arm(force_low(0x33, False, byte=1, bit=None))
    assert bus.transfer(i2c.write(missing, b"\x01")) == [(missing, False), (0x01, True)]
    assert bus.text() == "S 33w- 01- P\nS 33w+ 01- P\nS 33w- 01+ P"


@pytest.mark.parametrize("byte, bit, us", [(0, None, 41), (1, 6, 10), (1, 0, 20), (2, None, 102)])
def test_stretches_the_clock(byte, bit, us):
    bus = Bus(I2cTarget(ADDR))
    lows = []  # how long SCL stayed low each time, in us: a transfer left alone, and one with the fault
    for command in (b"", stretch(ADDR, False, byte, bit, us)):
        bus.arm(command)
        bus.trace.clear()
        assert [ack for _, ack in bus.transfer(i2c.write(WRITE, b"\x10\xa5\x5a"))] == [True] * 4
        assert bus.device.mem[0x10:0x12] == b"\xa5\x5a", "the controller waited"
        line = "".join(str(scl) for scl, _ in bus.trace)
        lows.append([len(low) * CLOCK_US for low in line.split("1") if low])
    clock = 8 + (9 * byte if bit is None else 9 * byte - 1 - bit)
    assert us <= lows[1][clock] < us + 1.5
    assert [n for n, (a, b) in enumerate(zip(*lows)) if abs(a - b) > 1.5] == [clock], "no other clock"
    assert bus.flags() == debug.DONE


def test_waits_for_its_own_address_and_direction():
    bus = Bus(I2cTarget(ADDR))
    bus.arm(force_low(ADDR, True, 1, 7))
    bus.device.mem[0] = 0xFF
    bus.transfer(i2c.write(0x51 << 1, b"\xff"))
    bus.transfer(i2c.write(WRITE, b"\x00\xff"))
    assert bus.flags() == 0
    assert bus.text() == "S 51w- ff- P\nS 50w+ 00+ ff+ P"
    bus.transfer(i2c.write(WRITE, b"\x00", stop=False) + i2c.read(1))
    assert bus.text() == "S 50w+ 00+ S 50r+ 7f- P"
    assert bus.flags() == debug.DONE


def test_does_not_take_data_for_an_address():
    bus = Bus(I2cTarget(ADDR))
    bus.arm(force_low(0x2A, False, 1, 7))
    bus.transfer(i2c.write(WRITE, b"\xaa" * 4))  # a falling SDA and then 0x54, again and again
    assert bus.flags() == 0
    assert bus.text() == "S 50w+ aa+ aa+ aa+ aa+ P"


@pytest.mark.parametrize("last", [0x00, 0xFF])
@pytest.mark.parametrize("ending", ["stop", "start"])
def test_gives_up_when_the_transfer_ends_first(ending, last):
    bus = Bus(I2cTarget(ADDR))
    bus.arm(force_low(ADDR, False, byte=3, bit=3))
    frames = i2c.write(WRITE, bytes([0x10, last]), stop=ending == "stop")
    bus.transfer(frames if ending == "stop" else frames + i2c.read(1))
    assert bus.flags() == debug.TOO_LATE
    assert "ef" not in bus.text()
    bus.arm(force_low(ADDR, False, byte=1, bit=4))  # and it can be armed again
    assert bus.transfer(i2c.write(WRITE, b"\xff"))[1] == (0xEF, True)
    assert bus.flags() == debug.DONE


def test_what_a_fault_can_hit():
    assert force_low(0x50, False, 0, None) == bytes([0xA0, 0, 0])
    assert force_low(0x50, True, 28, None) == bytes([0xA1, 252, 0])
    assert stretch(0x50, False, 1, 7, 1000) == bytes([0xA0, 1, 97])
    for byte, bit in ((0, 0), (29, None), (1, 8), (-1, None)):
        with pytest.raises(ValueError):
            force_low(0x50, False, byte, bit)
    for us in (1, 3000):
        with pytest.raises(ValueError):
            stretch(0x50, False, 1, 7, us)


# --- the timer -----------------------------------------------------------------------------


def time_line(line: list[int], pin: int = 3) -> list[float]:
    """The levels edges.s finds on a line given tick by tick, in ticks."""
    emu, out = Emu(firmware("edges.s")), bytearray()
    for level in line:
        emu.ui_in = level << pin
        emu.tick()
        assert emu.uio_oe == 0 and emu.uo_out == 0
        out += emu.host_read()
    return debug.levels(bytes(out), tick_ns=1)


def test_times_every_level():
    rng = random.Random(5)
    for _ in range(60):
        lengths = [rng.choice([rng.randrange(6, 40), rng.randrange(6, 300), rng.randrange(6, 1500),
                               rng.randrange(250, 270)]) for _ in range(12)]
        line = [1] * rng.randrange(3, 9)
        for i, length in enumerate(lengths):
            line += [i & 1] * length
        found = time_line(line + [0] * 12)
        assert len(found) == len(lengths)
        for before, length, measured in zip([0, *lengths], lengths, found):
            rollover = any(n >= 256 and (n % 260 < 7 or n % 260 > 253) for n in (before, length))
            assert abs(length - measured) <= (5 if rollover else 1)
        assert abs(sum(lengths) - sum(found)) <= 5, "errors do not add up"


def test_starts_with_a_whole_level():
    assert time_line([0] * 77 + [1] * 50 + [0] * 100 + [1] * 200 + [0] * 12) == pytest.approx([100, 200], abs=1)


def test_levels_refuses_other_bytes():
    with pytest.raises(ValueError):
        debug.levels(b"\x80")
    with pytest.raises(ValueError):
        debug.bit_time([])


def serial_line(chip, board: Board, pin: int):
    """An 8N1 line on that ui pin: the function returned says some text and waits for its end."""
    line: list[int] = []

    def wire(chip) -> None:
        chip.ui_in = (line.pop() if line else 1) << pin

    def say(text: bytes, baud: int) -> None:
        bits = [1, 1] + [bit for byte in text for bit in (0, *((byte >> i) & 1 for i in range(8)), 1)] + [1, 1]
        ends = [round((n + 1) * 50e6 / baud) for n in range(len(bits))]
        line[:0] = [bit for bit, start, end in zip(bits, [0, *ends], ends) for _ in range(end - start)][::-1]
        board.run_until(lambda: not line, 5_000_000)
        board.run(2000)

    chip.ui_in = 1 << pin
    board.devices.append(wire)
    return say


@pytest.mark.parametrize("baud", [9600, 57_600, 115_200, 250_000, 1_000_000])
def test_finds_the_speed_of_an_unknown_line_and_then_reads_it(baud):
    """The timer listens first; the host works out the speed and loads the receiver for it."""
    board = Board()
    say = serial_line(board.chip, board, pin=3)
    board.load(2, firmware("edges.s"))
    board.start(2)
    board.run(100)
    say(b"What speed is this?", baud)
    bit = debug.bit_time(debug.levels(bytes(board.inbox[2])))
    assert bit == pytest.approx(1e9 / baud, rel=0.005)

    receiver = firmware("uart_rx.s")
    receiver.clkdiv = max(1, round(bit / 20 / 8))
    board.chip.transact(host.write(host.REG_CTRL, host.ctrl(stop=[2])))
    board.load(2, receiver)
    board.inbox[2].clear()
    board.start(2)
    board.run(2000)
    say(b"Hello", baud)
    assert bytes(board.inbox[2]) == b"Hello"


def test_the_demo(capsys):
    """`make demo`, which the write-up quotes."""
    import demo

    demo.main()
    out = capsys.readouterr().out
    assert [line.split(maxsplit=1)[1] for line in out.splitlines() if line.startswith("  recorder")] == [
        "S 50w+ 20+ ff+ 55+ P", "S 50w+ 20+ ef+ 55+ P", "S 50w+ 20+ ff+ 55+ P", "S 33w- 01- P", "S 33w+ 01- P",
        "S 50w+ 20+ ff+ 55+ P", "S 50w+ 20+ ff+ 55+ P, 8 times meanwhile"]
    assert "received 20 ef 55" in out and out.count("injector     done") == 3
    assert "'Hello from an unknown line'" in out
