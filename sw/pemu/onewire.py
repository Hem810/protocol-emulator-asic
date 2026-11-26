"""Host side of sw/programs/onewire.s: 1-Wire commands, replies and the ROM search.

The command builders return the bytes to send to the firmware. `OneWire` wraps
a link to it, `transact(commands, reply_length) -> reply`, and gives the usual
operations:

    bus = OneWire(transact)
    if bus.reset():
        bus.write(b"\\x33")             # READ ROM
        rom = bus.read(8, crc=True)    # the chip checks the ROM's CRC
    roms = bus.search()                # every device on the bus
"""

RESET = bytes([0x01])
CRC = bytes([0x02])  # check the CRC of the bits read since the last one, and start again


class CrcError(Exception):
    """Bytes read from the bus failed their CRC."""


def touch(value: int, bits: int = 8) -> bytes:
    """One command: write `bits` bits of `value` (first in bit 0), reading the bus in each slot."""
    if not 1 <= bits <= 8 or value >> bits:
        raise ValueError(f"cannot touch {bits} bits of {value:#x}")
    return bytes([(bits - 1) << 2, value])


def present(reply: int) -> bool:
    """Whether a device answered a reset, from the reset's reply byte."""
    return not reply >> 7


def touched(reply: int, bits: int = 8) -> int:
    """The bits read in a touch, from its reply byte."""
    return reply >> (8 - bits)


def crc_good(reply: int) -> bool:
    """Whether the bits read before a CRC command ended in their CRC, from its reply byte."""
    return reply == 0


def crc8(data: bytes) -> int:
    """The Dallas/Maxim 1-Wire CRC (x^8 + x^5 + x^4 + 1, LSB first), by table."""
    crc = 0
    for byte in data:
        crc = _CRC_TABLE[crc ^ byte]
    return crc


def _crc_entry(value: int) -> int:
    for _ in range(8):
        value = (value >> 1) ^ (0x8C if value & 1 else 0)
    return value


_CRC_TABLE = [_crc_entry(i) for i in range(256)]


class OneWire:
    def __init__(self, transact):
        self.transact = transact

    def reset(self) -> bool:
        """Reset the bus; True if any device is present."""
        return present(self.transact(RESET, 1)[0])

    def write(self, data: bytes) -> None:
        self.transact(b"".join(touch(byte) for byte in data), len(data))

    def read(self, count: int, crc: bool = False) -> bytes:
        """Read `count` bytes. With `crc`, the last of them is the CRC of the rest, and the
        chip checks it: CrcError if it is wrong."""
        if not crc:
            return bytes(touched(r) for r in self.transact(touch(0xFF) * count, count))
        reply = self.transact(CRC + touch(0xFF) * count + CRC, count + 2)
        data = bytes(touched(r) for r in reply[1:-1])
        if not crc_good(reply[-1]):
            raise CrcError(f"{data.hex()} fails its CRC")
        return data

    def search(self) -> list[bytes]:
        """The ROM codes of every device on the bus, by the search in Maxim AN187.

        Each ROM bit costs two commands: read the bit and its complement from
        every device at once, then write the direction to follow.
        """
        roms: list[bytes] = []
        rom = [0] * 64
        last_discrepancy = -1
        while True:
            if not self.reset():
                return roms
            self.write(b"\xf0")  # SEARCH ROM
            last_zero = -1
            for i in range(64):
                pair = touched(self.transact(touch(0b11, 2), 1)[0], 2)
                bit, complement = pair & 1, pair >> 1
                if bit and complement:
                    raise RuntimeError(f"no device answered ROM bit {i}")
                if bit != complement:
                    direction = bit
                elif i < last_discrepancy:
                    direction = rom[i]
                else:
                    direction = int(i == last_discrepancy)
                if bit == complement and direction == 0:
                    last_zero = i
                rom[i] = direction
                self.transact(touch(direction, 1), 1)
            code = bytes(sum(rom[8 * b + k] << k for k in range(8)) for b in range(8))
            if crc8(code[:7]) != code[7]:
                raise RuntimeError(f"ROM {code.hex()} fails its CRC")
            roms.append(code)
            if last_zero < 0:
                return roms
            last_discrepancy = last_zero
