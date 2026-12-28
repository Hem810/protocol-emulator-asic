"""Behavioural bus models for testing programs in the emulator.

Each model is stepped once per emulator tick with the levels on the bus. They
follow the protocol, not the firmware, so an ordering or timing mistake in a
program shows up as a wrong transaction or a failed assertion.
"""

import zlib
from pemu.emu import Emu


def uio_drive(emu: Emu, bit: int) -> int | None:
    """Level the engine drives on uio[bit], or None while the pin floats."""
    if (emu.uio_oe >> bit) & 1:
        return (emu.uio_out >> bit) & 1
    return None


def set_uio_in(emu: Emu, bit: int, level: int) -> None:
    emu.uio_in = (emu.uio_in & ~(1 << bit)) | (level << bit)


class PulledUp:
    """An open-drain line with a pull-up: low while anything pulls it, and
    after it is let go, low for `rise_ticks` more ticks while the pull-up
    charges the line, then high.

    `level(pulled)` is what the line reads this tick if it is pulled or not;
    `commit(pulled)` ends the tick. A line starts high.
    """

    def __init__(self, rise_ticks: int = 0):
        self.rise_ticks = rise_ticks
        self._released = rise_ticks  # ticks since the line was let go

    def level(self, pulled: bool) -> int:
        return int(not pulled and self._released + 1 > self.rise_ticks)

    def commit(self, pulled: bool) -> None:
        self._released = 0 if pulled else self._released + 1


class SpiTarget:
    """MSB-first SPI target in any of the four modes.

    Shifts out `responses` one byte after another and records the bytes it
    receives, grouped by CS-low period, in `transactions`.

    The leading edge is SCK leaving its idle level (CPOL), the trailing edge
    SCK returning to it. MOSI must be steady for at least a tick before the
    edge that samples it. With CPHA 0 the target samples MOSI on the leading
    edge and changes MISO on the trailing edge, and the first bit is on MISO as
    soon as CS falls. With CPHA 1 it changes MISO on the leading edge and
    samples on the trailing edge.
    """

    def __init__(self, responses: bytes = b"", mode: int = 0):
        self.cpol, self.cpha = mode >> 1, mode & 1
        self.responses = bytes(responses)
        self._sent = 0  # response bytes the controller has read in full
        self.transactions: list[bytes] = []
        self.miso = 1
        self._cs, self._sck = 1, self.cpol
        self._rx: list[int] = []
        self._shift = self._nbits = 0
        self._out = self._out_bits = 0
        self._mosi_at_lead = 0
        self._mosi = 0  # MOSI on the previous tick

    def _next_byte(self) -> None:
        self._out = self.responses[self._sent] if self._sent < len(self.responses) else 0xFF
        self._out_bits = 0

    def _present(self) -> None:
        assert self._out_bits < 8, "more shift edges than bits"
        self.miso = (self._out >> (7 - self._out_bits)) & 1
        self._out_bits += 1

    def step(self, cs: int, sck: int, mosi: int) -> None:
        idle = self.cpol
        if self._cs and not cs:  # CS falls: start of transaction
            assert sck == idle, f"SCK must idle {'high' if idle else 'low'} when CS falls (mode {2 * self.cpol + self.cpha})"
            self._rx, self._shift, self._nbits = [], 0, 0
            self._next_byte()
            if not self.cpha:
                self._present()
        elif not self._cs and cs:  # CS rises: end of transaction
            assert sck == idle, "SCK must be at its idle level when CS rises"
            assert self._nbits == 0, "CS rose in the middle of a byte"
            self.transactions.append(bytes(self._rx))
            self.miso = 1
        elif not cs:
            leading = sck != self._sck and sck != idle
            trailing = sck != self._sck and sck == idle
            if leading:
                self._mosi_at_lead = mosi
            if (leading, trailing)[self.cpha]:  # sample MOSI
                assert mosi == self._mosi, "MOSI changed on the sampling edge: no setup time"
                self._shift = (self._shift << 1) | mosi
                self._nbits += 1
                if self._nbits == 8:
                    self._rx.append(self._shift)
                    self._shift = self._nbits = 0
                    self._sent += 1  # the controller has now read the whole response byte
                    self._next_byte()
            elif (trailing, leading)[self.cpha]:  # shift MISO
                self._present()
            elif sck != idle:
                assert mosi == self._mosi_at_lead, "MOSI changed between the leading and trailing edges"
        self._cs, self._sck, self._mosi = cs, sck, mosi


class I2cTarget:
    """I2C memory device, 24xx-EEPROM style, that also logs what happens on the bus.

    After its address with the write bit, the first byte sets the memory
    pointer and later bytes are stored. Reads return memory from the pointer.

    `stretch` holds SCL low for that many ticks after every falling edge
    while the device is addressed.
    `events` holds "start", "stop", ("addr", address, "r" | "w"), ("write",
    byte) and ("read", byte) in the order they happened.
    """

    def __init__(self, address: int = 0x50, stretch: int = 0):
        self.address = address
        self.stretch = stretch
        self.mem = bytearray(256)
        self.ptr = 0
        self.events: list = []
        self.sda_low = False  # True while this device pulls SDA low
        self.scl_low = False  # True while this device stretches the clock
        self._scl = self._sda = 1
        self._mode = "idle"  # idle, addr, write, read
        self._next_mode = "idle"
        self._count = 0  # SCL rising edges seen in the current 9-bit frame
        self._shift = 0
        self._out = 0
        self._expect_ptr = False
        self._controller_acked = False
        self._stretch_left = 0

    def step(self, scl: int, sda: int) -> None:
        if self._stretch_left:
            self._stretch_left -= 1
            self.scl_low = self._stretch_left > 0

        if scl and self._scl and sda != self._sda:
            self.sda_low = False
            if sda == 0:
                self.events.append("start")
                self._mode, self._count, self._shift = "addr", 0, 0
            else:
                self.events.append("stop")
                self._mode = "idle"
        elif self._mode != "idle":
            if scl and not self._scl:
                self._count += 1
                if self._count <= 8:
                    self._shift = (self._shift << 1) | sda
                elif self._mode == "read":
                    self._controller_acked = sda == 0
            elif self._scl and not scl:
                self._on_scl_fall()
        self._scl, self._sda = scl, sda

    def _on_scl_fall(self) -> None:
        count = self._count
        if self.stretch:
            self._stretch_left = self.stretch
            self.scl_low = True

        if self._mode == "read":
            if 1 <= count <= 7:
                self.sda_low = not (self._out >> (7 - count)) & 1
            elif count == 8:
                self.sda_low = False  # the ACK slot belongs to the controller
            elif count == 9:
                self._count = 0
                if self._controller_acked:
                    self._load_read_byte()
                else:
                    self._mode = "idle"
        elif count == 8:  # addr or write: a full byte has arrived
            byte, self._shift = self._shift, 0
            if self._mode == "addr":
                read = byte & 1
                self.events.append(("addr", byte >> 1, "r" if read else "w"))
                ack = (byte >> 1) == self.address
                self._next_mode = ("read" if read else "write") if ack else "idle"
                self._expect_ptr = not read
            else:
                ack = True
                self.events.append(("write", byte))
                if self._expect_ptr:
                    self.ptr, self._expect_ptr = byte, False
                else:
                    self.mem[self.ptr] = byte
                    self.ptr = (self.ptr + 1) & 0xFF
            self.sda_low = ack
        elif count == 9:  # end of the ACK slot
            self.sda_low = False
            self._count = 0
            self._mode = self._next_mode
            if self._mode == "read":
                self._load_read_byte()

    def _load_read_byte(self) -> None:
        self._out = self.mem[self.ptr]
        self.ptr = (self.ptr + 1) & 0xFF
        self.events.append(("read", self._out))
        self.sda_low = not self._out >> 7


class I2cMonitor:
    """What an onlooker reads off an I2C bus, by the rules of the specification: SDA moving while
    SCL is high is a START or a STOP, and a bit is SDA while SCL is high.

    `events` holds "start", "stop", (byte, acknowledged) once the ninth clock is high, and
    ("cut", n) before a START or STOP that comes after n whole bits of a byte, 1 to 8.
    """

    def __init__(self):
        self.events: list = []
        self._scl = self._sda = 1
        self._bits: list[int] | None = None  # None between a STOP and a START

    def step(self, scl: int, sda: int) -> None:
        if scl and self._scl and sda != self._sda:
            if self._bits is not None:
                # The bit that is on the clock now is not a whole one: it changed.
                whole = len(self._bits) - 1
                if whole > 0:
                    self.events.append(("cut", whole))
            if sda == 0:
                self.events.append("start")
                self._bits = []
            elif self._bits is not None:
                self.events.append("stop")
                self._bits = None
        elif self._bits is not None and scl and not self._scl:
            if len(self._bits) == 9:
                self._bits = []
            self._bits.append(sda)
            if len(self._bits) == 9:
                byte = sum(bit << (7 - n) for n, bit in enumerate(self._bits[:8]))
                self.events.append((byte, sda == 0))
        self._scl, self._sda = scl, sda


def i2c_wave(events: list, low: int, high: int, setup: int = 1, hold: int = 0, free: int | None = None):
    """(scl, sda) for every step of a bus on which `events` happen, in I2cMonitor's terms. SCL is
    low for `low` steps and high for `high`; SDA moves `hold` steps after SCL falls, and not less
    than `setup` before it rises; a START or STOP is `high` steps from the clock edges beside it,
    and a STOP `free` steps from the next START."""
    assert hold + setup <= low
    free = low if free is None else free
    sda = 1
    out = [(1, 1)] * free

    def clock(bit: int):
        nonlocal sda
        out.extend([(0, sda)] * hold)
        sda = bit
        out.extend([(0, sda)] * (low - hold))
        out.extend([(1, sda)] * high)

    for n, event in enumerate(events):
        if event == "start":
            if n and events[n - 1] != "stop":
                clock(1)  # a repeated START: let both lines go high first
            sda = 0
            out.extend([(1, 0)] * high)
        elif event == "stop":
            if n and events[n - 1] != "start":
                clock(0)
            sda = 1
            out.extend([(1, 1)] * free)
        elif event[0] == "cut":
            for i in range(event[1]):  # any bits will do
                clock((n + i) & 1)
        else:
            byte, acknowledged = event
            for i in range(7, -1, -1):
                clock((byte >> i) & 1)
            clock(int(not acknowledged))
    return out


# IEEE 1149.1 TAP controller: state -> (next state if TMS is 0, if TMS is 1).
TAP_NEXT = {
    "Test-Logic-Reset": ("Run-Test/Idle", "Test-Logic-Reset"),
    "Run-Test/Idle": ("Run-Test/Idle", "Select-DR-Scan"),
    "Select-DR-Scan": ("Capture-DR", "Select-IR-Scan"),
    "Capture-DR": ("Shift-DR", "Exit1-DR"),
    "Shift-DR": ("Shift-DR", "Exit1-DR"),
    "Exit1-DR": ("Pause-DR", "Update-DR"),
    "Pause-DR": ("Pause-DR", "Exit2-DR"),
    "Exit2-DR": ("Shift-DR", "Update-DR"),
    "Update-DR": ("Run-Test/Idle", "Select-DR-Scan"),
    "Select-IR-Scan": ("Capture-IR", "Test-Logic-Reset"),
    "Capture-IR": ("Shift-IR", "Exit1-IR"),
    "Shift-IR": ("Shift-IR", "Exit1-IR"),
    "Exit1-IR": ("Pause-IR", "Update-IR"),
    "Pause-IR": ("Pause-IR", "Exit2-IR"),
    "Exit2-IR": ("Shift-IR", "Update-IR"),
    "Update-IR": ("Run-Test/Idle", "Select-DR-Scan"),
}


class Tap:
    """A JTAG test access port, following IEEE 1149.1, with three instructions.

    BYPASS (all ones, and any code it does not know) selects a 1-bit register
    that captures 0. IDCODE (1, selected by Test-Logic-Reset) captures
    `idcode`. USER (2) selects a `user_length`-bit register that keeps what is
    shifted into it. Capture-IR loads ...0001.

    On the rising edge of TCK it samples TMS and TDI, captures or shifts, and
    moves to its next state. On the falling edge it updates the IR or the USER
    register in Update-IR / Update-DR, and puts the next bit on TDO in
    Shift-IR / Shift-DR. `tdo` is None while TDO is not driven.

    TMS and TDI must be steady on the tick before a rising edge and the tick
    after it. `updates` logs ("ir", value) and ("dr", instruction, value).
    """

    IDCODE, USER = 1, 2

    def __init__(self, idcode: int, ir_length: int = 4, user_length: int = 40):
        assert idcode & 1, "bit 0 of an IDCODE is 1"
        self.idcode, self.ir_length, self.user_length = idcode, ir_length, user_length
        self.state = "Test-Logic-Reset"
        self.ir = self.IDCODE
        self.user = 0
        self.tdo: int | None = None
        self.updates: list = []
        self._shift, self._length = 0, 1
        self._tck, self._tms, self._tdi = 0, 1, 0
        self._just_rose = False

    def _selected(self) -> tuple[int, int]:
        """The data register the IR selects: (captured value, length)."""
        if self.ir == self.IDCODE:
            return self.idcode, 32
        if self.ir == self.USER:
            return self.user, self.user_length
        return 0, 1  # BYPASS

    def step(self, tck: int, tms: int, tdi: int) -> None:
        if self._just_rose:
            assert (tms, tdi) == (self._tms, self._tdi), "TMS or TDI changed on the tick after a rising edge of TCK"
            self._just_rose = False
        if tck and not self._tck:
            assert (tms, tdi) == (self._tms, self._tdi), "TMS or TDI changed on a rising edge of TCK"
            self._rise(tms, tdi)
            self._just_rose = True
        elif self._tck and not tck:
            self._fall()
        self._tck, self._tms, self._tdi = tck, tms, tdi

    def _rise(self, tms: int, tdi: int) -> None:
        state = self.state
        if state == "Test-Logic-Reset":
            self.ir = self.IDCODE
        elif state == "Capture-DR":
            self._shift, self._length = self._selected()
        elif state == "Capture-IR":
            self._shift, self._length = 0b01, self.ir_length
        elif state in ("Shift-DR", "Shift-IR"):
            self._shift = (self._shift >> 1) | (tdi << (self._length - 1))
        self.state = TAP_NEXT[state][tms]

    def _fall(self) -> None:
        if self.state == "Update-IR":
            self.ir = self._shift
            self.updates.append(("ir", self.ir))
        elif self.state == "Update-DR":
            if self.ir == self.USER:
                self.user = self._shift
            self.updates.append(("dr", self.ir, self._shift))
        self.tdo = self._shift & 1 if self.state in ("Shift-DR", "Shift-IR") else None


