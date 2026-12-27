"""Instruction set v4.

v0 was a PIO-like strawman. v1 fixed what transmit-side firmware found wrong
with it, and v2 adds what receive-side firmware needed. v3 keeps the v2
instructions and runs them on four engines that share 256 instructions of
program memory and the pins. v4 adds what a low-speed USB host needed: a
timed wait for a change (WATCH), the bit it found (`in timeout`), and a CRC
unit. docs/isa-notes.md gives the reason for every feature.

The chip (v3)
    Four engines, each with its own registers, FIFOs, flags and settings.
    Program memory is 256 instructions in eight blocks of 32. Each block
    belongs to one engine, and an engine can only run code from its own
    blocks. A program runs from its start address, and the pc wraps back to
    the start after the last instruction. Jump targets and the escape address
    are absolute, so a program is relocated when it is placed (see relocate).
    Outputs are shared: an output is high if any engine drives it high, and an
    open-drain pin is low if any engine pulls it low. Every engine reads the
    pins as the chip drives them, so one engine sees another's outputs at once.

Machine state (per engine)
    pc        program counter, wraps to the start after the last instruction
    x, y      8-bit scratch registers / loop counters
    isr, osr  8-bit input / output shift registers
    tx fifo   host -> engine bytes, read by PULL and PEEK
    rx fifo   engine -> host bytes, written by PUSH
    flags     four sticky bits that the program sets and the host reads and clears
    crc       16-bit CRC register, fed with every bit IN shifts into the ISR
    timed out whether the last WATCH gave up (1) or saw its pin change (0)

Program settings (loaded with the program, fixed while it runs)
    clkdiv     clocks per tick, 1-65536
    order      shift direction of both shift registers: lsb first or msb first
    opendrain  the uio pins that are open drain: writing 1 to one of them
               releases it instead of driving it high
    side pin   one output pin that any instruction except JMP can also drive
    escape     one input pin and one address: a WAIT can give up and jump there
    origin     where the program sits in program memory: the pc starts there,
               and wraps back there after the program's last instruction
    timeout    how many ticks a WATCH waits for a change, 1-256
    crc        a polynomial and a check value for the CRC unit (below)

Timing
    One "tick" is `clkdiv` clocks. Every instruction takes 1 tick plus `delay`
    (0-7) extra ticks; JMP has no delay. PULL, PEEK, PUSH, WAIT and WATCH
    stall (repeat every tick) until they can complete; the delay runs after
    they complete. A WAIT that escapes jumps at once, without its delay.
    A side-set takes effect on the instruction's first tick, stalled or not.
    Within a tick, pins are read before anything is written.
    Each engine has its own clkdiv. Engines started by the same host write
    count their ticks from the same clock.

Pins
    Input index:  0-7 = ui[0..7],  8-15 = uio[0..7]
    Output index: 0-7 = uo[0..7],  8-15 = uio[0..7]
    On the chip, uo[7] carries the host interface's MISO, so a program cannot
    drive output 7 and the assembler rejects it.
    Reading a uio pin that an engine is driving returns the driven level.

Shifting
    OUT and `JMP osr` take one bit out of the OSR; IN puts one bit into the ISR.
    lsb first: bits leave from bit 0 and enter at bit 7.
    msb first: bits leave from bit 7 and enter at bit 0.
    Either way, eight bits shifted in form a byte in the order they arrived.

Encoding (16 bits)
    JMP     [15:13] = 0     [12:8] condition          [7:0] target address
    others  [15:13] opcode  [12:11] side  [10:8] delay  [7:0] argument

    side    0 = none, 1 = side pin low, 2 = side pin high

    op  mnemonic  argument
    0   JMP       see below
    1   WAIT      [7] level, [6] escape on, [5] escape level, [3:0] input pin
                  Stall until pin == level. With escape on, if the pin is not
                  at that level and the escape pin == escape level, jump to
                  the escape address instead.
    2   IN        [3:0] input pin                shift the pin into the ISR
                  [4] = 1: shift the timed-out bit instead of a pin
    3   OUT       [3:0] output pin               shift an OSR bit onto the pin
    4   PIN       [7:6] action, [3:0] output pin low / high / float / toggle
    5   SET       [7] register, [6:0] value      x or y = value (0-127)
    6   misc      [7:4] = 0  PULL                osr = tx fifo (stalls if empty)
                  [7:4] = 1  PUSH                rx fifo = isr (stalls if full)
                  [7:4] = 2  MOV                 [3:2] destination, [1:0] source
                                                 0 = x, 1 = y, 2 = isr, 3 = osr
                  [7:4] = 3  PEEK                osr = the next tx fifo byte,
                                                 which stays in the fifo
                                                 (stalls if empty)
                  [7:4] = 4  FLAG                [1:0] flag: set that flag
                  [7:4] = 5  CRC                 [0] = 0: crc = 0; 1: crc = all
                                                 ones, as wide as the polynomial
    7   WATCH     [3:0] input pin                stall until the pin differs from
                                                 its level on the WATCH's first
                                                 tick, or give up on its
                                                 `timeout`-th tick

    JMP conditions
    0   always
    1   xz        x == 0
    2   xdec      x != 0, then x is decremented whether or not the jump is taken
    3   yz        y == 0
    4   ydec      y != 0, then y is decremented whether or not the jump is taken
    5   osr       shift one bit out of the OSR; jump if it is 1
    6   xney      x != y
    7   empty     the tx fifo is empty
    8   timeout   the last WATCH gave up
    9   crcok     crc == the check value
    16+n pin n    input pin n is high

    "float" turns a uio pin back into an input.

    A WATCH sees a change from its second tick on, and a change on the tick it
    would give up still counts. Like a WAIT it takes its delay after it ends,
    either way; its side-set is on its first tick. Untimed waits (WAIT) and
    WATCH are separate so that v3 programs are unchanged.

CRC
    Every IN feeds its bit into the CRC: crc = (crc >> 1) ^ (poly if the bit
    differs from crc bit 0). That is a CRC sent LSB first, with the polynomial
    reflected and right-aligned: USB CRC16 is 0xA001, CRC5 0x14, 1-Wire CRC8
    0x8C. A CRC sent MSB first, like CAN's, works with its polynomial
    bit-reversed (CAN CRC15: 0x4CD1), the register then holding it reversed.
    After a packet and its CRC have gone in, `jmp crcok` compares the register
    with the check value: for USB CRC16 from all ones, 0xB001.
    The register has 16 bits for a polynomial of the host's choice, and 32 for
    one fixed one, CRC-32 (0xEDB88320, check value 0xDEBB20E3), as Ethernet uses.

    Reserved encodings must not be used. The emulator rejects them.
"""

