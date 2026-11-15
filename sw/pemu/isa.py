"""Instruction set v1.

v0 was a PIO-like strawman. Writing UART, SPI and I2C against it showed what
was missing; docs/isa-notes.md lists each problem and the change made here.

Machine state (per engine)
    pc        program counter, wraps to 0 after the last instruction
    x, y      8-bit scratch registers / loop counters
    isr, osr  8-bit input / output shift registers
    tx fifo   host -> engine bytes, popped by PULL
    rx fifo   engine -> host bytes, pushed by PUSH

Program settings (loaded with the program, fixed while it runs)
    clkdiv     clocks per tick, 1-65536
    order      shift direction of both shift registers: lsb first or msb first
    opendrain  the uio pins that are open drain: writing 1 to one of them
               releases it instead of driving it high
    side pin   one output pin that any instruction except JMP can also drive

Timing
    One "tick" is `clkdiv` clocks. Every instruction takes 1 tick plus `delay`
    (0-7) extra ticks; JMP has no delay. PULL, PUSH and WAIT stall (repeat
    every tick) until they can complete; the delay runs after they complete.
    A side-set takes effect on the instruction's first tick, stalled or not.
    Within a tick, pins are read before anything is written.

Pins
    Input index:  0-7 = ui[0..7],  8-15 = uio[0..7]
    Output index: 0-7 = uo[0..7],  8-15 = uio[0..7]
    On the chip, uo[7] carries the host interface's MISO, so a program cannot
    drive output 7 and the assembler rejects it.
    Reading a uio pin that the engine is driving returns the driven level.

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
    1   WAIT      [7] level, [3:0] input pin     stall until pin == level
    2   IN        [3:0] input pin                shift the pin into the ISR
    3   OUT       [3:0] output pin               shift an OSR bit onto the pin
    4   PIN       [7:6] action, [3:0] output pin low / high / float / toggle
    5   SET       [7] register, [6:0] value      x or y = value (0-127)
    6   misc      [7:4] = 0  PULL                osr = tx fifo (stalls if empty)
                  [7:4] = 1  PUSH                rx fifo = isr (stalls if full)
                  [7:4] = 2  MOV                 [3:2] destination, [1:0] source
                                                 0 = x, 1 = y, 2 = isr, 3 = osr
    7   reserved

    JMP conditions
    0   always
    1   xz        x == 0
    2   xdec      x != 0, then x is decremented whether or not the jump is taken
    3   yz        y == 0
    4   ydec      y != 0, then y is decremented whether or not the jump is taken
    5   osr       shift one bit out of the OSR; jump if it is 1
    16+n pin n    input pin n is high

    "float" turns a uio pin back into an input.

    Reserved encodings must not be used. The emulator rejects them.
"""

from dataclasses import dataclass

PROG_SIZE = 256  # instructions; limited by the 8-bit JMP target
MAX_DELAY = 7
MAX_CLKDIV = 65536
HOST_OUTPUT = 7  # output index taken by the host interface
SET_MAX = 127
REG_MASK = 0xFF

OP_JMP, OP_WAIT, OP_IN, OP_OUT, OP_PIN, OP_SET, OP_MISC = range(7)
MISC_PULL, MISC_PUSH, MISC_MOV = range(3)

CONDS = ["always", "xz", "xdec", "yz", "ydec", "osr"]
COND_PIN = 0x10  # or-ed with an input pin index
REGS = ["x", "y", "isr", "osr"]  # MOV operands; SET takes the first two
PIN_ACTIONS = ["low", "high", "float", "toggle"]
SIDE_NONE, SIDE_LOW, SIDE_HIGH = range(3)
SIDES = ["low", "high"]  # side field = 1 + index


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