class TapChain:
    """TAPs in a daisy chain: TDI goes into the first, TDO comes out of the last.

    An undriven TDO between two TAPs reads as 1 (a pull-up).
    """

    def __init__(self, *taps: Tap):
        self.taps = taps

    @property
    def tdo(self) -> int | None:
        return self.taps[-1].tdo

    def step(self, tck: int, tms: int, tdi: int) -> None:
        # Each TAP's TDO only changes on a falling edge, so read them all first.
        inputs = [tdi] + [1 if tap.tdo is None else tap.tdo for tap in self.taps[:-1]]
        for tap, level in zip(self.taps, inputs):
            tap.step(tck, tms, level)


def uart_line(
    data: bytes, bit_ticks: float = 8.0, start: float = 20.0, gap: float = 0.0, bad_stop: frozenset = frozenset()
) -> list[int]:
    """The line a UART transmitter (8N1, LSB first) drives, one level per tick.

    The first start bit begins `start` ticks in; neither it nor `bit_ticks` has
    to be a whole number, so the edges can fall anywhere between ticks. `gap` is
    extra idle time after each stop bit. Bytes whose index is in `bad_stop` are
    sent with a low stop bit.
    """
    edges = []  # (time, new level)
    time = start
    for index, byte in enumerate(data):
        bits = [0] + [(byte >> i) & 1 for i in range(8)] + [0 if index in bad_stop else 1]
        for bit in bits:
            edges.append((time, bit))
            time += bit_ticks
        edges.append((time, 1))  # idle
        time += gap
    line, level = [], 1
    for tick in range(int(time) + 40):
        while edges and edges[0][0] <= tick:
            level = edges.pop(0)[1]
        line.append(level)
    return line


def spi_controller_steps(
    transactions: list[bytes], half: int, setup: int | None = None, gap: int = 0, idle: int = 20, mode: int = 0
) -> list[tuple[int, int, int, bool]]:
    """What an SPI controller (MSB first, in the given mode) drives, tick by tick.

    Each step is (cs, sck, mosi, sample). `sample` marks the tick of the edge
    on which the controller reads MISO: the leading edge with CPHA 0, the
    trailing edge with CPHA 1. MOSI changes `half` ticks before the leading
    edge with CPHA 0 and on the leading edge with CPHA 1. Every SCK phase lasts
    `half` ticks; the first leading edge comes `setup` ticks after CS falls
    (`half` by default); `gap` adds idle time between bytes; CS is high for
    `idle` ticks around each transaction.
    """
    pol, cpha = mode >> 1, mode & 1
    act = 1 - pol
    steps = [(1, pol, 0, False)] * idle
    for data in transactions:
        mosi, first = 0, True
        for index, byte in enumerate(data):
            for bit in range(7, -1, -1):
                low = half
                if bit == 7:
                    low = (half if setup is None else setup) if index == 0 else half + gap
                if cpha:
                    steps += [(0, pol, mosi, not first)] + [(0, pol, mosi, False)] * (low - 1)
                    mosi = (byte >> bit) & 1
                    steps += [(0, act, mosi, False)] * half
                else:
                    mosi = (byte >> bit) & 1
                    steps += [(0, pol, mosi, False)] * low
                    steps += [(0, act, mosi, True)] + [(0, act, mosi, False)] * (half - 1)
                first = False
        steps += [(0, pol, mosi, bool(cpha))] + [(0, pol, mosi, False)] * (half - 1)
        steps += [(1, pol, 0, False)] * idle
    return steps


class Ws2812Chain:
    """WS2812B LEDs in a chain, fed the data line one level per tick of `tick_ns`.

    Each bit is judged by the WS2812B datasheet, with its 150 ns tolerance:
    a 0 is high 250-550 ns then low 700-1000 ns, a 1 is high 650-950 ns then
    low 300-600 ns. Low for 50 us or more is a reset: the first LED keeps the
    first 24 bits, the next LED the next 24, and so on, and all of them show
    what they got. Anything else fails an assertion. `colours` holds each LED's
    (green, red, blue), None until it has been set; `frames` counts resets that
    followed data.
    """

    HIGH = {0: (250, 550), 1: (650, 950)}
    LOW = {0: (700, 1000), 1: (300, 600)}
    RESET_NS = 50_000

    def __init__(self, count: int, tick_ns: float):
        self.count, self.tick_ns = count, tick_ns
        self.colours: list[tuple[int, int, int] | None] = [None] * count
        self.frames = 0
        self._level, self._run = 0, 0  # current level and how many ticks it has lasted
        self._bits: list[int] = []
        self._last: int | None = None  # the bit whose low time is being measured

    def step(self, level: int) -> None:
        if level == self._level:
            self._run += 1
            if not level and self._run * self.tick_ns >= self.RESET_NS and (self._bits or self._last is not None):
                self._latch()
            return
        ns = self._run * self.tick_ns
        if level:  # a low period ended
            if self._last is not None:
                lo, hi = self.LOW[self._last]
                assert lo <= ns <= hi, f"low for {ns:.0f} ns after a {self._last}: outside {lo}-{hi} ns"
                self._last = None
        else:  # a high pulse ended: that is a bit
            bit = next((b for b, (lo, hi) in self.HIGH.items() if lo <= ns <= hi), None)
            assert bit is not None, f"a high pulse of {ns:.0f} ns is neither a 0 nor a 1"
            self._bits.append(bit)
            self._last = bit
        self._level, self._run = level, 1

    def _latch(self) -> None:
        bits, self._bits, self._last = self._bits, [], None
        for led in range(self.count):
            chunk = bits[24 * led : 24 * led + 24]
            if len(chunk) < 24:
                break
            g, r, b = (int("".join(map(str, chunk[i : i + 8])), 2) for i in (0, 8, 16))
            self.colours[led] = (g, r, b)
        self.frames += 1


def onewire_crc(data: bytes) -> int:
    """The 1-Wire CRC, bit by bit (the host code uses a table)."""
    crc = 0
    for byte in data:
        for i in range(8):
            mix = (crc ^ (byte >> i)) & 1
            crc >>= 1
            if mix:
                crc ^= 0x8C
    return crc