from dataclasses import dataclass, replace

PROG_SIZE = 256  # instructions; limited by the 8-bit JMP target
BLOCK_SIZE = 32  # program memory comes in blocks of this many instructions
NUM_BLOCKS = PROG_SIZE // BLOCK_SIZE
NUM_ENGINES = 4
MAX_DELAY = 7
MAX_CLKDIV = 65536
HOST_OUTPUT = 7  # output index taken by the host interface
SET_MAX = 127
REG_MASK = 0xFF
NUM_FLAGS = 4

OP_JMP, OP_WAIT, OP_IN, OP_OUT, OP_PIN, OP_SET, OP_MISC, OP_WATCH = range(8)
MISC_PULL, MISC_PUSH, MISC_MOV, MISC_PEEK, MISC_FLAG, MISC_CRC = range(6)
IN_TIMEOUT = 0x10  # IN argument bit: the timed-out bit, not a pin
CRC_ONES = 0x01  # CRC argument bit
CRC32_POLY, CRC32_CHECK = 0xEDB88320, 0xDEBB20E3  # the one 32-bit CRC
MAX_TIMEOUT = 256

CONDS = ["always", "xz", "xdec", "yz", "ydec", "osr", "xney", "empty", "timeout", "crcok"]
COND_PIN = 0x10  # or-ed with an input pin index
REGS = ["x", "y", "isr", "osr"]  # MOV operands; SET takes the first two
PIN_ACTIONS = ["low", "high", "float", "toggle"]
SIDE_NONE, SIDE_LOW, SIDE_HIGH = range(3)
LEVELS = ["low", "high"]  # side field = 1 + index; also the escape level
WAIT_LEVEL = 0x80  # WAIT argument bits
WAIT_ESCAPE = 0x40
WAIT_ESCAPE_HIGH = 0x20


