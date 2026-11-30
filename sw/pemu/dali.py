"""Host side of sw/programs/dali.s, a DALI (IEC 62386) application controller,
and of sw/programs/dali_gear.s, control gear (`Gear`, at the end).

The firmware sends forward frames and receives backward frames; this module
builds the frames, reads the replies, and does what takes several frames:
commands sent twice, and giving control gear short addresses by the random
address search of IEC 62386-102.

`Controller` methods are generators, as in pemu.usb: each yields the bytes for
the firmware and takes back its two-byte reply. `drive(steps, exchange)` runs
one against a blocking `exchange(command) -> reply`, `drive_async` against a
coroutine, and `blocking(exchange)` makes a controller whose methods just
return:

    dali = blocking(exchange)
    dali.send(short(3), QUERY_ACTUAL_LEVEL)   # the level, or None
    dali.commission()                          # [(random address, short address), ...]
"""

NO_ANSWER, ANSWER, GARBLED = 0, 1, 2  # the firmware's status byte
YES = 0xFF

# Commands (IEC 62386-102), the second byte after a command address
OFF, RECALL_MAX_LEVEL, RECALL_MIN_LEVEL = 0x00, 0x05, 0x06
QUERY_STATUS, QUERY_CONTROL_GEAR_PRESENT = 0x90, 0x91
QUERY_ACTUAL_LEVEL, QUERY_MAX_LEVEL, QUERY_MIN_LEVEL = 0xA0, 0xA1, 0xA2

# Special commands: the first byte
TERMINATE, DTR0, INITIALISE, RANDOMISE, COMPARE, WITHDRAW = 0xA1, 0xA3, 0xA5, 0xA7, 0xA9, 0xAB
SEARCHADDRH, SEARCHADDRM, SEARCHADDRL = 0xB1, 0xB3, 0xB5
PROGRAM_SHORT_ADDRESS, VERIFY_SHORT_ADDRESS, QUERY_SHORT_ADDRESS = 0xB7, 0xB9, 0xBB

BROADCAST = 0xFF  # to every gear, a command
BROADCAST_LEVEL = 0xFE  # to every gear, a level


class Garbled:
    """A reply that was not one good backward frame: several gear answered at once, or a framing error."""

    def __repr__(self) -> str:
        return "GARBLED"


GARBLED_REPLY = Garbled()


def short(address: int, command: bool = True) -> int:
    """The address byte for a short address: a command, or (command=False) a level."""
    if not 0 <= address < 64:
        raise ValueError(f"short address {address} out of range")
    return (address << 1) | int(command)


def frame(*data: int) -> bytes:
    """What dali.s takes to send a forward frame of these bytes."""
    if len(data) not in (2, 3):
        raise ValueError("a forward frame is 2 or 3 bytes")
    return bytes([len(data) - 1, *data])


def parse(reply: bytes):
    """The firmware's two bytes: None for no answer, the byte, or GARBLED_REPLY."""
    status, value = reply
    if status == NO_ANSWER:
        return None
    if status == ANSWER:
        return value
    if status == GARBLED:
        return GARBLED_REPLY
    raise ValueError(f"unknown status {status}")


def drive(steps, exchange):
    """Run a Controller method against a blocking exchange(command) -> two reply bytes."""
    try:
        command = next(steps)
        while True:
            command = steps.send(exchange(command))
    except StopIteration as done:
        return done.value


async def drive_async(steps, exchange):
    try:
        command = next(steps)
        while True:
            command = steps.send(await exchange(command))
    except StopIteration as done:
        return done.value


class Controller:
    def send(self, *data: int):
        """One forward frame; the reply: None, a byte, or GARBLED_REPLY."""
        return parse((yield frame(*data)))

    def send_twice(self, *data: int):
        """A configuration command, which control gear only act on when it comes twice in 100 ms."""
        yield from self.send(*data)
        return (yield from self.send(*data))

    def _search_address(self, value: int, current: list):
        for i, (command, shift) in enumerate(((SEARCHADDRH, 16), (SEARCHADDRM, 8), (SEARCHADDRL, 0))):
            byte = (value >> shift) & 0xFF
            if current[i] != byte:
                yield from self.send(command, byte)
                current[i] = byte

    def commission(self, first: int = 0, all_gear: bool = True):
        """Give short addresses from `first` up to every control gear (or, with
        all_gear=False, only to those with none), by the random address search:
        each round, a binary search finds the lowest random address still in
        the search; COMPARE counts any reply, even a garbled one, as a yes,
        since several gear answer at once. Returns [(random address, short
        address), ...] in the order found."""
        yield from self.send_twice(INITIALISE, 0x00 if all_gear else 0xFF)
        yield from self.send_twice(RANDOMISE, 0x00)
        current = [None, None, None]
        found = []
        address = first
        while address < 64:
            yield from self._search_address(0xFFFFFF, current)
            if (yield from self.send(COMPARE, 0x00)) is None:
                break  # no gear left in the search
            low, high = 0, 0xFFFFFF
            while low < high:
                middle = (low + high) // 2
                yield from self._search_address(middle, current)
                if (yield from self.send(COMPARE, 0x00)) is not None:
                    high = middle
                else:
                    low = middle + 1
            yield from self._search_address(low, current)
            yield from self.send(PROGRAM_SHORT_ADDRESS, short(address))
            if (yield from self.send(VERIFY_SHORT_ADDRESS, short(address))) != YES:
                raise RuntimeError(f"the gear at random address {low:06x} did not take short address {address}")
            yield from self.send(WITHDRAW, 0x00)
            found.append((low, address))
            address += 1
        yield from self.send(TERMINATE, 0x00)
        return found