class OneWireDevice:
    """A 1-Wire device: ROM commands, and an 8-byte scratchpad like a DS18B20's.

    ROM commands: READ ROM (0x33), MATCH ROM (0x55), SKIP ROM (0xCC) and SEARCH
    ROM (0xF0). Once selected: WRITE SCRATCHPAD (0x4E) stores bytes from byte 0
    on, READ SCRATCHPAD (0xBE) sends the 8 bytes and their CRC.

    After a reset it waits `wait_us` and then pulls low for `low_us` (the
    presence pulse; the standard allows 15-60 and 60-240). To send a 0 it holds
    the bus low for `hold_us` from the master's falling edge; the standard
    promises at least 15. `flip` is the index of a bit it sends wrong, as noise
    on the bus would, in the next READ SCRATCHPAD (0-71: the data, then the CRC).
    """

    def __init__(self, serial: int, family: int = 0x28, wait_us: float = 30, low_us: float = 120, hold_us: float = 30):
        body = bytes([family]) + serial.to_bytes(6, "little")
        self.rom = body + bytes([onewire_crc(body)])
        self.wait_us, self.low_us, self.hold_us = wait_us, low_us, hold_us
        self.scratchpad = bytearray(8)
        self.flip: int | None = None
        self.commands: list[int] = []  # ROM and function command bytes received
        self._session = None
        self._want = None  # what the session waits for: "recv", ("send", bit), or None when idle
        self._low = (0.0, 0.0)  # the device holds the bus low from, until

    def holding(self, now: float) -> bool:
        return self._low[0] <= now < self._low[1]

    def on_reset(self, now: float) -> None:
        self._low = (now + self.wait_us, now + self.wait_us + self.low_us)
        self._session = self._run()
        self._want = next(self._session)

    def on_fall(self, now: float) -> None:
        if self._want == ("send", 0):
            self._low = (now, now + self.hold_us)

    def on_slot(self, written: int) -> None:
        if self._want is None:
            return
        if self._want != "recv":
            assert written == 1, "the master held the bus low through a slot in which the device sends"
        try:
            self._want = self._session.send(written if self._want == "recv" else None)
        except StopIteration:
            self._want = None

    def _recv(self, bits: int):
        value = 0
        for i in range(bits):
            value |= (yield "recv") << i
        return value

    def _send(self, data: bytes):
        for byte in data:
            for i in range(8):
                yield ("send", (byte >> i) & 1)

    def _run(self):
        rom = int.from_bytes(self.rom, "little")
        command = yield from self._recv(8)
        self.commands.append(command)
        if command == 0x33:
            yield from self._send(self.rom)
        elif command == 0x55:
            if (yield from self._recv(64)) != rom:
                return
        elif command == 0xF0:
            for i in range(64):
                bit = (rom >> i) & 1
                yield ("send", bit)
                yield ("send", bit ^ 1)
                if (yield "recv") != bit:
                    return
            return
        elif command != 0xCC:
            return
        function = yield from self._recv(8)
        self.commands.append(function)
        if function == 0x4E:
            for i in range(8):
                self.scratchpad[i] = yield from self._recv(8)
        elif function == 0xBE:
            data = bytearray(self.scratchpad + bytes([onewire_crc(self.scratchpad)]))
            if self.flip is not None:
                data[self.flip // 8] ^= 1 << (self.flip % 8)
                self.flip = None
            yield from self._send(bytes(data))


class OneWireBus:
    """A 1-Wire bus with a pull-up, the master's pin and some devices.

    Each tick: read `level()` (the bus as it is now), then `step(master_low)`
    with whether the master pulls low for the coming tick. Times are in us.
    The master's pulses are checked against the standard-speed timings: a
    reset is low for 480-960 us and the next slot starts at least 480 us after
    it ends; a slot is low for 1-15 us (a 1, or a read) or 60-120 us (a 0),
    slots start at least 60 us apart, and the bus is high for at least 1 us
    between them.

    A released bus takes `rise_us` to rise: the pull-up charging the cable and
    the devices on it (4.7k and 1 nF reach the 0.7 x Vdd that counts as high
    in about 5.7 us). It reads low until then, the time it is low counts it,
    and the devices see the end of a reset pulse only then.
    """

    def __init__(self, *devices: OneWireDevice, tick_us: float, rise_us: float = 2.5):
        self.devices, self.tick_us, self.rise_us = devices, tick_us, rise_us
        self.now, self._ticks = 0.0, 0  # now is ticks * tick_us, so that 0.2 us ticks do not drift
        self.resets = 0
        self._master_low = False
        self._fell = 0.0
        self._high_at = -1e9  # when the bus last rose to high, or will
        self._was_pulled = False
        self._next_slot = 0.0  # earliest time the next slot may start

    def _pulled(self) -> bool:
        return self._master_low or any(d.holding(self.now) for d in self.devices)

    def level(self) -> int:
        return int(not self._pulled() and self.now >= self._high_at - 1e-9)

    def step(self, master_low: bool) -> None:
        now = self.now
        if master_low and not self._master_low:
            high = now - self._high_at
            assert high >= 1, f"the bus must be high for 1 us between slots ({high:.1f} us)"
            assert now >= self._next_slot, f"slot starts {self._next_slot - now:.0f} us too early"
            self._fell = now
            for d in self.devices:
                d.on_fall(now)
        elif self._master_low and not master_low:
            low = now + self.rise_us - self._fell
            if low >= 480:
                assert low <= 960, f"reset pulse of {low:.0f} us is longer than 960"
                self.resets += 1
                self._next_slot = now + self.rise_us + 480
                for d in self.devices:
                    d.on_reset(now + self.rise_us)
            else:
                if 1 <= low <= 15:
                    written = 1
                elif 60 <= low <= 120:
                    written = 0
                else:
                    raise AssertionError(f"a slot low for {low:.0f} us is neither a 1 nor a 0")
                self._next_slot = self._fell + 60
                for d in self.devices:
                    d.on_slot(written)
        self._master_low = master_low
        pulled = self._pulled()  # for the coming tick
        if self._was_pulled and not pulled:
            self._high_at = now + self.rise_us
        self._was_pulled = pulled
        self._ticks += 1
        self.now = self._ticks * self.tick_us


def ps2_keyboard_replies(byte: int) -> list[int]:
    """What a keyboard sends back for a command byte."""
    if byte == 0xFF:  # reset: acknowledge, then the self-test passed
        return [0xFA, 0xAA]
    if byte == 0xEE:  # echo
        return [0xEE]
    return [0xFA]


class Ps2Device:
    """A PS/2 device (keyboard or mouse) on open-drain CLK and DATA lines with pull-ups.

    Each tick: read `lines()` (CLK and DATA as they are now), then `step()`
    with what the host pulls low for the coming tick. Times are in us; the
    device's clock has `half_us` low and high (30-50 in the standard).

    Sending (the bytes in `queue`): it waits for both lines to be high for
    50 us, then clocks out a frame, setting DATA in the middle of each high
    phase. If the host holds CLK low before the 11th clock it aborts, counts it
    in `aborts`, and sends the byte again later. Bytes it sent in full go to
    `sent`. `bad_parity` and `bad_stop` hold indices into `sent` order of bytes
    to send with a wrong parity or stop bit.

    Receiving: after the host has held CLK low for at least 100 us, pulled DATA
    low and released CLK, it clocks in 8 data bits, parity and stop, reading
    DATA in the middle of each high phase, then acknowledges by holding DATA
    low through an 11th clock (unless `ack` is False). It checks the parity and
    the stop bit, keeps the byte in `received` and queues `replies(byte)`.

    The host must not change DATA while the device holds CLK high in a frame,
    nor pull DATA low on its own.

    A released line takes `rise_us` to rise: a pull-up charging the cable. So
    the host reads a line as low for a while after letting go of it.
    """

    def __init__(self, tick_us: float, half_us: float = 40, send: bytes = b"", replies=ps2_keyboard_replies,
                 ack: bool = True, bad_parity=(), bad_stop=(), rise_us: float = 5):
        self.tick_us, self.half_us, self.rise_us = tick_us, half_us, rise_us
        self.queue = list(send)
        self.replies, self.ack = replies, ack
        self.bad_parity, self.bad_stop = set(bad_parity), set(bad_stop)
        self.sent: list[int] = []
        self.received: list[int] = []
        self.aborts = 0
        self.clk_low = self.data_low = False  # what the device itself pulls low
        self._host = (False, False)  # what the host pulls low: (CLK, DATA)
        self._host_clk_since = 0.0  # when the host last started pulling CLK low
        self.now, self._ticks = 0.0, 0  # now is ticks * tick_us, so that 0.2 us ticks do not drift
        self._pulled = (False, False)  # whether anyone pulls CLK, DATA low
        self._released = [-1e9, -1e9]  # when each line was last let go
        self._proc = self._main()

    def lines(self) -> tuple[int, int]:
        host_clk, host_data = self._host
        pulled = (host_clk or self.clk_low, host_data or self.data_low)
        return tuple(int(not low and self.now - self._released[i] >= self.rise_us - 1e-9) for i, low in enumerate(pulled))

    def _track(self) -> None:
        pulled = (self._host[0] or self.clk_low, self._host[1] or self.data_low)
        for i in (0, 1):
            if self._pulled[i] and not pulled[i]:
                self._released[i] = self.now
        self._pulled = pulled

    def step(self, host_clk_low: bool, host_data_low: bool) -> None:
        if host_clk_low and not self._host[0]:
            self._host_clk_since = self.now
        self._host = (host_clk_low, host_data_low)
        self._track()
        next(self._proc)
        self._track()
        self._ticks += 1
        self.now = self._ticks * self.tick_us

    def _wait(self, us: float, data_from_host: bool = False):
        """Let `us` pass. Unless the host may drive DATA now, it must leave it alone."""
        end = self.now + us
        while self.now < end - 1e-9:
            if not data_from_host:
                assert not self._host[1], "the host pulled DATA low outside a request to send"
            yield

    def _main(self):
        idle_since = self.now
        while True:
            clk, data = self.lines()
            if not clk:
                yield from self._inhibited()
                idle_since = self.now
            elif self.queue and self.now - idle_since >= 50:
                yield from self._transmit()
                idle_since = self.now
            else:
                assert not self._host[1], "the host pulled DATA low without holding CLK low first"
                yield

    def _inhibited(self):
        while not self.lines()[0]:
            yield
        if self._host[1]:  # DATA low as CLK is released: a request to send
            held = self.now - self._host_clk_since
            assert held >= 100, f"CLK held low for only {held:.0f} us before a request to send"
            yield from self._receive()

    def _transmit(self):
        byte = self.queue[0]
        index = len(self.sent)
        parity = 1 ^ (bin(byte).count("1") & 1)
        bits = [0] + [(byte >> i) & 1 for i in range(8)]
        bits += [parity ^ (index in self.bad_parity), 0 if index in self.bad_stop else 1]
        half = self.half_us
        for i, bit in enumerate(bits):
            self.data_low = not bit
            yield from self._wait(half / 2)
            if not self.lines()[0]:  # the host is holding the clock: give up for now
                self.data_low = False
                self.aborts += 1
                return
            self.clk_low = True
            yield from self._wait(half)
            self.clk_low = False
            yield from self._wait(self.rise_us + self.tick_us)
            if not self.lines()[0] and i < 10:  # still low: the host is holding it
                self.data_low = False
                self.aborts += 1
                return
            yield from self._wait(half / 2 - self.rise_us - self.tick_us)
        self.data_low = False
        self.queue.pop(0)
        self.sent.append(byte)

    def _receive(self):
        half = self.half_us
        yield from self._wait(half, data_from_host=True)
        bits = []
        for _ in range(10):  # 8 data bits, parity, stop
            self.clk_low = True
            yield from self._wait(half, data_from_host=True)  # the host sets DATA now
            self.clk_low = False
            yield from self._wait(self.rise_us, data_from_host=True)
            level = None
            end = self.now + half - self.rise_us
            while self.now < end - 1e-9:
                clk, data = self.lines()
                assert clk, "the host held CLK low while the device was clocking a byte in"
                assert level is None or data == level, "the host changed DATA while CLK was high"
                level = data
                yield
            bits.append(level)
        byte = sum(bit << i for i, bit in enumerate(bits[:8]))
        assert bits[8] == 1 ^ (bin(byte).count("1") & 1), f"wrong parity on {byte:#04x} from the host"
        assert bits[9] == 1, "no stop bit from the host"
        if self.ack:
            self.data_low = True
        self.clk_low = True
        yield from self._wait(half, data_from_host=True)
        self.clk_low = False
        yield from self._wait(half / 2, data_from_host=True)
        self.data_low = False
        self.received.append(byte)
        self.queue.extend(self.replies(byte))


class SwdTarget:
    """An ARM SWD debug port (ADIv5) with one MEM-AP in front of a word memory.

    Each tick: read `swdio()` (the line as it is now), then `step(swclk, host)`
    with SWCLK and what the host drives on SWDIO (None while released). The
    target reads SWDIO on the rising edge of SWCLK and changes it just after.

    It starts in JTAG mode. It switches to SWD on at least 50 ones, the
    sequence 0xE79E, then a line reset (at least 50 ones); the first request
    after a line reset must read DPIDR. A request with a bad start, stop, park
    or parity bit is a protocol error: the target stops answering until a line
    reset. AP reads are posted: an AP read returns the previous AP read's
    result, and RDBUFF the latest. DRW accesses go to `memory` at TAR, and TAR
    goes up by 4 if CSW asks for it. The first `waits` AP accesses are answered
    WAIT; an access to an AP other than 0 is answered FAULT; `bad_parity`
    corrupts the parity of the next read.

    The host must hold SWDIO steady on the tick of each rising edge, and never
    drive it while the target does.
    """

    IDR_VALUE = 0x2477_0011  # made up

    def __init__(self, dpidr: int = 0x1BA0_2477, waits: int = 0):
        self.dpidr = dpidr
        self.memory: dict[int, int] = {}
        self.waits = waits
        self.bad_parity = False
        self.mode = "jtag"
        self.transfers: list[tuple] = []  # ("DP" | "AP", "r" | "w", address, value, ack)
        self.ctrl_stat = self.select = 0
        self.csw, self.tar = 0, 0
        self.rdbuff = 0
        self._sclk = 1
        self._host_prev: int | None = None
        self._drive: int | None = None  # what the target drives on SWDIO
        self._ones = 0  # consecutive ones read
        self._select_bits: list[int] | None = None  # bits of the JTAG-to-SWD sequence so far
        self._request: list[int] | None = None
        self._script: list = []  # one action per rising edge to come
        self._locked = False
        self._first = True  # the next request is the first after a line reset

    def swdio(self) -> int:
        return 1 if self._drive is None else self._drive

    def step(self, swclk: int, host: int | None) -> None:
        if host is not None:
            assert self._drive is None, "the host drove SWDIO while the target was driving it"
        if swclk and not self._sclk:
            assert host == self._host_prev, "SWDIO changed on a rising edge of SWCLK"
            self._rise(self.swdio() if host is None else host)
        self._sclk, self._host_prev = swclk, host

    def _rise(self, bit: int) -> None:
        ones_before = self._ones
        self._ones = self._ones + 1 if bit else 0
        if self._script:
            action = self._script.pop(0)
            action(bit)
            return
        if self.mode == "jtag":  # waiting for 50 ones, then 0xE79E (which starts with a 0)
            if self._select_bits is None:
                if not bit and ones_before >= 50:
                    self._select_bits = [bit]
                return
            self._select_bits.append(bit)
            if len(self._select_bits) == 16:
                if sum(b << i for i, b in enumerate(self._select_bits)) == 0xE79E:
                    self.mode = "switching"  # a line reset finishes the switch
                self._select_bits = None
            return
        if self._ones >= 50:
            self.mode, self._locked, self._first, self._request = "swd", False, True, None
            return
        if self.mode != "swd" or self._locked:
            return
        if self._request is None:
            if bit:
                self._request = [1]
            return
        self._request.append(bit)
        if len(self._request) == 8:
            self._handle(self._request)
            self._request = None

    def _handle(self, req: list[int]) -> None:
        start, ap, read, a2, a3, par, stop, park = req
        if not (start == 1 and stop == 0 and park == 1 and par == (ap ^ read ^ a2 ^ a3)):
            self._locked = True
            return
        addr = (a2 << 2) | (a3 << 3)
        if self._first:
            assert (ap, read, addr) == (0, 1, 0), "the first transfer after a line reset must read DPIDR"
            self._first = False
        kind = "AP" if ap else "DP"
        ack = 0b001
        if ap and self.select >> 24:
            ack = 0b100
        elif ap and self.waits:
            self.waits -= 1
            ack = 0b010
        script = [self._out((ack >> i) & 1) for i in range(3)]
        turnaround = lambda bit: None  # noqa: E731  (the line floats high; it is not a start bit)
        if ack != 0b001:
            self.transfers.append((kind, "r" if read else "w", addr, None, ack))
            script += [self._out(None), turnaround]
        elif read:
            value = self._read(ap, addr)
            self.transfers.append((kind, "r", addr, value, ack))
            check = (bin(value).count("1") & 1) ^ self.bad_parity
            self.bad_parity = False
            script += [self._out((value >> i) & 1) for i in range(32)] + [self._out(check), self._out(None), turnaround]
        else:
            script += [self._out(None), turnaround]
            got: list[int] = []

            def take(bit: int) -> None:
                got.append(bit)
                if len(got) == 33:
                    value = sum(b << i for i, b in enumerate(got[:32]))
                    assert got[32] == bin(value).count("1") & 1, f"write of {value:#010x} has the wrong parity"
                    self.transfers.append((kind, "w", addr, value, ack))
                    self._write(ap, addr, value)

            script += [take] * 33
        self._script = script

    def _out(self, level: int | None):
        def action(bit: int) -> None:
            self._drive = level
        return action

    def _read(self, ap: bool, addr: int) -> int:
        if not ap:
            if addr == 0x0:
                return self.dpidr
            if addr == 0x4:
                power = self.ctrl_stat & 0x5000_0000
                return self.ctrl_stat | (power << 1)  # each power-up request is acknowledged at once
            if addr == 0xC:
                return self.rdbuff
            return 0
        previous = self.rdbuff
        self.rdbuff = self._ap_access(addr, None)
        return previous

    def _write(self, ap: bool, addr: int, value: int) -> None:
        if not ap:
            if addr == 0x4:
                self.ctrl_stat = value & 0x5000_0000
            elif addr == 0x8:
                self.select = value
            return
        self._ap_access(addr, value)

    def _ap_access(self, addr: int, value: int | None) -> int:
        reg = ((self.select >> 4) & 0xF) << 4 | addr
        if reg == 0x00:
            if value is not None:
                self.csw = value
            return self.csw
        if reg == 0x04:
            if value is not None:
                self.tar = value
            return self.tar
        if reg == 0x0C:
            address = self.tar
            if (self.csw >> 4) & 3 == 1:
                self.tar = (self.tar + 4) & 0xFFFF_FFFF
            if value is not None:
                self.memory[address] = value
                return value
            return self.memory.get(address, 0)
        if reg == 0xFC:
            return self.IDR_VALUE
        return 0


# --- low-speed USB ---------------------------------------------------------

USB_LS_BIT_NS = 1e9 / 1.5e6  # 666.7 ns
_J, _K, _SE0, _SE1 = "J", "K", "SE0", "SE1"
_USB_STATES = {(0, 1): _J, (1, 0): _K, (0, 0): _SE0, (1, 1): _SE1}
_USB_PIDS = {0x1: "OUT", 0x9: "IN", 0x5: "SOF", 0xD: "SETUP", 0x3: "DATA0", 0xB: "DATA1",
             0x2: "ACK", 0xA: "NAK", 0xE: "STALL"}
USB_DEVICE_DESCRIPTOR = bytes([18, 1, 0x10, 0x01, 0, 0, 0, 8, 0x34, 0x12, 0x78, 0x56, 0x00, 0x01, 1, 2, 0, 1])
USB_CONFIG_DESCRIPTOR = bytes([9, 2, 34, 0, 1, 1, 0, 0xA0, 50,
                               9, 4, 0, 0, 1, 3, 1, 1, 0,
                               9, 0x21, 0x11, 0x01, 0, 1, 0x22, 63, 0,
                               7, 5, 0x81, 3, 8, 0, 10])


def usb_crc5(bits: list[int]) -> list[int]:
    """CRC5 of token bits in the order they are sent; the five CRC bits in the order they are sent."""
    reg = 0b11111
    for bit in bits:
        feedback = (reg >> 4) ^ bit
        reg = (reg << 1) & 0b11111
        if feedback:
            reg ^= 0b00101  # x^5 + x^2 + 1
    reg ^= 0b11111
    return [(reg >> (4 - i)) & 1 for i in range(5)]


def usb_crc16(bits: list[int]) -> list[int]:
    """CRC16 of data bits in the order they are sent; the sixteen CRC bits in the order they are sent."""
    reg = 0xFFFF
    for bit in bits:
        feedback = (reg >> 15) ^ bit
        reg = (reg << 1) & 0xFFFF
        if feedback:
            reg ^= 0x8005  # x^16 + x^15 + x^2 + 1
    reg ^= 0xFFFF
    return [(reg >> (15 - i)) & 1 for i in range(16)]


def _lsb_bits(data: bytes) -> list[int]:
    return [(byte >> i) & 1 for byte in data for i in range(8)]


def _bits_to_bytes(bits: list[int]) -> bytes:
    return bytes(sum(bit << i for i, bit in enumerate(bits[n:n + 8])) for n in range(0, len(bits), 8))


class UsbDevice:
    """A low-speed USB device: control endpoint 0 and an interrupt IN endpoint 1.

    Each tick: read `lines()` (D+ and D- as they are now), then `step()` with
    what the host drives on each for the coming tick (None while it lets go).
    The device's 1.5k pull-up on D- and the host's pull-downs make an idle bus
    J: D- high, D+ low. Times are in ns; `bit_ns` is the nominal bit time.

    Receiving, the device times the host's transitions with its own clock: each
    interval between transitions must be within 0.0375 bit of a whole number of
    bits (the 25 ns the standard allows a host), each two intervals in a row
    within 0.021 bit (14 ns, its limit for paired transitions; one vendor
    datasheet gives 10), and the last, up to the EOP, within 0.15 bit. A
    transition counts from the moment the first line moves; an SE0 or SE1
    shorter than 0.3 bit is part of a transition, a longer SE0 is an EOP
    (or, longer than 2.5 us, a bus reset). It checks the SYNC, bit stuffing,
    the PID, the CRCs, that a packet ends on a byte boundary, the host's EOP
    (an SE0 of 1.8 to 2.3 bits), and the gaps the host leaves: at least 2 bits
    before any packet, at most 7.5 bits before the handshake for a data packet
    the device sent, at most 16 bits between a token and its data. It raises
    AssertionError when the host breaks a rule, and fails the test.

    Sending, it starts `response_bits` after the host's EOP, at `rate` times the
    nominal bit rate, and moves each transition by up to `jitter_ns` either way.
    The host must not drive while it does. After a data packet it waits 18 bits
    for an ACK; without one it sends the same data again on the next IN, and
    counts it in `missed_handshakes`.

    Endpoint 0 answers GET_DESCRIPTOR (device and configuration), SET_ADDRESS
    and SET_CONFIGURATION, NAKing the first `naks` INs of each data stage.
    Faults: the next `unstuffed` data packets go out without bit stuffing, and
    the next `bad_crc` with a wrong CRC. With `unplug`, the device is pulled
    out during the EOP of the next packet it sends: from then on it neither
    drives nor listens, and the host's pull-downs hold the bus in SE0.
    Endpoint 1 sends the reports queued in `reports`, and NAKs when there are
    none. `log` lists every packet on the bus.
    """

    def __init__(self, tick_ns: float, bit_ns: float = USB_LS_BIT_NS, rate: float = 1.0, jitter_ns: float = 0.0,
                 response_bits: float = 4.0, naks: int = 0, reports=(), seed: int = 0,
                 unstuffed: int = 0, bad_crc: int = 0, unplug: bool = False):
        self.tick_ns, self.bit_ns = tick_ns, bit_ns
        self.rate, self.jitter_ns, self.response_bits = rate, jitter_ns, response_bits
        self.naks = naks
        self.unstuffed, self.bad_crc = unstuffed, bad_crc
        self.unplug = unplug
        self.unplugged_at = None  # ns
        self.reports = list(reports)
        self.descriptors = {1: USB_DEVICE_DESCRIPTOR, 2: USB_CONFIG_DESCRIPTOR}
        self.address = 0
        self.configuration = 0
        self.resets = 0
        self.missed_handshakes = 0
        self.log: list[str] = []
        self.handshake_gaps: list[float] = []  # bits from the device's EOP to the host's handshake
        self.packet_gaps: list[float] = []  # bits between the host's packets
        self.now, self._ticks = 0.0, 0
        self._rng = __import__("random").Random(seed)
        self._host = (None, None)
        self._state = _J  # the bus state, as the device's receiver has settled on it
        self._moved_at = None  # when the bus first left that state
        self._edges: list[float] = []  # transitions of the host's packet being received
        self._se0_at = None
        self._last_eop = -1e18  # end of the last EOP on the bus (SE0 to J)
        self._last_sender = None  # "host" or "device"
        self._last_host_pid = None
        self._expect = None  # (what, deadline) the device waits for from the host
        self._token = None  # (pid, addr, endp) of the token being served
        self._tx: list[tuple[float, tuple | None]] = []  # the device's drive schedule
        self._drive = None  # what the device drives now: (D+, D-) or None
        self._after_tx = None  # what to wait for once the device has sent its packet
        self._ctl = None  # the control transfer under way
        self._stage_naks = 0
        self._toggle1 = 0x3  # DATA0, for endpoint 1

    # --- the bus ---------------------------------------------------------

    def _bits(self, t: float) -> float:
        return t / self.bit_ns

    def _device_drive(self) -> tuple | None:
        while self._tx and self._tx[0][0] <= self.now + 1e-6:
            self._drive = self._tx.pop(0)[1]
            if self._drive is None and self._after_tx:
                what, eop_end = self._after_tx
                self._last_eop, self._last_sender = eop_end, "device"
                self._expect = (what, eop_end + 18 * self.bit_ns) if what else None
                self._after_tx = None
        return self._drive

    def _gone(self) -> bool:
        return self.unplugged_at is not None and self.now >= self.unplugged_at - 1e-6

    def _levels(self, host) -> tuple[int, int]:
        dev = self._device_drive()
        idle = (0, 0) if self._gone() else (0, 1)  # the pull-downs alone, or the device's pull-up on D-
        dp = host[0] if host[0] is not None else (dev[0] if dev else idle[0])
        dm = host[1] if host[1] is not None else (dev[1] if dev else idle[1])
        return dp, dm

    def lines(self) -> tuple[int, int]:
        return self._levels(self._host)

    def step(self, dp: int | None, dm: int | None) -> None:
        self._host = (dp, dm)
        if self._device_drive() is not None:
            assert dp is None and dm is None, f"{self.now:.0f} ns: the host drives the bus while the device is sending"
        elif not self._tx and not self._gone():  # (while an answer waits to start, the host must stay quiet too)
            self._receive(*self._levels(self._host))
        self._ticks += 1
        self.now = self._ticks * self.tick_ns
        if self._expect and self.now > self._expect[1] and not self._edges:
            if self._expect[0] == "handshake":
                self.missed_handshakes += 1
                self.log.append("no handshake")
            self._expect = None

    # --- receiving -------------------------------------------------------

    def _receive(self, dp: int, dm: int) -> None:
        raw = _USB_STATES[(dp, dm)]
        if raw == self._state:
            self._moved_at = None
            return
        if self._moved_at is None:
            self._moved_at = self.now
        if raw in (_J, _K):
            if self._state == _SE0:
                self._end_of_se0(self._moved_at)
            elif raw != self._state:
                if not self._edges:
                    assert raw == _K, f"{self.now:.0f} ns: a packet must start with K"
                self._edges.append(self._moved_at)
            self._state, self._moved_at = raw, None
        elif raw == _SE0 and self.now - self._moved_at >= 0.3 * self.bit_ns:
            self._se0_at, self._state, self._moved_at = self._moved_at, _SE0, None
        elif raw == _SE1:
            assert self.now - self._moved_at < 0.3 * self.bit_ns, f"{self.now:.0f} ns: SE1 on the bus"

    def _end_of_se0(self, end: float) -> None:
        width = end - self._se0_at
        if not self._edges:  # an SE0 on its own: a keep-alive or a bus reset
            if self._bits(width) > 3.75:  # 2.5 us
                self.resets += 1
                self.address, self.configuration, self._ctl, self._expect = 0, 0, None, None
                self.log.append("reset")
            else:
                assert 1.8 <= self._bits(width) <= 2.3, f"{self.now:.0f} ns: a keep-alive SE0 of {self._bits(width):.2f} bits"
                self.log.append("keep-alive")
            self._last_eop, self._last_sender = end, "host"
            return
        assert 1.8 <= self._bits(width) <= 2.3, f"{self.now:.0f} ns: an EOP SE0 of {self._bits(width):.2f} bits"
        data = self._decode(self._edges, self._se0_at)
        start, self._edges = self._edges[0], []
        gap = self._bits(start - self._last_eop)
        previous, self._last_eop, self._last_sender = self._last_sender, end, "host"
        self._host_packet(data, gap, previous)

    def _decode(self, edges: list[float], eop: float) -> bytes:
        bits = []
        times = edges + [eop]
        for a, b in zip(times, times[1:]):
            n = round(self._bits(b - a))
            limit = 0.15 if b == eop else 0.0375
            assert n >= 1 and abs(self._bits(b - a) - n) <= limit, \
                f"{a:.0f} ns: {self._bits(b - a):.3f} bits between transitions"
            bits += [0] + [1] * (n - 1)
        for a, c in zip(edges, edges[2:]):  # paired transitions
            n = round(self._bits(c - a))
            assert abs(self._bits(c - a) - n) <= 0.021, f"{a:.0f} ns: {self._bits(c - a):.3f} bits over two transitions"
        unstuffed, ones, i = [], 0, 0
        while i < len(bits):
            unstuffed.append(bits[i])
            ones = ones + 1 if bits[i] else 0
            if ones == 6:
                i += 1
                assert i < len(bits) and bits[i] == 0, f"{edges[0]:.0f} ns: no stuffed 0 after six 1s"
                ones = 0
            i += 1
        assert unstuffed[:8] == [0] * 7 + [1], f"{edges[0]:.0f} ns: bad SYNC {unstuffed[:8]}"
        body = unstuffed[8:]
        assert body and len(body) % 8 == 0, f"{edges[0]:.0f} ns: a packet of {len(body)} bits"
        return _bits_to_bytes(body)

    def _host_packet(self, data: bytes, gap: float, previous: str | None) -> None:
        pid = data[0] & 0xF
        assert data[0] >> 4 == (~pid & 0xF), f"{self.now:.0f} ns: bad PID {data[0]:#04x}"
        name = _USB_PIDS[pid]
        self.log.append(name if len(data) == 1 else f"{name} {data[1:].hex()}")
        assert gap >= 2, f"{self.now:.0f} ns: the host left {gap:.2f} bits before its {name}"
        expect = self._expect
        self._expect = None
        if expect and expect[0] == "handshake" and name != "ACK":
            self.missed_handshakes += 1
            self.log.append("no handshake")
        if previous == "host":
            self.packet_gaps.append(gap)
        if expect and expect[0] == "data":
            assert gap <= 16, f"{self.now:.0f} ns: the host left {gap:.2f} bits between a token and its data"
        if name in ("SETUP", "OUT", "IN", "SOF"):
            assert len(data) == 3, f"a token of {len(data)} bytes"
            bits = _lsb_bits(data[1:])
            assert usb_crc5(bits[:11]) == bits[11:], f"{self.now:.0f} ns: bad CRC5 on {name}"
            addr, endp = data[1] & 0x7F, (data[1] >> 7) | ((data[2] & 0x7) << 1)
            if addr != self.address or name == "SOF":
                return
            self._token = (name, endp)
            if name == "IN":
                self._answer_in(endp)
            else:
                self._expect = ("data", self._last_eop + 16 * self.bit_ns)
        elif name in ("DATA0", "DATA1"):
            bits = _lsb_bits(data[1:])
            assert len(data) >= 3 and usb_crc16(bits[:-16]) == bits[-16:], f"{self.now:.0f} ns: bad CRC16"
            if expect and expect[0] == "data":
                self._data(name, data[1:-2])
        elif name == "ACK":
            if expect and expect[0] == "handshake":
                assert 2 <= gap <= 7.5, f"{self.now:.0f} ns: the host's ACK came {gap:.2f} bits after the data"
                self.handshake_gaps.append(gap)
                self._delivered()

    # --- endpoints -------------------------------------------------------

    def _data(self, pid: str, payload: bytes) -> None:
        kind, endp = self._token
        if endp != 0:
            return self._send("STALL")
        if kind == "SETUP":
            assert pid == "DATA0" and len(payload) == 8, f"SETUP data {pid} {payload.hex()}"
            self._setup(payload)
            return self._send("ACK")
        if self._ctl and self._ctl["stage"] == "status out" and pid == "DATA1" and not payload:
            self.log.append(f"control done: {self._ctl['request']}")
            self._ctl = None
            return self._send("ACK")
        self._send("STALL")

    def _setup(self, req: bytes) -> None:
        kind, request = req[0], req[1]
        value, length = int.from_bytes(req[2:4], "little"), int.from_bytes(req[6:8], "little")
        self._stage_naks = self.naks
        if (kind, request) == (0x80, 6) and (value >> 8) in self.descriptors:
            data = self.descriptors[value >> 8][:length]
            self._ctl = {"stage": "in", "data": data, "sent": 0, "toggle": "DATA1", "request": "GET_DESCRIPTOR"}
        elif (kind, request) == (0x00, 5):
            self._ctl = {"stage": "status in", "action": ("address", value & 0x7F), "request": "SET_ADDRESS"}
        elif (kind, request) == (0x00, 9):
            self._ctl = {"stage": "status in", "action": ("configuration", value & 0xFF), "request": "SET_CONFIGURATION"}
        else:
            self._ctl = {"stage": "stall", "request": req.hex()}

    def _answer_in(self, endp: int) -> None:
        if endp == 1:
            if not self.reports:
                return self._send("NAK")
            return self._send(_USB_PIDS[self._toggle1], self.reports[0])
        ctl = self._ctl
        if not ctl or ctl["stage"] in ("stall", "status out"):
            return self._send("STALL")
        if self._stage_naks:
            self._stage_naks -= 1
            return self._send("NAK")
        if ctl["stage"] == "status in":
            return self._send("DATA1", b"")
        chunk = ctl["data"][ctl["sent"]:ctl["sent"] + 8]
        self._send(ctl["toggle"], chunk)

    def _delivered(self) -> None:
        kind, endp = self._token
        if endp == 1:
            self.reports.pop(0)
            self._toggle1 ^= 0x3 ^ 0xB
            return
        ctl = self._ctl
        if ctl["stage"] == "status in":
            what, value = ctl["action"]
            setattr(self, what, value)
            self.log.append(f"control done: {ctl['request']}")
            self._ctl = None
            return
        chunk = ctl["data"][ctl["sent"]:ctl["sent"] + 8]
        ctl["sent"] += len(chunk)
        ctl["toggle"] = "DATA0" if ctl["toggle"] == "DATA1" else "DATA1"
        if len(chunk) < 8 or ctl["sent"] >= len(ctl["data"]):
            ctl["stage"] = "status out"

    # --- sending ---------------------------------------------------------

    def _send(self, name: str, payload: bytes | None = None) -> None:
        pid = {v: k for k, v in _USB_PIDS.items()}[name]
        body = [pid | ((~pid & 0xF) << 4)]
        bits = _lsb_bits(bytes(body))
        stuff = True
        if payload is not None:
            data_bits = _lsb_bits(payload)
            crc = usb_crc16(data_bits)
            if self.bad_crc:
                self.bad_crc -= 1
                crc[0] ^= 1
            bits += data_bits + crc
            if self.unstuffed:
                self.unstuffed -= 1
                stuff = False
        self.log.append(f"device {name}" + (f" {payload.hex()}" if payload else ""))
        stuffed, ones = [], 0
        for bit in [0] * 7 + [1] + bits:
            stuffed.append(bit)
            ones = ones + 1 if bit else 0
            if ones == 6 and stuff:
                stuffed.append(0)
                ones = 0
        bit_ns = self.bit_ns / self.rate
        start = self._last_eop + self.response_bits * self.bit_ns
        level, schedule = (0, 1), []
        for n, bit in enumerate(stuffed):
            if bit == 0:
                level = (level[1], level[0])
                jitter = self._rng.uniform(-self.jitter_ns, self.jitter_ns)
                schedule.append((start + n * bit_ns + jitter, level))
        end = start + len(stuffed) * bit_ns
        if self.unplug:  # half way through the EOP
            self.unplug, self.unplugged_at = False, end + bit_ns
            self._tx = schedule + [(end, (0, 0)), (end + bit_ns, None)]
            self._after_tx = None
            self.log.append("unplugged")
            self._state = _J
            return
        schedule += [(end, (0, 0)), (end + 2 * bit_ns, (0, 1)), (end + 3 * bit_ns, None)]
        self._tx = schedule
        self._after_tx = ("handshake" if payload is not None else None, end + 2 * bit_ns)
        self._state = _J


class LowSpeedHost:
    """The host's end of a low-speed USB link, for testing a device: it drives
    the transactions and checks what the device sends against the standard.

    Each tick: `drive()` is what the host drives for the tick, (D+, D-) or None
    while it lets go; then `step(dp, dm)` with the bus as it then is. With
    nothing driving, the device's 1.5k pull-up on D- makes the bus J. Times are
    in ns. `start(gen)` runs one of the transfer generators below (bus_reset,
    control_in, control_out, interrupt_in, ...); `done` and `result` say when
    it has finished and what it returned.

    Sending, the host runs at `rate` times 1.5 Mbit/s and moves each transition
    by up to `jitter_ns`; it leaves `gap_bits` between its own packets (2 at
    least), and `ack_bits` before its ACK of a data packet (at most 7.5).

    Receiving, it decodes the device's packet from the times of its
    transitions, the device's clock may be 1.5% off, and checks: the response
    starts 2 to 6.5 bit times after the host's EOP (the device's turnaround);
    the SYNC, bit stuffing, the PID, the CRC16 of data, a whole number of bytes;
    the EOP's SE0 lasts 1.25 to 1.5 us (1.875 to 2.25 bit times); transitions are within `jitter_limit_ns`
    of where the device's own bit clock puts them (the largest error is kept
    in `worst_jitter_ns`). No reply within 16 bit times is a timeout.
    Breaking a rule raises AssertionError and fails the test.

    Faults for the next packets the host sends: `bad_crc16` data packets with a
    wrong CRC, `bad_crc5` tokens with a wrong CRC5, `unstuffed` packets sent
    without bit stuffing; and `skip_acks` data packets from the device left
    without an ACK, as if they had arrived damaged (the transaction is retried).
    """

    def __init__(self, tick_ns: float, bit_ns: float = USB_LS_BIT_NS, rate: float = 1.0, jitter_ns: float = 0.0,
                 seed: int = 0, gap_bits: float = 3.0, ack_bits: float = 3.0, jitter_limit_ns: float = 95.0,
                 retries: int = 3, nak_limit: int = 200):
        self.tick_ns, self.bit_ns = tick_ns, bit_ns
        self.rate, self.jitter_ns = rate, jitter_ns
        self.gap_bits, self.ack_bits = gap_bits, ack_bits
        self.jitter_limit_ns = jitter_limit_ns
        self.retries, self.nak_limit = retries, nak_limit
        self.bad_crc16 = self.bad_crc5 = self.skip_acks = self.unstuffed = 0
        self._rng = __import__("random").Random(seed)
        self.now = 0.0
        self._ticks = 0
        self._drive = None
        self._bus = (0, 1)
        self._task = None
        self.result = None
        self.log: list[str] = []
        self.response_gaps: list[float] = []  # bits from the host's EOP to the device's packet
        self.worst_jitter_ns = 0.0
        self.timeouts = 0
        self._eop_end = -1e18  # the end of the last EOP on the bus (SE0 to J)

    # --- ticking -----------------------------------------------------------

    def drive(self):
        return self._drive

    def step(self, dp: int, dm: int) -> None:
        self._bus = (dp, dm)
        if self._task is not None:
            try:
                next(self._task)
            except StopIteration as stop:
                self.result, self._task = stop.value, None
        self._ticks += 1
        self.now = self._ticks * self.tick_ns

    def start(self, gen) -> None:
        assert self._task is None, "a transfer is already running"
        self.result, self._task = None, gen

    @property
    def done(self) -> bool:
        return self._task is None

    # --- the wire ------------------------------------------------------------

    def _wait(self, ns: float):
        end = self.now + ns
        while self.now < end - 1e-6:
            yield

    def _send(self, data: bytes, gap_bits: float | None = None):
        """SYNC, the bytes (LSB first, stuffed, NRZI), EOP; starting `gap_bits` after the last EOP."""
        gap = self.gap_bits if gap_bits is None else gap_bits
        start = max(self.now, self._eop_end + gap * self.bit_ns)
        yield from self._wait(start - self.now)
        assert self._bus == (0, 1), f"{self.now:.0f} ns: the bus is {self._bus} when the host wants to send"
        stuff = not self.unstuffed
        self.unstuffed = max(0, self.unstuffed - 1)
        bits, ones = [], 0
        for bit in [0] * 7 + [1] + _lsb_bits(data):
            bits.append(bit)
            ones = ones + 1 if bit else 0
            if ones == 6 and stuff:
                bits.append(0)
                ones = 0
        bit_ns = self.bit_ns / self.rate
        t0 = self.now + self.tick_ns
        level, schedule = (0, 1), [(t0 - self.tick_ns, (0, 1))]
        for n, bit in enumerate(bits):
            if bit == 0:
                level = (level[1], level[0])
                schedule.append((t0 + n * bit_ns + self._rng.uniform(-self.jitter_ns, self.jitter_ns), level))
        end = t0 + len(bits) * bit_ns
        schedule += [(end, (0, 0)), (end + 2 * bit_ns, (0, 1)), (end + 3 * bit_ns, None)]
        while schedule:
            while schedule and schedule[0][0] <= self.now + 1e-6:
                self._drive = schedule.pop(0)[1]
            yield
        self._eop_end = end + 2 * bit_ns
        pid = data[0] & 0xF
        self.log.append(f"host {_USB_PIDS.get(pid, hex(data[0]))}" + (f" {data[1:].hex()}" if len(data) > 1 else ""))

    def _receive(self):
        """The device's packet: (PID name, payload or None), or None if nothing came in 16 bit times."""
        deadline = self._eop_end + 16 * self.bit_ns
        start = None  # when the first line moved
        while _USB_STATES[self._bus] != _K:
            if _USB_STATES[self._bus] == _J:
                start = None
                if self.now > deadline:
                    self.timeouts += 1
                    self.log.append("timeout")
                    return None
            else:
                if start is None:
                    start = self.now - self.tick_ns  # it moved during the last tick
                assert self.now - start < 0.3 * self.bit_ns, \
                    f"{self.now:.0f} ns: {_USB_STATES[self._bus]} while waiting for a reply"
            yield
        if start is None:
            start = self.now - self.tick_ns
        gap = (start - self._eop_end) / self.bit_ns
        assert 2.0 <= gap <= 6.5, f"{self.now:.0f} ns: the device answered {gap:.2f} bit times after the EOP"
        self.response_gaps.append(gap)
        edges, state, moved, se0 = [start], _K, None, None
        while True:
            yield
            raw = _USB_STATES[self._bus]
            if raw == state:
                moved = None
                continue
            if moved is None:
                moved = self.now - self.tick_ns
            if raw in (_J, _K) and state in (_J, _K):
                edges.append(moved)
                state, moved = raw, None
            elif raw == _SE0 and self.now - moved >= 0.3 * self.bit_ns:
                se0, state, moved = moved, _SE0, None
            elif raw == _SE1:
                assert self.now - moved < 0.3 * self.bit_ns, f"{self.now:.0f} ns: SE1 from the device"
            elif state == _SE0 and raw == _J:
                break
            elif state == _SE0:
                raise AssertionError(f"{self.now:.0f} ns: the device's EOP ended in K")
        end = moved
        width = (end - se0) / self.bit_ns
        assert 1.875 <= width <= 2.25, f"{self.now:.0f} ns: the device's EOP SE0 lasted {width:.2f} bit times"
        self._eop_end = end
        data = self._decode(edges, se0)
        pid = data[0] & 0xF
        assert data[0] >> 4 == (~pid & 0xF) and pid in _USB_PIDS, f"bad PID {data[0]:#04x} from the device"
        name = _USB_PIDS[pid]
        if name in ("ACK", "NAK", "STALL"):
            assert len(data) == 1, f"a {name} with {len(data) - 1} more bytes"
            self.log.append(f"device {name}")
            return name, None
        assert name in ("DATA0", "DATA1"), f"the device sent {name}"
        bits = _lsb_bits(data[1:])
        assert len(data) >= 3 and usb_crc16(bits[:-16]) == bits[-16:], f"bad CRC16 from the device: {data.hex()}"
        self.log.append(f"device {name}" + (f" {data[1:-2].hex()}" if len(data) > 3 else ""))
        return name, data[1:-2]

    def _decode(self, edges: list[float], eop: float) -> bytes:
        # The device's bit time, from the SYNC's first seven transitions, six bits apart.
        assert len(edges) >= 7, f"{edges[0]:.0f} ns: a packet too short for a SYNC"
        bit = (edges[6] - edges[0]) / 6
        assert abs(bit / self.bit_ns - 1) <= 0.015 + 0.03, f"the device's bit time is {bit:.1f} ns"
        bits = []
        times = edges + [eop]
        for a, b in zip(times, times[1:]):
            n = round((b - a) / bit)
            assert n >= 1, f"{a:.0f} ns: transitions {b - a:.0f} ns apart"
            if b != eop:
                error = abs(b - a - n * bit)
                self.worst_jitter_ns = max(self.worst_jitter_ns, error)
                assert error <= self.jitter_limit_ns, f"{a:.0f} ns: a transition {error:.0f} ns out"
            bits += [0] + [1] * (n - 1)
        unstuffed, ones, i = [], 0, 0
        while i < len(bits):
            unstuffed.append(bits[i])
            ones = ones + 1 if bits[i] else 0
            if ones == 6:
                i += 1
                assert i < len(bits) and bits[i] == 0, f"{edges[0]:.0f} ns: no stuffed 0 after six 1s from the device"
                ones = 0
            i += 1
        assert unstuffed[:8] == [0] * 7 + [1], f"{edges[0]:.0f} ns: bad SYNC {unstuffed[:8]}"
        body = unstuffed[8:]
        assert body and len(body) % 8 == 0, f"{edges[0]:.0f} ns: a packet of {len(body)} bits from the device"
        return _bits_to_bytes(body)

    # --- packets -----------------------------------------------------------

    def _token(self, pid: str, addr: int, endp: int) -> bytes:
        code = {v: k for k, v in _USB_PIDS.items()}[pid]
        bits = [(addr >> i) & 1 for i in range(7)] + [(endp >> i) & 1 for i in range(4)]
        crc = usb_crc5(bits)
        if self.bad_crc5:
            self.bad_crc5 -= 1
            crc[0] ^= 1
        return bytes([code | ((~code & 0xF) << 4)]) + _bits_to_bytes(bits + crc)

    def _data(self, pid: str, payload: bytes) -> bytes:
        code = {v: k for k, v in _USB_PIDS.items()}[pid]
        crc = usb_crc16(_lsb_bits(payload))
        if self.bad_crc16:
            self.bad_crc16 -= 1
            crc[0] ^= 1
        return bytes([code | ((~code & 0xF) << 4)]) + payload + _bits_to_bytes(crc)

    def _ack(self):
        yield from self._send(bytes([0xD2]), gap_bits=self.ack_bits)

    # --- transactions --------------------------------------------------------

    def bus_reset(self, us: float = 10.0, idle_bits: float = 20):
        """SE0 for `us` (the standard has 10 ms, and a device must take 2.5 us as a reset), then idle."""
        yield from self._wait(max(self.tick_ns, self._eop_end + self.gap_bits * self.bit_ns - self.now))
        self._drive = (0, 0)
        yield from self._wait(us * 1000)
        self._drive = (0, 1)
        yield from self._wait(self.bit_ns)
        self._drive = None
        self._eop_end = self.now
        self.log.append("reset")
        yield from self._wait(idle_bits * self.bit_ns)

    def idle(self, bits: float):
        """Nothing on the bus for a while: after SET_ADDRESS, a device has 2 ms before it must answer."""
        yield from self._wait(bits * self.bit_ns)

    def keep_alive(self):
        """An EOP on its own, as a hub sends a low-speed port every frame."""
        yield from self._wait(max(self.tick_ns, self._eop_end + self.gap_bits * self.bit_ns - self.now))
        bit_ns = self.bit_ns / self.rate
        self._drive = (0, 0)
        yield from self._wait(2 * bit_ns)
        self._drive = (0, 1)
        yield from self._wait(bit_ns)
        self._drive = None
        self._eop_end = self.now - bit_ns
        self.log.append("keep-alive")

    def setup(self, addr: int, request: bytes):
        """The SETUP stage: True once ACKed. A device must not NAK a SETUP."""
        for _ in range(self.retries):
            yield from self._send(self._token("SETUP", addr, 0))
            yield from self._send(self._data("DATA0", request))
            reply = yield from self._receive()
            if reply is not None:
                assert reply[0] == "ACK", f"the device answered a SETUP with {reply[0]}"
                return True
        return False

    def transfer_in(self, addr: int, endp: int):
        """One IN transaction: ("DATA0"/"DATA1", payload), "NAK", "STALL", None for no reply,
        or "lost" for data the host left without an ACK."""
        yield from self._send(self._token("IN", addr, endp))
        reply = yield from self._receive()
        if reply is None:
            return None
        if reply[0] in ("NAK", "STALL"):
            return reply[0]
        assert reply[0] in ("DATA0", "DATA1"), f"the device answered an IN with {reply[0]}"
        if self.skip_acks:
            self.skip_acks -= 1
            self.log.append("host leaves it")
            return "lost"
        yield from self._ack()
        return reply

    def transfer_out(self, addr: int, endp: int, pid: str, payload: bytes):
        """One OUT transaction: the handshake's name, or None."""
        yield from self._send(self._token("OUT", addr, endp))
        yield from self._send(self._data(pid, payload))
        reply = yield from self._receive()
        return None if reply is None else reply[0]

    def _in_until_data(self, addr: int, endp: int):
        errors = naks = 0
        while True:
            reply = yield from self.transfer_in(addr, endp)
            if reply == "NAK":
                naks += 1
                assert naks <= self.nak_limit, f"device {addr} endpoint {endp} NAKed {naks} times"
                yield from self._wait(4 * self.bit_ns)
                continue
            if reply is None or reply == "lost":
                errors += 1
                assert errors < self.retries, f"device {addr} endpoint {endp}: no reply {errors} times"
                continue
            return reply

    def control_in(self, addr: int, request: bytes):
        """A control read: the data, or "STALL"."""
        assert (yield from self.setup(addr, request)), f"device {addr}: no ACK to a SETUP"
        length = int.from_bytes(request[6:8], "little")
        data, toggle = b"", "DATA1"
        while len(data) < length:
            reply = yield from self._in_until_data(addr, 0)
            if reply == "STALL":
                return "STALL"
            pid, payload = reply
            if pid != toggle:
                continue  # our ACK was lost and this is the last packet again
            data += payload
            toggle = "DATA0" if toggle == "DATA1" else "DATA1"
            if len(payload) < 8:
                break
        for _ in range(self.retries):
            if (yield from self.transfer_out(addr, 0, "DATA1", b"")) == "ACK":
                return data
        raise AssertionError(f"device {addr}: no ACK to the status stage")

    def control_out(self, addr: int, request: bytes):
        """A control write with no data: "ACK" once the status stage is done, or "STALL"."""
        assert (yield from self.setup(addr, request)), f"device {addr}: no ACK to a SETUP"
        while True:
            reply = yield from self._in_until_data(addr, 0)
            if reply == "STALL":
                return "STALL"
            if reply == ("DATA1", b""):
                return "ACK"
            raise AssertionError(f"device {addr}: status stage answered with {reply}")

    def get_descriptor(self, addr: int, kind: int, length: int, index: int = 0, request_type: int = 0x80):
        return (yield from self.control_in(addr, bytes([request_type, 6, index, kind, 0, 0]) + length.to_bytes(2, "little")))

    def set_address(self, addr: int, new: int):
        return (yield from self.control_out(addr, bytes([0, 5, new, 0, 0, 0, 0, 0])))

    def set_configuration(self, addr: int, config: int):
        return (yield from self.control_out(addr, bytes([0, 9, config, 0, 0, 0, 0, 0])))

    def interrupt_in(self, addr: int, endp: int):
        """One poll: (PID name, report), or "NAK"."""
        reply = yield from self.transfer_in(addr, endp)
        assert reply is not None, f"device {addr} endpoint {endp}: no reply to an IN"
        return reply

    def run(self, *gens):
        """Several transfers one after another; their results."""
        results = []
        for gen in gens:
            results.append((yield from gen))
        return results


# --- CAN -----------------------------------------------------------------------


def can_crc15(bits: list[int]) -> int:
    """The CAN CRC, as ISO 11898-1 describes the shift register: MSB first, from 0."""
    reg = [0] * 15
    for bit in bits:
        feedback = bit ^ reg[14]
        reg = [0] + reg[:14]
        if feedback:
            for tap in (14, 10, 8, 7, 4, 3, 0):  # x^15 + x^14 + x^10 + x^8 + x^7 + x^4 + x^3 + 1
                reg[tap] ^= 1
    return sum(b << i for i, b in enumerate(reg))


def can_bits(frame, srr: int = 1) -> list[int]:
    """A frame (pemu.can.Frame) from its SOF to the end of its CRC, before stuffing. An
    extended frame's SRR bit is sent recessive; receivers must take it either way."""

    def field(value: int, width: int) -> list[int]:
        return [int(c) for c in format(value, f"0{width}b")]

    if frame.extended:
        head = [0] + field(frame.id >> 18, 11) + [srr, 1] + field(frame.id & 0x3FFFF, 18) + [int(frame.remote), 0, 0]
    else:
        head = [0] + field(frame.id, 11) + [int(frame.remote), 0, 0]
    bits = head + field(frame.code, 4) + [b for byte in frame.data for b in field(byte, 8)]
    return bits + field(can_crc15(bits), 15)


class CanNode:
    """A classical CAN node (ISO 11898-1), bit by bit: an independent controller on the bus.

    Step it once per tick: drive() is what it puts on the bus for the tick (0
    dominant, 1 recessive), and step(bus) gives it the bus level during the tick.

    Its bit time is bit_ns / rate on its own clock. It samples at
    `sample_point` of the bit, hard-synchronises on the falling edge of a SOF,
    and resynchronises on every other recessive-to-dominant edge by at most
    `sjw` of a bit, as the standard says; it moves each edge it sends by up to
    `jitter_ns`. It waits for 11 recessive bits before it joins the bus.

    It sends the frames in `queue` when the bus is idle, arbitrates, and sends
    a frame again after losing arbitration or an error. It acknowledges every
    frame it receives with a good CRC (unless `ack` is off), checks bit
    stuffing, the CRC and the fixed-form bits, and signals any error with an
    active error flag. `received`, `sent` and `errors` record what happened;
    `bad_crc` sends the next n frames with a wrong CRC, and `srr` is the SRR bit
    it sends in extended frames.
    """

    def __init__(self, tick_ns: float, bit_ns: float = 1000.0, rate: float = 1.0, sample_point: float = 0.75,
                 sjw: float = 0.25, jitter_ns: float = 0.0, seed: int = 0, ack: bool = True, name: str = "node"):
        self.tick_ns, self.name, self.ack = tick_ns, name, ack
        self.bit = bit_ns / rate
        self.sample, self.sjw = sample_point * self.bit, sjw * self.bit
        self.jitter_ns = jitter_ns
        self._rng = __import__("random").Random(seed)
        self.queue: list = []
        self.received: list = []
        self.sent: list = []
        self.errors: list[str] = []
        self.lost = 0  # arbitration lost
        self.bad_crc = 0
        self.srr = 1
        self.now = 0.0
        self._bus = 1  # the bus on the last tick
        self._drive, self._change = 1, None  # what it drives, and (time, level) of a change on the way
        self._start, self._sampled = 0.0, False  # this bit's start, and whether it has been sampled
        self._state, self._count = "integrate", 0
        self._tx = None  # (frame, stuffed bits) while it transmits
        self._bits: list[int] = []

    def drive(self) -> int:
        return self._drive

    def step(self, bus: int) -> None:
        if self._change and self._change[0] <= self.now:
            self._drive, self._change = self._change[1], None
        if self._bus and not bus:
            self._falling_edge()
        self._bus = bus
        if not self._sampled and self.now >= self._start + self.sample:
            self._sampled = True
            self._receive(bus)
        if self.now >= self._start + self.bit:
            self._start += self.bit
            self._sampled = False
            self._new_bit()
        self.now += self.tick_ns

    # --- timing ------------------------------------------------------------

    def _falling_edge(self) -> None:
        if self._state in ("idle", "integrate") or (self._state == "intermission" and self._count == 2):
            self._start, self._sampled = self.now, False  # hard synchronisation: a SOF
            if self._state == "intermission":
                self._state = "idle"
            self._new_bit()
        elif self._drive and not (self._change and self._change[1] == 0):  # not its own dominant edge
            phase = self.now - self._start
            if phase < self.sample:  # late: the bit started later than it thought
                self._start += min(phase, self.sjw)
            else:  # early: the next bit starts sooner
                self._start -= min(self._start + self.bit - self.now, self.sjw)

    def _set_drive(self, level: int) -> None:
        if level != (self._change[1] if self._change else self._drive):
            self._change = (self._start + self._rng.uniform(0, self.jitter_ns), level)

    def _new_bit(self) -> None:
        if self._state == "idle" and self.queue:
            frame = self.queue[0]
            bits = can_bits(frame, self.srr)
            if self.bad_crc:
                self.bad_crc -= 1
                bits[-1] ^= 1
            self._tx = (frame, _can_stuff(bits))
            self._begin_frame()
        if self._state in ("frame", "crc stuff") and self._tx:
            self._set_drive(self._tx[1][self._count])
        elif self._state == "error flag":
            self._set_drive(0)
        elif self._state == "ack" and not self._tx and self._crc_ok and self.ack:
            self._set_drive(0)
        else:
            self._set_drive(1)

    # --- receiving ----------------------------------------------------------

    def _begin_frame(self) -> None:
        self._state, self._count = "frame", 0  # _count: stuffed bits so far
        self._bits, self._run, self._level = [], 0, None
        self._head = self._total = None  # bits to the end of the DLC, and to the end of the CRC
        self._crc_ok = False

    def _error(self, what: str) -> None:
        self.errors.append(f"{self.now:.0f} ns: {what}")
        self._state, self._count = "error flag", 0
        self._tx = None  # (a frame being sent stays queued, to go again)

    def _receive(self, bit: int) -> None:
        state = self._state
        if state == "integrate":
            self._count = self._count + 1 if bit else 0
            if self._count == 11:
                self._state = "idle"
        elif state == "idle":
            if not bit:
                self._begin_frame()
                self._frame_bit(bit)
        elif state == "frame":
            self._frame_bit(bit)
        elif state == "crc stuff":
            if self._tx and self._tx[1][self._count] != bit:
                return self._error("bit error on the stuff bit after the CRC")
            if bit == self._level:
                return self._error("stuff error after the CRC")
            self._state = "delimiter"
        elif state == "delimiter":
            if not bit:
                return self._error("CRC delimiter dominant")
            self._state = "ack"
        elif state == "ack":
            if self._tx and bit:
                return self._error("no acknowledgement")
            self._state = "ack delimiter"
        elif state == "ack delimiter":
            if not bit:
                return self._error("ACK delimiter dominant")
            if not self._tx and not self._crc_ok:
                return self._error("CRC error")
            self._state, self._count = "eof", 0
        elif state == "eof":
            if not bit and self._count < 6:
                return self._error(f"EOF bit {self._count + 1} dominant")
            self._count += 1
            if self._count == 7:
                frame = self._decode()
                if self._tx:
                    self.sent.append(self.queue.pop(0))
                    self._tx = None
                else:
                    self.received.append(frame)
                self._state, self._count = "intermission", 0
        elif state == "intermission":
            if not bit:
                return self._error("dominant bit in the intermission")
            self._count += 1
            if self._count == 3:
                self._state = "idle"
        elif state == "error flag":
            self._count += 1
            if self._count == 6:
                self._state, self._count = "error delimiter", 0
        elif state == "error delimiter":
            self._count = self._count + 1 if bit else 0  # recessive from when the other flags end
            if self._count == 8:
                self._state, self._count = "intermission", 0

    def _frame_bit(self, bit: int) -> None:
        if self._tx:
            sent = self._tx[1][self._count]
            if sent and not bit and self._in_arbitration():
                self.lost += 1
                self._tx = None
            elif sent != bit:
                return self._error(f"bit error: sent {sent}, read {bit}")
        self._count += 1
        if self._run == 5:  # this bit must be a stuff bit
            if bit == self._level:
                return self._error("stuff error")
            self._run, self._level = 1, bit
            return
        self._run = self._run + 1 if bit == self._level else 1
        self._level = bit
        self._bits.append(bit)
        n = len(self._bits)
        if n == 14:  # the IDE bit
            self._head = 39 if bit else 19
        if n == self._head:  # the DLC is in
            remote, code = self._bits[n - 7], int("".join(map(str, self._bits[n - 4 :])), 2)
            self._total = n + (0 if remote else 8 * min(code, 8)) + 15
        if n == self._total:
            self._crc_ok = can_crc15(self._bits[:-15]) == int("".join(map(str, self._bits[-15:])), 2)
            self._state = "crc stuff" if self._run == 5 else "delimiter"

    def _in_arbitration(self) -> bool:
        n = len(self._bits)  # the unstuffed bits before this one: SOF is 0, the ID starts at 1
        return 1 <= n <= (32 if self._tx[0].extended else 13)

    def _decode(self):
        from pemu.can import Frame

        b = self._bits
        value = lambda lo, hi: int("".join(map(str, b[lo:hi])), 2)  # noqa: E731
        extended = bool(b[13])
        ident = (value(1, 12) << 18) | value(14, 32) if extended else value(1, 12)
        head = 39 if extended else 19
        remote, code = bool(b[head - 7]), value(head - 4, head)
        n = 0 if remote else min(code, 8)
        data = bytes(value(head + 8 * i, head + 8 * i + 8) for i in range(n))
        return Frame(ident, data, extended, remote, None if (code == n and not remote) else code)


def _can_stuff(bits: list[int]) -> list[int]:
    out, run, level = [], 0, None
    for bit in bits:
        out.append(bit)
        run, level = (run + 1, level) if bit == level else (1, bit)
        if run == 5:
            out.append(1 - bit)
            run, level = 1, 1 - bit
    return out


# --- DALI ----------------------------------------------------------------------
#
# DALI (IEC 62386): a two-wire bus that idles high and that any device pulls low
# (a wired AND); 1200 bit/s, Manchester coded, MSB first. A half bit (Te) is
# 416.7 us. A 1 is low then high, a 0 high then low; a frame starts with a 1.
# Timing limits (IEC 62386-101 ed.2, tables 16, 18 and 19 as quoted in Renesas
# R01AN4653; the reply window from Microchip TB3200 and Beckhoff's EL6821 docs):

DALI_TE_US = 1e6 / 2400
DALI_TX_HALF = (366.7, 466.7)  # what a transmitter may send as a half bit, us
DALI_TX_DOUBLE = (733.3, 933.3)
DALI_TX_STOP_US = 2450  # a transmitter's stop condition, at least
DALI_RX_HALF = (333.3, 500.0)  # what a receiver must take as a half bit
DALI_RX_DOUBLE = (666.7, 1000.0)
DALI_RX_STOP_US = 2400  # a receiver takes this much idle as the end of a frame
DALI_REPLY_MS = (5.5, 10.5)  # forward frame end to backward frame start
DALI_AFTER_BACKWARD_MS = 2.4  # backward frame end to the next forward frame, at least
DALI_FORWARD_GAP_MS = 22 * DALI_TE_US / 1000  # forward to forward, at least (9.17 ms)
DALI_YES = 0xFF


def dali_halves(bits: list[int]) -> list[int]:
    """The levels of a frame's half bits, the start bit first."""
    return [level for bit in [1] + bits for level in ((0, 1) if bit else (1, 0))]


def dali_schedule(start_us: float, bits: list[int], half_us: float, rng=None, jitter_us: float = 0.0) -> list:
    """(time, level) for each change of a frame's waveform, then (end, None) once it is over."""
    halves = dali_halves(bits) + [1]
    out, level = [], 1
    for n, half in enumerate(halves):
        if half != level:
            jitter = rng.uniform(-jitter_us, jitter_us) if rng and n else 0.0
            out.append((start_us + n * half_us + jitter, half))
            level = half
    out.append((start_us + (len(halves) - 1) * half_us, None))
    return out


class DaliReceiver:
    """Decodes frames from the bus level, sampled once a tick, as IEC 62386-101
    asks of a receiver: each time between edges must be a half bit (333.3 to
    500 us) or a double half bit (666.7 to 1000 us), and 2.4 ms of idle bus
    ends a frame. With `transmitter=True` it also holds the frame to what a
    transmitter may send (366.7 to 466.7 us, 733.3 to 933.3 us): it raises
    AssertionError when a frame is not, or, with `transmitter="record"`, lists
    the widths that were not in `outside` for the caller to judge.

    `step(bus, now)` returns a finished frame, (bits, first edge, last edge), a
    frame that broke the timing as (None, first edge, last edge), or None."""

    def __init__(self, transmitter: bool = False, level: int = 1):
        self.transmitter = transmitter
        self._edges: list[float] = []
        self._level = level  # the bus level it starts from
        self.outside: list[float] = []  # the last frame's widths outside a transmitter's limits

    @property
    def busy(self) -> bool:
        return bool(self._edges)

    def step(self, bus: int, now: float):
        if bus != self._level:
            self._level = bus
            if self._edges or bus == 0:
                self._edges.append(now)
            return None
        if self._edges and bus == 1 and now - self._edges[-1] >= DALI_RX_STOP_US:
            edges, self._edges = self._edges, []
            return self._decode(edges), edges[0], edges[-1]
        return None

    def _decode(self, edges: list[float]):
        halves, level = [], 0
        self.outside = []
        for a, b in zip(edges, edges[1:]):
            width = b - a
            if DALI_RX_HALF[0] <= width <= DALI_RX_HALF[1]:
                n, limits = 1, DALI_TX_HALF
            elif DALI_RX_DOUBLE[0] <= width <= DALI_RX_DOUBLE[1]:
                n, limits = 2, DALI_TX_DOUBLE
            else:
                return None
            if not limits[0] <= width <= limits[1]:
                self.outside.append(width)
                assert self.transmitter is not True, f"{a:.0f} us: a {'half' if n == 1 else 'double'} bit of {width:.0f} us"
            halves += [level] * n
            level ^= 1
        if len(halves) % 2:
            halves.append(1)  # the last bit's second half, high, runs into the idle bus
        pairs = [tuple(halves[i:i + 2]) for i in range(0, len(halves), 2)]
        if not pairs or pairs[0] != (0, 1) or any(p not in ((0, 1), (1, 0)) for p in pairs):
            return None
        return [1 if p == (0, 1) else 0 for p in pairs[1:]]


def _dali_bits(value: int, width: int) -> list[int]:
    return [(value >> (width - 1 - i)) & 1 for i in range(width)]


def _dali_value(bits: list[int]) -> int:
    return int("".join(map(str, bits)), 2)


class DaliGear:
    """A DALI control gear (a lamp), from IEC 62386-102: the part of it that a
    controller's frames reach.

    Each tick: `drive()` (0 to pull the bus low, 1 to let go), then `step(bus)`
    with the bus level. Times in us.

    It takes 16-bit forward frames: direct arc power (the address byte's last
    bit 0), and the commands OFF, RECALL MAX LEVEL, RECALL MIN LEVEL, QUERY
    STATUS, QUERY CONTROL GEAR PRESENT, QUERY ACTUAL LEVEL, QUERY MAX LEVEL and
    QUERY MIN LEVEL, to its short address, to all, or to all with no short
    address; and the special commands that give it a short address: TERMINATE,
    DTR0, INITIALISE and RANDOMISE (each only when sent twice within 100 ms),
    COMPARE, WITHDRAW, SEARCHADDRH/M/L, PROGRAM SHORT ADDRESS, VERIFY SHORT
    ADDRESS and QUERY SHORT ADDRESS. It ignores 8- and 24-bit frames.

    It answers `reply_ms` after the forward frame's last edge (by default
    anywhere in 5.5 to 10.5 ms, at random), at `rate` times 1200 bit/s, each
    edge moved by up to `jitter_us`; the next `broken` answers leave out one
    edge. It checks the controller: its frames'
    timing against what a transmitter may send, at least 9.17 ms (22 Te)
    between forward frames, and 2.4 ms after a backward frame. `log` lists
    what it received and sent.
    """

    def __init__(self, tick_us: float, short_address: int | None = None, random_address: int | None = None,
                 reply_ms: float | None = None, rate: float = 1.0, jitter_us: float = 0.0, seed: int = 0,
                 level: int = 0, check_controller: bool = True, broken: int = 0):
        self.tick_us = tick_us
        self.broken = broken  # answers still to send with one middle edge left out
        self.short_address = short_address
        self.random_address = random_address if random_address is not None else 0xFFFFFF
        self.reply_ms, self.rate, self.jitter_us = reply_ms, rate, jitter_us
        self.level, self.max_level, self.min_level = level, 254, 1
        self.search_address = 0xFFFFFF
        self.dtr0 = 0
        self.initialising = False
        self.withdrawn = False
        self.log: list[str] = []
        self.now = 0.0
        self._rng = __import__("random").Random(seed)
        self._rx = DaliReceiver(transmitter="record")
        self.check_controller = check_controller
        self._tx: list = []
        self._drive = 1
        self._last_forward_end = -1e9
        self._last_backward_end = -1e9
        self._previous = None  # (frame, its last edge) for commands sent twice

    def drive(self) -> int:
        return self._drive

    def step(self, bus: int) -> None:
        while self._tx and self._tx[0][0] <= self.now + 1e-6:
            level = self._tx.pop(0)[1]
            self._drive = 1 if level is None else level
        if self._tx:  # sending: our own frame is not one to decode
            self._rx = DaliReceiver(transmitter="record", level=bus)
        else:
            done = self._rx.step(bus, self.now)
            if done:
                self._frame(*done)
        self.now += self.tick_us

    # --- frames ----------------------------------------------------------

    def _frame(self, bits, first: float, last: float) -> None:
        if bits is None:
            self.log.append("framing error")
            self._previous = None
            return
        if len(bits) == 8:  # another gear's backward frame
            self._last_backward_end = last
            return
        if len(bits) != 16:
            self.log.append(f"{len(bits)}-bit frame ignored")
            self._previous = None
            return
        if self.check_controller:
            assert not self._rx.outside, f"{first:.0f} us: a forward frame with edges {self._rx.outside} us apart"
            gap = (first - self._last_forward_end) / 1000
            assert gap >= DALI_FORWARD_GAP_MS - 0.05, f"{first:.0f} us: forward frames {gap:.2f} ms apart"
            gap = (first - self._last_backward_end) / 1000
            assert gap >= DALI_AFTER_BACKWARD_MS, f"{first:.0f} us: a forward frame {gap:.2f} ms after a backward frame"
        self._last_forward_end = last
        address, data = _dali_value(bits[:8]), _dali_value(bits[8:])
        twice = self._previous is not None and self._previous[0] == (address, data) and last - self._previous[1] <= 100_000
        self._previous = None if twice else ((address, data), last)
        self.log.append(f"{address:02x} {data:02x}")
        answer = self._command(address, data, twice)
        if answer is not None:
            self._answer(answer, last)

    def _answer(self, value: int, after: float) -> None:
        delay = self.reply_ms if self.reply_ms is not None else self._rng.uniform(*DALI_REPLY_MS)
        half = DALI_TE_US / self.rate
        self._tx = dali_schedule(after + delay * 1000, _dali_bits(value, 8), half, self._rng, self.jitter_us)
        if self.broken:
            self.broken -= 1
            del self._tx[len(self._tx) // 2]  # an edge left out: every level after it is the other way
        self._last_backward_end = self._tx[-2][0]  # its last edge, as frames are timed from
        self.log.append(f"answer {value:02x}")

    # --- IEC 62386-102 -----------------------------------------------------

    def _ours(self, address: int) -> bool:
        if address >> 1 == 0x7F:  # broadcast
            return True
        if address >> 1 == 0x7E:  # broadcast to gear with no short address
            return self.short_address is None
        if address >> 7 == 0:
            return self.short_address == (address >> 1) & 0x3F
        return False  # groups: this gear is in none

    def _command(self, address: int, data: int, twice: bool) -> int | None:
        if 0xA1 <= address <= 0xBF and address & 1:
            return self._special(address, data, twice)
        if not self._ours(address):
            return None
        if not address & 1:  # direct arc power
            if data != 0xFF:
                self.level = 0 if data == 0 else max(self.min_level, min(self.max_level, data))
            return None
        if data == 0x00:
            self.level = 0
        elif data == 0x05:
            self.level = self.max_level
        elif data == 0x06:
            self.level = self.min_level
        elif data == 0x90:  # QUERY STATUS: bit 2, lamp on; bit 6, no short address
            return (0x04 if self.level else 0) | (0x40 if self.short_address is None else 0)
        elif data == 0x91:
            return DALI_YES
        elif data == 0xA0:
            return self.level
        elif data == 0xA1:
            return self.max_level
        elif data == 0xA2:
            return self.min_level
        return None

    def _special(self, address: int, data: int, twice: bool) -> int | None:
        if address == 0xA1:  # TERMINATE
            self.initialising = False
        elif address == 0xA3:  # DTR0
            self.dtr0 = data
        elif address == 0xA5:  # INITIALISE
            if twice and (data == 0x00 or (data == 0xFF and self.short_address is None)
                          or (data & 1 and data >> 1 == self.short_address)):
                self.initialising, self.withdrawn = True, False
                self.log.append("initialising")
        elif not self.initialising:
            return None
        elif address == 0xA7:  # RANDOMISE
            if twice and data == 0x00:
                self.random_address = self._rng.randrange(1 << 24)
        elif address == 0xA9:  # COMPARE
            if not self.withdrawn and self.random_address <= self.search_address:
                return DALI_YES
        elif address == 0xAB:  # WITHDRAW
            if self.random_address == self.search_address:
                self.withdrawn = True
        elif address in (0xB1, 0xB3, 0xB5):  # SEARCHADDRH, M, L
            shift = {0xB1: 16, 0xB3: 8, 0xB5: 0}[address]
            self.search_address = (self.search_address & ~(0xFF << shift)) | (data << shift)
        elif address == 0xB7:  # PROGRAM SHORT ADDRESS
            if self.random_address == self.search_address:
                if data == 0xFF:
                    self.short_address = None
                elif data & 1 and data >> 1 < 64:
                    self.short_address = data >> 1
                    self.log.append(f"short address {self.short_address}")
        elif address == 0xB9:  # VERIFY SHORT ADDRESS
            if data & 1 and data >> 1 == self.short_address:
                return DALI_YES
        elif address == 0xBB:  # QUERY SHORT ADDRESS
            if self.random_address == self.search_address and not self.withdrawn:
                return 0xFF if self.short_address is None else (self.short_address << 1) | 1
        return None


class DaliController:
    """A DALI application controller, from IEC 62386-101, for testing control
    gear. `start(gen)` runs `send(...)` or a sequence of them; each tick,
    `drive()` then `step(bus)`. `send(address, data)` sends a forward frame
    (or, with a third byte, a 24-bit one),
    waits for a backward frame and returns its byte, None if none started
    within 12.4 ms, or "garbled" if what came back was not one. It checks the
    gear: the backward frame must start 5.5 to 10.5 ms after the forward
    frame's last edge, with a transmitter's timing (unless `check_gear` is
    False: when several gear answer at once, the bus carries no one
    transmitter's timing). It sends at `rate` times 1200 bit/s, each edge moved
    by up to `jitter_us`, and leaves 13.5 ms between frames."""

    def __init__(self, tick_us: float, rate: float = 1.0, jitter_us: float = 0.0, seed: int = 0,
                 check_gear: bool = True):
        self.tick_us, self.rate, self.jitter_us = tick_us, rate, jitter_us
        self.check_gear = check_gear
        self.now = 0.0
        self._rng = __import__("random").Random(seed)
        self._rx = DaliReceiver(transmitter=True)
        self._tx: list = []
        self._drive = 1
        self._bus = 1
        self._task = None
        self.result = None
        self.reply_delays: list[float] = []  # ms, forward frame end to backward frame start
        self._quiet_since = 0.0

    def drive(self) -> int:
        return self._drive

    def step(self, bus: int) -> None:
        while self._tx and self._tx[0][0] <= self.now + 1e-6:
            level = self._tx.pop(0)[1]
            self._drive = 1 if level is None else level
        self._bus = bus
        if self._task is not None:
            try:
                next(self._task)
            except StopIteration as stop:
                self.result, self._task = stop.value, None
        self.now += self.tick_us

    def start(self, gen) -> None:
        self.result, self._task = None, gen

    @property
    def done(self) -> bool:
        return self._task is None

    def _wait(self, us: float):
        end = self.now + us
        while self.now < end - 1e-6:
            yield

    def send(self, *data: int, gap_ms: float = 13.5):
        yield from self._wait(max(0.0, self._quiet_since + gap_ms * 1000 - self.now))
        bits = [bit for byte in data for bit in _dali_bits(byte, 8)]
        self._tx = dali_schedule(self.now + self.tick_us, bits, DALI_TE_US / self.rate, self._rng, self.jitter_us)
        end = self._tx[-2][0]  # the frame's last edge, which the reply is timed from
        while self._tx:
            yield
        rx = DaliReceiver(transmitter=self.check_gear, level=self._bus)
        while True:
            yield
            done = rx.step(self._bus, self.now)
            if done:
                bits, first, last = done
                delay = (first - end) / 1000
                self.reply_delays.append(delay)
                slack = self.tick_us / 1000  # the bus is seen once a tick
                assert DALI_REPLY_MS[0] - slack <= delay <= DALI_REPLY_MS[1] + slack, \
                    f"a backward frame {delay:.2f} ms after the forward frame"
                self._quiet_since = last
                if bits is None or len(bits) != 8:
                    return "garbled"
                return _dali_value(bits)
            if not rx.busy and self.now - end > 12_400:
                self._quiet_since = self.now
                return None

    def run(self, *gens):
        results = []
        for gen in gens:
            results.append((yield from gen))
        return results


# --- 10 Mbit/s Ethernet (10BASE-T, IEEE 802.3 clause 14) ----------------------
# Times are in ns. Line levels are what a receiver or a line driver shows: 1 while the
# pair is driven positive. FCSs come from zlib and not from the chip's side of the code.


class EthernetTalker:
    """A station's transmitter: the level its frames and link pulses put on the pair.

    ppm is how far its clock is off; jitter how far each edge may be from its place;
    after a frame's end mark the line goes back to `idle`, as the receiver shows it.
    """

    BIT = 100.0
    END_MARK = 300.0

    def __init__(self, ppm: float = 0, jitter: float = 0, idle: int = 0, rng=None):
        self.bit = self.BIT / (1 + ppm / 1e6)
        self.jitter = jitter
        self.idle = idle
        self.rng = rng
        self.edges: list[tuple[float, int]] = []  # (time, level from then on)
        self.busy_until = 0.0
        self._next = 0
        self._level = idle

    def _drive(self, time: float, level: int) -> None:
        if (self.edges[-1][1] if self.edges else self.idle) != level:
            offset = self.rng.uniform(-self.jitter, self.jitter) if self.jitter else 0
            self.edges.append((time + offset, level))

    def send(self, data: bytes, at: float) -> float:
        """Put the bytes on the line from time `at`, then the end mark. Returns when that ends."""
        assert at >= self.busy_until
        time = at
        for byte in data:
            for bit in range(8):
                value = (byte >> bit) & 1
                self._drive(time, 1 - value)  # the first half is the opposite of the bit
                self._drive(time + self.bit / 2, value)
                time += self.bit
        self._drive(time, 1)
        time += self.END_MARK
        self._drive(time, self.idle)
        self.busy_until = time
        return time

    def link_pulse(self, at: float) -> None:
        assert at >= self.busy_until
        self._drive(at, 1)
        self._drive(at + 100, 0)
        self.busy_until = at + 100

    def level(self, time: float) -> int:
        """The level at `time`. Ask in order of time."""
        while self._next < len(self.edges) and self.edges[self._next][0] <= time:
            self._level = self.edges[self._next][1]
            self._next += 1
        return self._level


class EthernetListener:
    """What a station hears from a line driver (TXD and its enable), a sample per clock.

    Checks every time the standard sets for a transmitter, decodes the frames, and
    checks their preamble and FCS. Anything else, like a frame cut short by a jam, is
    in `jammed`.
    """

    def __init__(self, sample_ns: float):
        self.sample = sample_ns
        self.time = 0.0
        self.frames: list[bytes] = []  # destination to FCS
        self.starts: list[float] = []  # when each transmission started, frames and jams alike
        self.ends: list[float] = []
        self.pulses: list[float] = []  # when each link pulse came
        self.jammed: list[int] = []  # bits sent, for each transmission that was not a frame
        self._runs: list[list] | None = None  # [level, samples] while the driver is on
        self._start = 0.0

    def step(self, txd: int, enable: int) -> None:
        self.time += self.sample
        if enable:
            if self._runs is None:
                self._runs, self._start = [], self.time
            if self._runs and self._runs[-1][0] == txd:
                self._runs[-1][1] += 1
            else:
                self._runs.append([txd, 1])
        elif self._runs is not None:
            runs, self._runs = self._runs, None
            self._transmission([(level, count * self.sample) for level, count in runs])

    def _transmission(self, runs: list[tuple[int, float]]) -> None:
        if len(runs) == 1:
            level, length = runs[0]
            assert level == 1 and 75 <= length <= 125, f"a link pulse is 100 ns high, not {length} at {level}"
            assert not self.pulses or 8e6 <= self._start - self.pulses[-1] <= 24e6 or self.ends, "link pulses 8 to 24 ms apart"
            self.pulses.append(self._start)
            return
        level, mark = runs[-1]
        assert level == 1 and mark >= 250, f"the end mark is at least 250 ns high, not {mark}"
        halves = []
        for level, length in runs[:-1]:
            assert length in (50.0, 100.0), f"{length} ns between edges"
            halves += [level] * round(length / 50)
        halves += [1] * (len(halves) % 2)  # the last bit was a 1, and ran into the end mark
        bits = []
        for first, second in zip(halves[::2], halves[1::2]):
            assert first != second, f"no edge in the middle of bit {len(bits)}"
            bits.append(second)
        if self.ends:
            assert self._start - self.ends[-1] >= 9600, "at least 9.6 us between frames"
        self.starts.append(self._start)
        self.ends.append(self.time - mark)
        data = bytes(sum(bit << n for n, bit in enumerate(bits[i : i + 8])) for i in range(0, len(bits) - 7, 8))
        body = data[8:]
        whole = len(bits) % 8 == 0 and data[:8] == b"\x55" * 7 + b"\xd5" and len(body) >= 64
        if whole and zlib.crc32(body[:-4]).to_bytes(4, "little") == body[-4:]:
            self.frames.append(body)
        else:
            self.jammed.append(len(bits))