@dataclass(frozen=True)
class Instr:
    op: int
    arg: int = 0
    delay: int = 0
    side: int = 0
    cond: int = 0  # JMP only


def encode(ins: Instr) -> int:
    if not (0 <= ins.op < 8 and 0 <= ins.arg <= 0xFF):
        raise ValueError(f"field out of range: {ins}")
    if ins.op == OP_JMP:
        if ins.delay or ins.side or not 0 <= ins.cond < 32:
            raise ValueError(f"invalid jmp: {ins}")
        return (ins.cond << 8) | ins.arg
    if ins.cond or not (0 <= ins.delay <= MAX_DELAY and 0 <= ins.side <= SIDE_HIGH):
        raise ValueError(f"field out of range: {ins}")
    return (ins.op << 13) | (ins.side << 11) | (ins.delay << 8) | ins.arg


def decode(word: int) -> Instr:
    op, arg = (word >> 13) & 0x7, word & 0xFF
    if op == OP_JMP:
        return Instr(op, arg, cond=(word >> 8) & 0x1F)
    return Instr(op, arg, delay=(word >> 8) & 0x7, side=(word >> 11) & 0x3)


@dataclass
class Program:
    words: list[int]
    clkdiv: int = 1  # clocks per tick
    msb_first: bool = False  # shift direction of the ISR and OSR
    opendrain: int = 0  # bit n set = uio[n] is open drain
    side_pin: int | None = None  # output pin index driven by side-set
    escape_pin: int | None = None  # input pin index watched by `wait ... escape`
    escape_addr: int = 0  # where such a wait jumps to
    origin: int = 0  # address of the first instruction; also where the pc starts and wraps to
    timeout: int = MAX_TIMEOUT  # ticks a WATCH waits, 1-256
    crc_poly: int = 0  # reflected, right-aligned
    crc_check: int = 0  # what `jmp crcok` compares the CRC with

    @property
    def last(self) -> int:
        """Address of the last instruction."""
        return self.origin + len(self.words) - 1

    @property
    def blocks(self) -> range:
        """The program memory blocks the program occupies."""
        return range(self.origin // BLOCK_SIZE, self.last // BLOCK_SIZE + 1)


def relocate(prog: Program, origin: int) -> Program:
    """The program moved to start at `origin`: jump targets and the escape address move with it."""
    if not (0 <= origin and origin + len(prog.words) <= PROG_SIZE):
        raise ValueError(f"{len(prog.words)} instructions do not fit at address {origin}")
    shift = origin - prog.origin
    words = []
    for word in prog.words:
        ins = decode(word)
        if ins.op == OP_JMP:
            ins = Instr(OP_JMP, ins.arg + shift, cond=ins.cond)
        words.append(encode(ins))
    return replace(prog, words=words, origin=origin, escape_addr=prog.escape_addr + shift)


def crc_ones(poly: int) -> int:
    """All ones, as wide as the polynomial: every bit up to its highest set bit."""
    mask = poly
    for shift in (1, 2, 4, 8, 16):
        mask |= mask >> shift
    return mask


def crc_step(crc: int, poly: int, bit: int) -> int:
    return (crc >> 1) ^ (poly if (crc ^ bit) & 1 else 0)

