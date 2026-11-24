"""Tick-accurate emulator for one engine. See isa.py for the instruction set.

This is the golden model: the RTL engine should match it tick for tick.
`Emu(prog)` runs one program on its own; pemu.chip.Chip runs four engines
that share program memory and pins, the way the chip does.
"""

from collections import deque

from . import isa
from .isa import Instr, Program


class Emu:
    def __init__(self, prog: Program, fifo_depth: int = 4, memory: list | None = None):
        """`memory` is program memory shared with other engines; by default the engine has its own,
        holding just `prog`."""
        if memory is None:
            if not prog.words:
                raise ValueError("empty program")
            if prog.last >= isa.PROG_SIZE:
                raise ValueError(f"the program ends at {prog.last}, past the end of program memory")
            memory = [None] * isa.PROG_SIZE
            memory[prog.origin : prog.last + 1] = prog.words
        self.memory = memory
        self.prog = prog  # the settings; the instructions are in memory
        self.start = prog.origin
        self.last = prog.last
        self.fifo_depth = fifo_depth
        self.tx_fifo: deque[int] = deque()  # host -> engine
        self.rx_fifo: deque[int] = deque()  # engine -> host
        # Pin inputs, driven by the test bench.
        self.ui_in = 0
        self.uio_in = 0
        # The pins as the whole chip drives them, set by Chip before each tick;
        # None while the engine runs on its own.
        self.levels: int | None = None
        self.reset()

    def reset(self):
        """Reset the engine and empty its FIFOs and flags."""
        self.halt()
        self.flags = 0  # sticky bits set by FLAG; the host reads and clears them
        self.tx_fifo.clear()
        self.rx_fifo.clear()

    def halt(self):
        """Reset the engine: registers, pc and outputs. The FIFOs and flags stay."""
        self.pc = self.start
        self.x = self.y = 0
        self.isr = self.osr = 0
        self.delay = 0
        self.uo_out = 0
        self.uio_out = 0
        self.uio_oe = 0
        self.ticks = 0
        self.flags_set = 0  # flags set on the latest tick
        self._escaped = False
        self.crc = 0
        self.timed_out = False  # the last WATCH gave up
        self.watch_ticks = 0  # ticks the WATCH under way has run, 0 if none is
        self.watch_level = 0  # its pin's level on its first tick

    # --- host side -------------------------------------------------------

    def host_write(self, data: bytes) -> None:
        """Queue bytes for PULL. The model's host fifo is unbounded for convenience."""
        self.tx_fifo.extend(data)

    def host_read(self) -> bytes:
        data = bytes(self.rx_fifo)
        self.rx_fifo.clear()
        return data

    # --- pins ------------------------------------------------------------

    def _is_open_drain(self, idx: int) -> bool:
        return idx >= 8 and bool((self.prog.opendrain >> (idx - 8)) & 1)

    def read_pin(self, idx: int) -> int:
        if self.levels is not None:
            return (self.levels >> idx) & 1
        if idx < 8:
            return (self.ui_in >> idx) & 1
        bit = idx - 8
        src = self.uio_out if (self.uio_oe >> bit) & 1 else self.uio_in
        return (src >> bit) & 1

    def write_pin(self, idx: int, value: int) -> None:
        if idx < 8:
            self.uo_out = (self.uo_out & ~(1 << idx)) | (value << idx)
            return
        mask = 1 << (idx - 8)
        if self._is_open_drain(idx):
            # 0 drives low, 1 releases the pin.
            self.uio_out &= ~mask
            self.uio_oe = (self.uio_oe & ~mask) if value else (self.uio_oe | mask)
        else:
            self.uio_out = (self.uio_out & ~mask) | (mask if value else 0)
            self.uio_oe |= mask

    def output_level(self, idx: int) -> int:
        """The level last written to an output pin."""
        if idx < 8:
            return (self.uo_out >> idx) & 1
        bit = idx - 8
        if self._is_open_drain(idx):
            return 0 if (self.uio_oe >> bit) & 1 else 1
        return (self.uio_out >> bit) & 1

    # --- shift registers -------------------------------------------------

    def _shift_out(self) -> int:
        if self.prog.msb_first:
            bit = self.osr >> 7
            self.osr = (self.osr << 1) & isa.REG_MASK
        else:
            bit = self.osr & 1
            self.osr >>= 1
        return bit

    def _shift_in(self, bit: int) -> None:
        if self.prog.msb_first:
            self.isr = ((self.isr << 1) | bit) & isa.REG_MASK
        else:
            self.isr = (self.isr >> 1) | (bit << 7)

    # --- execution -------------------------------------------------------

    def fetch(self) -> int:
        """The instruction at the pc."""
        word = self.memory[self.pc]
        if word is None:
            raise ValueError(f"no instruction at address {self.pc}")
        return word

    def tick(self) -> None:
        """Advance one tick (= prog.clkdiv clocks)."""
        self.ticks += 1
        self.flags_set = 0
        if self.delay:
            self.delay -= 1
            return

        ins = isa.decode(self.fetch())
        self._escaped = False
        next_pc = self._execute(ins)  # reads pins before the side-set is applied
        if ins.side:
            if self.prog.side_pin is None:
                raise ValueError(f"side-set at pc={self.pc}, but the program has no side pin")
            self.write_pin(self.prog.side_pin, 1 if ins.side == isa.SIDE_HIGH else 0)
        if next_pc is not None:
            self.pc = next_pc
            self.delay = 0 if self._escaped else ins.delay

    def _execute(self, ins: Instr) -> int | None:
        """Run one instruction. Returns the next pc, or None if it stalled."""
        next_pc = self.start if self.pc == self.last else (self.pc + 1) % isa.PROG_SIZE
        pin = ins.arg & 0xF

        if ins.op == isa.OP_JMP:
            return ins.arg if self._condition(ins.cond) else next_pc
        if ins.op == isa.OP_WATCH:
            level = self.read_pin(pin)
            self.watch_ticks += 1
            if self.watch_ticks == 1:
                self.watch_level = level
            elif level != self.watch_level:
                self.timed_out, self.watch_ticks = False, 0
                return next_pc
            if self.watch_ticks == self.prog.timeout:
                self.timed_out, self.watch_ticks = True, 0
                return next_pc
            return None
        if ins.op == isa.OP_WAIT:
            if self.read_pin(pin) != ins.arg >> 7:
                if not ins.arg & isa.WAIT_ESCAPE:
                    return None
                if self.prog.escape_pin is None:
                    raise ValueError(f"escape at pc={self.pc}, but the program has no escape pin")
                if self.read_pin(self.prog.escape_pin) != bool(ins.arg & isa.WAIT_ESCAPE_HIGH):
                    return None
                self._escaped = True
                return self.prog.escape_addr
        elif ins.op == isa.OP_IN:
            bit = int(self.timed_out) if ins.arg & isa.IN_TIMEOUT else self.read_pin(pin)
            self._shift_in(bit)
            self.crc = isa.crc_step(self.crc, self.prog.crc_poly, bit)
        elif ins.op == isa.OP_OUT:
            self.write_pin(pin, self._shift_out())
        elif ins.op == isa.OP_PIN:
            action = isa.PIN_ACTIONS[ins.arg >> 6]
            if action == "float":
                if pin >= 8:
                    self.uio_oe &= ~(1 << (pin - 8))
            elif action == "toggle":
                self.write_pin(pin, self.output_level(pin) ^ 1)
            else:
                self.write_pin(pin, 1 if action == "high" else 0)
        elif ins.op == isa.OP_SET:
            setattr(self, isa.REGS[ins.arg >> 7], ins.arg & 0x7F)
        elif ins.op == isa.OP_MISC:
            sub = ins.arg >> 4
            if sub == isa.MISC_PULL:
                if not self.tx_fifo:
                    return None
                self.osr = self.tx_fifo.popleft() & isa.REG_MASK
            elif sub == isa.MISC_PEEK:
                if not self.tx_fifo:
                    return None
                self.osr = self.tx_fifo[0] & isa.REG_MASK
            elif sub == isa.MISC_FLAG:
                self.flags_set = 1 << (ins.arg & 3)
                self.flags |= self.flags_set
            elif sub == isa.MISC_PUSH:
                if len(self.rx_fifo) >= self.fifo_depth:
                    return None
                self.rx_fifo.append(self.isr)
            elif sub == isa.MISC_MOV:
                setattr(self, isa.REGS[(ins.arg >> 2) & 3], getattr(self, isa.REGS[ins.arg & 3]))
            elif sub == isa.MISC_CRC:
                self.crc = isa.crc_ones(self.prog.crc_poly) if ins.arg & isa.CRC_ONES else 0
            else:
                raise ValueError(f"reserved misc instruction {sub} at pc={self.pc}")
        else:
            raise ValueError(f"reserved opcode {ins.op} at pc={self.pc}")
        return next_pc

    def _condition(self, cond: int) -> bool:
        if cond & isa.COND_PIN:
            return self.read_pin(cond & 0xF) == 1
        if cond >= len(isa.CONDS):
            raise ValueError(f"reserved jmp condition {cond} at pc={self.pc}")
        name = isa.CONDS[cond]
        if name == "always":
            return True
        if name == "osr":
            return self._shift_out() == 1
        if name == "xney":
            return self.x != self.y
        if name == "empty":
            return not self.tx_fifo
        if name == "timeout":
            return self.timed_out
        if name == "crcok":
            return self.crc == self.prog.crc_check
        reg = name[0]  # xz, xdec, yz, ydec
        value = getattr(self, reg)
        if name.endswith("dec"):
            setattr(self, reg, (value - 1) & isa.REG_MASK)
            return value != 0
        return value == 0

    def run(self, ticks: int) -> None:
        for _ in range(ticks):
            self.tick()
