"""Host side of the chip's SPI interface (src/pemu_host.v).

These functions build the bytes of one SPI transaction (mode 0, MSB first, CS
low for the whole transaction). Sending them is up to the caller, so the same
code serves a test bench and a real SPI port. While the first byte is sent,
the chip returns its STATUS byte.

Typical use:
    write(REG_CTRL, [CTRL_CLEAR])      halt the engine and empty both FIFOs
    load(prog)                         write the settings and the program
    write(REG_CTRL, [CTRL_RUN])        start it
    read(REG_STATUS, 1)                find out how much room and data there is
    write(REG_FIFO, data)              at most `4 - tx_level` bytes
    read(REG_FIFO, count)              at most `rx_level` bytes
"""

from dataclasses import dataclass

from .isa import Program

(
    REG_CTRL,
    REG_STATUS,
    REG_CLKDIV_L,
    REG_CLKDIV_H,
    REG_PINCFG,
    REG_OPENDRAIN,
    REG_LAST,
    REG_PROG_ADDR,
    REG_PROG_DATA,
    REG_FIFO,
) = range(10)
REG_ID = 15

READ = 0x80  # or-ed into the command byte
CTRL_RUN = 0x01
CTRL_CLEAR = 0x02  # empty both FIFOs
ID = 0x50

FIFO_DEPTH = 4
PROG_SIZE = 32  # instructions of program memory on the chip


@dataclass(frozen=True)
class Status:
    run: bool
    rx_level: int  # bytes waiting to be read
    tx_level: int  # bytes the program has not taken yet

    @property
    def tx_room(self) -> int:
        return FIFO_DEPTH - self.tx_level


def parse_status(byte: int) -> Status:
    return Status(run=bool(byte >> 7), rx_level=(byte >> 4) & 7, tx_level=byte & 7)


def write(reg: int, data) -> bytes:
    """A transaction that writes `data` starting at register `reg`."""
    return bytes([reg]) + bytes(data)


def read(reg: int, count: int) -> bytes:
    """A transaction that reads `count` bytes starting at register `reg`.

    The reply is one byte longer than `count`: STATUS, then the data.
    """
    return bytes([READ | reg]) + bytes(count)


def load(prog: Program) -> bytes:
    """A transaction that writes a program and its settings. The engine must be halted."""
    if not 1 <= len(prog.words) <= PROG_SIZE:
        raise ValueError(f"program has {len(prog.words)} instructions, the chip holds 1-{PROG_SIZE}")
    div = prog.clkdiv - 1
    settings = [
        div & 0xFF,
        div >> 8,
        (int(prog.msb_first) << 4) | (prog.side_pin or 0),
        prog.opendrain,
        len(prog.words) - 1,
        0,  # PROG_ADDR: the program starts at address 0
    ]
    # The register number stops at PROG_DATA, so the instructions follow on.
    return write(REG_CLKDIV_L, settings) + b"".join(word.to_bytes(2, "big") for word in prog.words)
