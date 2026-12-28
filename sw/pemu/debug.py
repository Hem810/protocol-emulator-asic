"""Host side of the bus debugging programs: i2c_spy.s, i2c_fault.s and edges.s.

The first two run beside a live I2C bus, outside the chip or between two of its
engines: one writes down everything that happens, the other spoils one chosen
clock, to show what the devices on the bus do about it. The third times the
levels of an unknown line, and `bit_time` works out its speed from them, so
that the host can load the program that reads it.
"""

ACK, NACK, START, STOP, CUT = range(5)  # what i2c_spy.s writes

DONE, TOO_LATE = 1 << 0, 1 << 1  # the flags of i2c_fault.s


class I2cLog:
    """Turns the bytes of i2c_spy.s into events: "start", "stop", (byte, acknowledged), and
    ("cut", n) before a START or STOP that came after n whole bits of a byte, 1 to 8."""

    def __init__(self):
        self.events: list = []
        self._tag: int | None = None  # of an event whose second byte has not come yet

    def feed(self, data: bytes) -> list:
        """Takes the next bytes and returns the events they complete."""
        new = []
        for byte in data:
            if self._tag is None and byte in (START, STOP):
                new.append("start" if byte == START else "stop")
            elif self._tag is None:
                if byte > CUT:
                    raise ValueError(f"{byte:#04x} does not start an event: the log has lost bytes")
                self._tag = byte
            else:
                new.append(("cut", (7 - byte) & 0xFF) if self._tag == CUT else (byte, self._tag == ACK))
                self._tag = None
        self.events += new
        return new

    def __str__(self) -> str:
        return i2c_text(self.events)


def i2c_text(events: list) -> str:
    """One line for each transfer: `S 50w+ 20+ 55+ S 50r+ c3+ 3c- P`. + is an ACK, - a NACK, and
    /3 says that the START or STOP after it cut a byte short after three bits."""
    out, address = [], False
    for event in events:
        if event in ("start", "stop"):
            out.append("S" if event == "start" else "P\n")
            address = event == "start"
        elif event[0] == "cut":
            out.append(f"/{event[1]}")
        else:
            byte, acknowledged = event
            what = f"{byte >> 1:02x}{'r' if byte & 1 else 'w'}" if address else f"{byte:02x}"
            out.append(what + ("+" if acknowledged else "-"))
            address = False
    return " ".join(out).replace("\n ", "\n").strip()


# --- i2c_fault.s: the three bytes that arm it --------------------------------------------


def _clock(byte: int, bit: int | None) -> int:
    """How many clocks after the address byte: byte 0 is the address, 1 the first after it, and
    bit 7 the first of a byte; None is its ACK."""
    clocks = 9 * byte if bit is None else 9 * byte - 1 - bit
    if not 0 <= clocks <= 255 or bit is not None and not 0 <= bit <= 7:
        raise ValueError("a fault can hit the address's ACK and the 28 bytes after it")
    return clocks


def force_low(address: int, read: bool, byte: int, bit: int | None) -> bytes:
    """Makes that bit a 0. For a `bit` of None it makes the byte acknowledged, whoever listens."""
    return bytes([(address << 1) | read, _clock(byte, bit), 0])


def stretch(address: int, read: bool, byte: int, bit: int | None, us: float, tick_us: float = 0.04) -> bytes:
    """Holds SCL low before that bit, as a slow device does, for about `us` microseconds."""
    turns = round(us / (257 * tick_us))
    if not 1 <= turns <= 255:
        raise ValueError(f"{us} us is not between {257 * tick_us:.0f} and {255 * 257 * tick_us:.0f}")
    return bytes([(address << 1) | read, _clock(byte, bit), turns])


# --- edges.s -----------------------------------------------------------------------------


def levels(data: bytes, tick_ns: float = 20) -> list[float]:
    """How long each level lasted, in ns, the first one low and then in turns."""
    out, ticks = [], 0
    for byte in data:
        if byte == 255:
            ticks += 260
        elif byte < 128:
            out.append((ticks + 2 * (127 - byte) + 6) * tick_ns)
            ticks = 0
        else:
            raise ValueError(f"{byte:#04x} is not from edges.s")
    return out


def bit_time(lengths: list[float], longest: int = 9) -> float:
    """The length of a bit on a line whose levels are whole numbers of bits.

    The shortest level is taken for one bit, so there must be one, as there is in almost any
    text. Levels of up to `longest` bits then refine it; a UART has at most nine low or high in
    a row inside a byte, and an idle line can stay high for any time."""
    if not lengths:
        raise ValueError("no levels to measure")
    bit = min(lengths)
    for _ in range(4):
        inside = [length for length in lengths if length < (longest + 0.5) * bit]
        bit = sum(inside) / sum(round(length / bit) for length in inside)
    return bit
