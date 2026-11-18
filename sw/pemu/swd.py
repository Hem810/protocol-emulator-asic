"""Host side of sw/programs/swd.s: SWD transfers, built from drive and read commands.

`Swd` wraps a link to the firmware, `transact(commands, reply_length) -> reply`:

    swd = Swd(transact)
    dpidr = swd.connect()              # JTAG-to-SWD switch, line reset, read DPIDR
    swd.write(DP, CTRL_STAT, 0x5000_0000)
    word = swd.read_mem(0x2000_0000)   # through a MEM-AP at APSEL 0

A transfer is two round trips: the request and the acknowledge first, so that
the data phase is only clocked when the target said OK.
"""

DP, AP = False, True
# DP registers (address bits A[3:2], as a byte address)
DPIDR = ABORT = 0x0
CTRL_STAT = 0x4
SELECT = 0x8
RDBUFF = 0xC
# MEM-AP registers
CSW, TAR, DRW, IDR = 0x00, 0x04, 0x0C, 0xFC

ACK_OK, ACK_WAIT, ACK_FAULT = 0b001, 0b010, 0b100
JTAG_TO_SWD = 0xE79E  # sent LSB first
IDLE_CYCLES = 8


class SwdError(Exception):
    pass


def drive(value: int, bits: int) -> bytes:
    """A command that drives `bits` bits of `value` on SWDIO, first in bit 0."""
    if not 1 <= bits <= 128 or value >> bits:
        raise ValueError(f"cannot drive {bits} bits of {value:#x}")
    return bytes([((bits - 1) << 1) | 1]) + value.to_bytes((bits + 7) // 8, "little")


def read(bits: int) -> bytes:
    """A command that reads `bits` bits from SWDIO."""
    if not 1 <= bits <= 128:
        raise ValueError(f"cannot read {bits} bits")
    return bytes([(bits - 1) << 1])


def reply_length(bits: int) -> int:
    return (bits + 7) // 8


def bits_of(reply: bytes, bits: int) -> int:
    """The value of a read's reply."""
    value = int.from_bytes(reply[:-1], "little")
    last = bits - 8 * (len(reply) - 1)
    return value | ((reply[-1] >> (8 - last)) << (8 * (len(reply) - 1)))


def parity(value: int) -> int:
    return bin(value).count("1") & 1


def request(ap: bool, read_: bool, addr: int) -> int:
    """The 8-bit request: start, APnDP, RnW, A[2:3], parity, stop, park."""
    a2, a3 = (addr >> 2) & 1, (addr >> 3) & 1
    return 1 | (ap << 1) | (read_ << 2) | (a2 << 3) | (a3 << 4) | (parity(ap | read_ << 1 | a2 << 2 | a3 << 3) << 5) | (1 << 7)


class Swd:
    def __init__(self, transact, retries: int = 100):
        self.transact = transact
        self.retries = retries
        self.waits = 0  # WAIT acknowledges seen

    def line_reset(self) -> None:
        self.transact(drive((1 << 56) - 1, 56) + drive(0, IDLE_CYCLES), 0)

    def connect(self) -> int:
        """Switch the target from JTAG to SWD, reset the line, and read DPIDR (which must come first)."""
        ones = drive((1 << 56) - 1, 56)
        self.transact(ones + drive(JTAG_TO_SWD, 16) + ones + drive(0, IDLE_CYCLES), 0)
        return self.read(DP, DPIDR)

    def read(self, ap: bool, addr: int) -> int:
        return self._transfer(ap, True, addr, 0)

    def write(self, ap: bool, addr: int, value: int) -> None:
        self._transfer(ap, False, addr, value)

    def _transfer(self, ap: bool, read_: bool, addr: int, value: int) -> int:
        for _ in range(self.retries):
            reply = self.transact(drive(request(ap, read_, addr), 8) + read(4), 1)
            ack = bits_of(reply, 4) >> 1  # the first bit is the turnaround
            if ack == ACK_OK:
                if read_:
                    # 32 data bits, parity, turnaround; then idle with SWDIO low.
                    data = bits_of(self.transact(read(34) + drive(0, IDLE_CYCLES), 5), 34)
                    word, check = data & 0xFFFF_FFFF, (data >> 32) & 1
                    if parity(word) != check:
                        raise SwdError(f"parity error reading {'AP' if ap else 'DP'} {addr:#x}: {word:#010x}")
                    return word
                payload = value | (parity(value) << 32)
                self.transact(read(1) + drive(payload, 33) + drive(0, IDLE_CYCLES), 1)
                return 0
            self.transact(read(1) + drive(0, IDLE_CYCLES), 1)  # turnaround back to the host
            if ack == ACK_WAIT:
                self.waits += 1
                continue
            if ack == ACK_FAULT:
                raise SwdError(f"FAULT on {'AP' if ap else 'DP'} {addr:#x}")
            raise SwdError(f"no acknowledge (got {ack:03b}): the target needs a line reset")
        raise SwdError(f"still WAIT after {self.retries} tries")

    # --- a MEM-AP at APSEL 0 ---------------------------------------------

    def select(self, apsel: int, bank: int) -> None:
        self.write(DP, SELECT, (apsel << 24) | (bank << 4))

    def read_ap(self, addr: int) -> int:
        """Read an AP register. AP reads are posted: the value comes from RDBUFF."""
        self.select(0, addr >> 4)
        self.read(AP, addr & 0xC)
        return self.read(DP, RDBUFF)

    def write_ap(self, addr: int, value: int) -> None:
        self.select(0, addr >> 4)
        self.write(AP, addr & 0xC, value)

    def read_mem(self, address: int) -> int:
        self.write_ap(TAR, address)
        return self.read_ap(DRW)

    def write_mem(self, address: int, value: int) -> None:
        self.write_ap(TAR, address)
        self.write_ap(DRW, value)
