"""Behavioural bus models for testing programs in the emulator.

Each model is stepped once per emulator tick with the levels on the bus. They
follow the protocol, not the firmware, so an ordering or timing mistake in a
program shows up as a wrong transaction or a failed assertion.
"""

from pemu.emu import Emu


def uio_drive(emu: Emu, bit: int) -> int | None:
    """Level the engine drives on uio[bit], or None while the pin floats."""
    if (emu.uio_oe >> bit) & 1:
        return (emu.uio_out >> bit) & 1
    return None


def set_uio_in(emu: Emu, bit: int, level: int) -> None:
    emu.uio_in = (emu.uio_in & ~(1 << bit)) | (level << bit)


class SpiTarget:
    """Mode 0, MSB-first SPI target.

    Shifts out `responses` one byte after another and records the bytes it
    receives, grouped by CS-low period, in `transactions`.
    """

    def __init__(self, responses: bytes = b""):
        self.responses = bytes(responses)
        self._sent = 0  # response bytes fully shifted out
        self.transactions: list[bytes] = []
        self.miso = 1
        self._cs, self._sck = 1, 0
        self._rx: list[int] = []
        self._shift = self._nbits = 0
        self._out = self._out_bits = 0
        self._mosi_at_rise = 0

    def _load(self) -> None:
        self._out = self.responses[self._sent] if self._sent < len(self.responses) else 0xFF
        self._out_bits = 0
        self.miso = self._out >> 7

    def step(self, cs: int, sck: int, mosi: int) -> None:
        if self._cs and not cs:  # CS falls: start of transaction
            assert sck == 0, "SCK must idle low when CS falls (mode 0)"
            self._rx, self._shift, self._nbits = [], 0, 0
            self._load()
        elif not self._cs and cs:  # CS rises: end of transaction
            assert sck == 0, "SCK must be low when CS rises"
            assert self._nbits == 0, "CS rose in the middle of a byte"
            self.transactions.append(bytes(self._rx))
            self.miso = 1
        elif not cs:
            if sck and not self._sck:  # rising edge: sample MOSI
                self._mosi_at_rise = mosi
                self._shift = (self._shift << 1) | mosi
                self._nbits += 1
                if self._nbits == 8:
                    self._rx.append(self._shift)
                    self._shift = self._nbits = 0
            elif self._sck and not sck:  # falling edge: shift MISO
                self._out_bits += 1
                if self._out_bits == 8:
                    self._sent += 1
                    self._load()
                else:
                    self.miso = (self._out >> (7 - self._out_bits)) & 1
            elif sck:
                assert mosi == self._mosi_at_rise, "MOSI changed while SCK was high"
        self._cs, self._sck = cs, sck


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
