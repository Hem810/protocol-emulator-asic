"""Host side of the chip's SPI interface (src/pemu_host.v and src/pemu_cluster.v).

These functions build the bytes of one SPI transaction (mode 0, MSB first, CS
low for the whole transaction). Sending them is up to the caller, so the same
code serves a test bench, the chip model in pemu.chip and a real SPI port.

A transaction is a command byte, then data bytes:

    command   bit 7 = 1 to read, 0 to write; bits 6:5 = engine; bits 4:0 = register
    data      written to, or read from, the register. After each data byte the
              register number goes up by one, except FIFO and the registers from
              PROG_DATA up, which stay put so that they take a stream of bytes.

While the command byte is clocked in, the chip clocks out its SUMMARY: bit n
is set if engine n has bytes for the host, bit 4 + n if engine n has set a flag.

Registers 0-15 belong to the engine named in the command byte:

     0  STATUS     read only: bit 7 = running, bits 6:4 = RX FIFO level,
                   bit 3 = a flag is set, bits 2:0 = TX FIFO level
     1  FIFO       write: a byte for the TX FIFO; read: a byte from the RX FIFO
     2  FLAGS      bits 3:0 = the program's flags; writing 1 to a bit clears it
     3  CLKDIV_L   clocks per tick, minus one
     4  CLKDIV_H
     5  PINCFG     bit 5 = the CRC is CRC-32 (CRC_POLY and CRC_CHECK are then ignored),
                   bit 4 = shift MSB first, bits 3:0 = side pin
     6  OPENDRAIN  bit n = uio[n] is open drain
     7  ESC_PIN    bits 3:0 = escape pin
     8  ESC_ADDR   escape address
     9  START      where the program starts, and where the pc wraps back to
    10  LAST       address of the program's last instruction
    11  CRC_POLY_L the CRC polynomial (v4), low byte
    12  CRC_POLY_H
    13  CRC_CHECK_L  what `jmp crcok` compares the CRC with
    14  CRC_CHECK_H
    15  TIMEOUT    ticks a WATCH waits, 1-256 (0 means 256)

Registers 16-31 belong to the chip; the engine bits are ignored:

    16  CTRL       write: bits 7:4 pick engines, bits 3:0 are their new run bits;
                   engines started by one write tick together. Read: run bits.
    17  CLEAR      write only: bit n empties engine n's FIFOs and clears its flags
    18  BLOCKS_LO  owners of program memory blocks 0-3, two bits each, block 0 in bits 1:0
    19  BLOCKS_HI  owners of blocks 4-7
    20  PROG_ADDR  where the next PROG_DATA word goes
    21  PROG_DATA  write only: instructions, high byte then low byte
    22  LINK       bit 0 = wide: from the next transaction on, data bytes go four bits at a time
    23  DECODE     bit 0 = the Manchester decoder on ui[3] is on (see pemu.manchester)
    31  ID         read only: 0x53

An engine's settings (CLKDIV_L to TIMEOUT) can only be written while it is
halted, and a PROG_DATA word only goes in if the engine that owns its block is
halted. A write to a full TX FIFO is dropped; a read from an empty RX FIFO
returns 0. Taking a block from a running engine is not checked: Layout below
keeps track of which blocks are in use.

The wide link (LINK bit 0) is for protocols faster than one line can feed. The
command byte still goes one bit at a time, and then every SCK carries four bits
of a data byte, high half first: into the chip on ui[7], ui[2], ui[1], ui[0],
out of it on uo[7:4]. uo[3] is the handshake for FIFO, valid from the last SCK
edge of one byte to the first of the next: in a read, the byte about to be
clocked out is real (0 = the FIFO was empty and nothing is taken); in a write,
there is room for one more byte. So a host can hold a transaction open and
stream, instead of asking STATUS. Programs must leave uo[3:6] alone meanwhile.

Typical use:
    layout = Layout()
    for t in layout.load(0, prog): send(t)     halt engine 0, empty its FIFOs, load prog
    write(REG_CTRL, ctrl(start=[0]))           start it
    read(REG_STATUS, 1, engine=0)              find out how much room and data there is
    write(REG_FIFO, data, engine=0)            at most `4 - tx_level` bytes
    read(REG_FIFO, count, engine=0)            at most `rx_level` bytes
    read(REG_FLAGS, 1, engine=0)               which flags the program has set
    write(REG_FLAGS, [mask], engine=0)         clear them
"""

from dataclasses import dataclass

from .isa import BLOCK_SIZE, CRC32_POLY, NUM_BLOCKS, NUM_ENGINES, PROG_SIZE, Program, relocate

(
    REG_STATUS,
    REG_FIFO,
    REG_FLAGS,
    REG_CLKDIV_L,
    REG_CLKDIV_H,
    REG_PINCFG,
    REG_OPENDRAIN,
    REG_ESC_PIN,
    REG_ESC_ADDR,
    REG_START,
    REG_LAST,
    REG_CRC_POLY_L,
    REG_CRC_POLY_H,
    REG_CRC_CHECK_L,
    REG_CRC_CHECK_H,
    REG_TIMEOUT,
) = range(16)
REG_CTRL, REG_CLEAR, REG_BLOCKS_LO, REG_BLOCKS_HI, REG_PROG_ADDR, REG_PROG_DATA, REG_LINK, REG_DECODE = range(16, 24)
REG_ID = 31
ENGINE_REGS = 16  # registers below this belong to an engine

READ = 0x80  # or-ed into the command byte
ENGINE_SHIFT = 5
ID = 0x53

FIFO_DEPTH = 4
LINK_WIDE = 0x01
PINCFG_CRC32 = 0x20


def stays_put(reg: int) -> bool:
    """Whether the register number stays put from one data byte to the next."""
    return reg == REG_FIFO or reg >= REG_PROG_DATA