class Gear:
    """The host side of dali_gear.s: one control gear's state, and its answers
    to the commands of IEC 62386-102 that `Controller` uses: levels, the
    queries of status, presence and levels, and the random address search.

    Give `take()` the two bytes of each frame dali_gear.s receives; it returns
    what to write back: 0 for no answer, or 1 and the answer. Call `dropped()`
    when the firmware raises flag 0 (a frame that was not 16 bits came in
    between). A command that only counts when sent twice counts when the same
    frame comes twice with nothing between."""

    def __init__(self, short_address: int | None = None, seed: int | None = None):
        import random

        self.short_address = short_address
        self.level, self.max_level, self.min_level = 0, 254, 1
        self.random_address = self.search_address = 0xFFFFFF
        self.initialising = self.withdrawn = False
        self.dtr0 = 0
        self._random = random.Random(seed)
        self._previous = None

    def dropped(self) -> None:
        self._previous = None

    def take(self, frame_bytes: bytes) -> bytes:
        address, data = frame_bytes
        repeated = self._previous == (address, data)
        self._previous = None if repeated else (address, data)
        answer = self._special(address, data, repeated) if 0xA1 <= address <= 0xBF and address & 1 else \
            self._addressed(address, data)
        return b"\x00" if answer is None else bytes([1, answer])

    def _for_us(self, address: int) -> bool:
        if address in (0xFE, 0xFF):
            return True
        if address in (0xFC, 0xFD):
            return self.short_address is None
        return address < 0x80 and address >> 1 == self.short_address

    def _addressed(self, address: int, data: int):
        if not self._for_us(address):
            return None
        if not address & 1:
            if data != 0xFF:
                self.level = 0 if data == 0 else min(max(data, self.min_level), self.max_level)
            return None
        queries = {QUERY_CONTROL_GEAR_PRESENT: YES, QUERY_ACTUAL_LEVEL: self.level,
                   QUERY_MAX_LEVEL: self.max_level, QUERY_MIN_LEVEL: self.min_level,
                   QUERY_STATUS: (0x04 if self.level else 0) | (0x40 if self.short_address is None else 0)}
        if data in queries:
            return queries[data]
        self.level = {OFF: 0, RECALL_MAX_LEVEL: self.max_level, RECALL_MIN_LEVEL: self.min_level}.get(data, self.level)
        return None

    def _special(self, address: int, data: int, repeated: bool):
        selected = self.initialising and self.random_address == self.search_address
        if address == TERMINATE:
            self.initialising = False
        elif address == DTR0:
            self.dtr0 = data
        elif address == INITIALISE and repeated:
            mine = data == 0x00 or (data == 0xFF and self.short_address is None) or \
                (data & 1 and data >> 1 == self.short_address)
            if mine:
                self.initialising, self.withdrawn = True, False
        elif not self.initialising:
            pass
        elif address == RANDOMISE and repeated and data == 0x00:
            self.random_address = self._random.randrange(1 << 24)
        elif address == COMPARE:
            return YES if not self.withdrawn and self.random_address <= self.search_address else None
        elif address == WITHDRAW and selected:
            self.withdrawn = True
        elif address in (SEARCHADDRH, SEARCHADDRM, SEARCHADDRL):
            shift = {SEARCHADDRH: 16, SEARCHADDRM: 8, SEARCHADDRL: 0}[address]
            self.search_address = (self.search_address & ~(0xFF << shift)) | (data << shift)
        elif address == PROGRAM_SHORT_ADDRESS and selected:
            self.short_address = None if data == 0xFF else data >> 1
        elif address == VERIFY_SHORT_ADDRESS:
            return YES if data >> 1 == self.short_address and data & 1 else None
        elif address == QUERY_SHORT_ADDRESS and selected and not self.withdrawn:
            return 0xFF if self.short_address is None else short(self.short_address)
        return None


class _Blocking:
    def __init__(self, controller: Controller, exchange):
        self.controller, self.exchange = controller, exchange

    def __getattr__(self, name):
        method = getattr(self.controller, name)
        return lambda *args, **kwargs: drive(method(*args, **kwargs), self.exchange)


def blocking(exchange, controller: Controller | None = None):
    return _Blocking(controller or Controller(), exchange)