def command(reg: int, engine: int = 0, read: bool = False) -> int:
    if not (0 <= reg < 32 and 0 <= engine < NUM_ENGINES):
        raise ValueError(f"no register {reg} on engine {engine}")
    return (READ if read else 0) | (engine << ENGINE_SHIFT) | reg


def write(reg: int, data, engine: int = 0) -> bytes:
    """A transaction that writes `data` starting at register `reg`."""
    return bytes([command(reg, engine)]) + bytes(data)


def read(reg: int, count: int, engine: int = 0) -> bytes:
    """A transaction that reads `count` bytes starting at register `reg`.

    The reply is one byte longer than `count`: SUMMARY, then the data.
    """
    return bytes([command(reg, engine, read=True)]) + bytes(count)


def mask(engines) -> int:
    bits = 0
    for engine in engines:
        if not 0 <= engine < NUM_ENGINES:
            raise ValueError(f"there is no engine {engine}")
        bits |= 1 << engine
    return bits


def ctrl(start=(), stop=()) -> list[int]:
    """The CTRL byte that starts some engines and halts others, leaving the rest as they are."""
    on, off = mask(start), mask(stop)
    if on & off:
        raise ValueError("an engine cannot be started and halted at once")
    return [((on | off) << 4) | on]


@dataclass(frozen=True)
class Status:
    run: bool
    rx_level: int  # bytes waiting to be read
    tx_level: int  # bytes the program has not taken yet
    flagged: bool = False  # the program has set a flag: read REG_FLAGS

    @property
    def tx_room(self) -> int:
        return FIFO_DEPTH - self.tx_level


def parse_status(byte: int) -> Status:
    return Status(run=bool(byte >> 7), rx_level=(byte >> 4) & 7, tx_level=byte & 7, flagged=bool(byte & 8))


@dataclass(frozen=True)
class Summary:
    rx_ready: int  # bit n: engine n has bytes for the host
    flagged: int  # bit n: engine n has set a flag


def parse_summary(byte: int) -> Summary:
    return Summary(rx_ready=byte & 0xF, flagged=byte >> 4)


def settings(prog: Program) -> list[int]:
    """The setting registers for a program, from REG_CLKDIV_L to REG_TIMEOUT."""
    div = prog.clkdiv - 1
    crc32 = prog.crc_poly == CRC32_POLY
    poly, check = (0, 0) if crc32 else (prog.crc_poly, prog.crc_check)
    return [
        div & 0xFF,
        div >> 8,
        (PINCFG_CRC32 if crc32 else 0) | (int(prog.msb_first) << 4) | (prog.side_pin or 0),
        prog.opendrain,
        prog.escape_pin or 0,
        prog.escape_addr,
        prog.origin,
        prog.last,
        poly & 0xFF,
        poly >> 8,
        check & 0xFF,
        check >> 8,
        prog.timeout & 0xFF,
    ]


def blocks(owners: list[int]) -> bytes:
    """A transaction that gives every block of program memory to an engine."""
    if len(owners) != NUM_BLOCKS:
        raise ValueError(f"need an owner for each of the {NUM_BLOCKS} blocks")
    mask(owners)  # checks them
    packed = 0
    for block, engine in enumerate(owners):
        packed |= engine << (2 * block)
    return write(REG_BLOCKS_LO, packed.to_bytes(2, "little"))


def load(prog: Program, engine: int = 0) -> list[bytes]:
    """Transactions that write a program where it sits (prog.origin) and give `engine` its settings.

    The engine must be halted and must own the blocks the program sits in.
    """
    if not prog.words or prog.last >= PROG_SIZE:
        raise ValueError(f"program has {len(prog.words)} instructions at {prog.origin}; the chip holds {PROG_SIZE}")
    # PROG_DATA follows PROG_ADDR, and then stays put.
    words = write(REG_PROG_ADDR, [prog.origin] + [b for word in prog.words for b in word.to_bytes(2, "big")])
    return [words, write(REG_CLKDIV_L, settings(prog), engine)]


class Layout:
    """Which engine's program sits in which blocks of program memory, as the host keeps it.

    The chip does not stop the host from taking a block from a running engine,
    so the host places every program in blocks no other program is using.
    """

    def __init__(self):
        self.programs: dict[int, Program] = {}  # engine -> its program, where it sits

    def place(self, engine: int, prog: Program) -> Program:
        """Find whole blocks for `engine`'s program, freeing what it had before, and relocate it there."""
        mask([engine])
        size = -(-len(prog.words) // BLOCK_SIZE)
        used = {block for other, placed in self.programs.items() if other != engine for block in placed.blocks}
        for first in range(NUM_BLOCKS - size + 1):
            if used.isdisjoint(range(first, first + size)):
                placed = relocate(prog, first * BLOCK_SIZE)
                self.programs[engine] = placed
                return placed
        raise ValueError(f"no room for {len(prog.words)} instructions: blocks {sorted(used)} are in use")

    def owners(self) -> list[int]:
        """The owner of each block. Blocks no program uses go to engine 0."""
        owners = [0] * NUM_BLOCKS
        for engine, placed in self.programs.items():
            for block in placed.blocks:
                owners[block] = engine
        return owners

    def load(self, engine: int, prog: Program) -> list[bytes]:
        """Transactions that halt `engine`, empty its FIFOs and flags, and load `prog` on it.

        Start it afterwards with write(REG_CTRL, ctrl(start=[...])), on its own or with others.
        """
        placed = self.place(engine, prog)
        return [
            write(REG_CTRL, ctrl(stop=[engine])),
            write(REG_CLEAR, [mask([engine])]),
            blocks(self.owners()),
            *load(placed, engine),
        ]

