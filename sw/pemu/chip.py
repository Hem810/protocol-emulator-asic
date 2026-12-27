"""The whole chip as its host sees it: four engines that share program memory
and pins, behind the register interface in src/pemu_cluster.v.

This is the golden model for the RTL's lockstep tests, which step it one clock
at a time beside the RTL, and a stand-in for the chip in the firmware tests:
`transact` takes the same bytes as the chip's SPI port, so the host code in
pemu.host drives both.

Timing, as in the RTL:
  - Each engine counts clocks; it ticks on the last clock of each tick.
  - Within a clock, every engine reads the pins as they were before it, so
    no engine sees what another writes on the same clock.
  - A register access by the host lands on a clock edge, together with
    whatever the engines do on that edge, and is decided from the state
    before it. A flag the program sets on the edge the host clears it stays
    set.
  - A halted engine is held in reset: its outputs are released and its pc
    sits at its START. It runs from the clock after the host starts it.
"""

from . import host, isa
from .emu import Emu
from .isa import Program
from .manchester import Decoder


class Chip:
    def __init__(self, engines: int = isa.NUM_ENGINES, fifo_depth: int = host.FIFO_DEPTH):
        self.memory: list[int | None] = [None] * isa.PROG_SIZE
        self.owners = [0] * isa.NUM_BLOCKS
        self.prog_addr = 0
        self.prog_hi: int | None = None  # the high byte of an instruction, until its low byte comes
        self.engines = [Emu(Program([]), fifo_depth, memory=self.memory) for _ in range(engines)]
        self.regs = [dict.fromkeys(SETTINGS_ALL, 0) for _ in range(engines)]
        self.running = [False] * engines
        self.div = [0] * engines  # clocks into the current tick
        self.ui_in = 0
        self.uio_in = 0
        self.rxd_half: int | None = None  # ui[3] half a clock earlier, for the decoder; None: as ui_in has it
        self.link = 0
        self.decoder = Decoder()
        self.clocks = 0
        for engine in range(engines):
            self._configure(engine)

    # --- pins ------------------------------------------------------------

    @property
    def uo_out(self) -> int:
        """An output is high if any engine drives it high."""
        out = 0
        for e in self.engines:
            out |= e.uo_out
        return out

    @property
    def uio_oe(self) -> int:
        oe = 0
        for e in self.engines:
            oe |= e.uio_oe
        return oe

    @property
    def uio_out(self) -> int:
        """The level on each driven uio pin: high if any engine drives it high.
        An open-drain pin pulled low by one engine and released by the rest is low."""
        out = 0
        for e in self.engines:
            out |= e.uio_out & e.uio_oe
        return out

    def levels(self) -> int:
        """The 16 input levels as every engine reads them: ui, then uio as the chip drives it."""
        oe = self.uio_oe
        ui = self.ui_in & 0xFF
        if self.decoder.on:  # what it found takes the place of ui[2:0]
            ui = (ui & ~7) | self.decoder.outputs
        return ((((self.uio_out & oe) | (self.uio_in & ~oe)) & 0xFF) << 8) | ui

    # --- clock -----------------------------------------------------------

    def clock(self, op: tuple | None = None) -> int | None:
        """One clock edge, with at most one register access by the host on it.

        `op` is ("write", engine, register, byte) or ("read", engine, register),
        and a read returns the byte. A read of FIFO takes the byte out.
        """
        before = None
        if op is not None:
            before = self._decide(op)

        levels = self.levels()
        ticked = set()
        for i, engine in enumerate(self.engines):
            if not self.running[i]:
                engine.halt()
                continue
            if self.div[i] == self.regs[i]["clkdiv"]:
                self.div[i] = 0
                if engine.delay == 0:
                    self._check_fetch(i)
                engine.levels = levels
                engine.tick()
                ticked.add(i)
            else:
                self.div[i] += 1
        rxd = (self.ui_in >> Decoder.INPUT) & 1
        self.decoder.clock(rxd if self.rxd_half is None else self.rxd_half, rxd)
        self.clocks += 1

        if op is None:
            return None
        kind, e, reg = op[:3]
        if kind == "read":
            value, take = before
            if take:
                self.engines[e].rx_fifo.popleft()
            return value
        if reg == host.REG_FIFO:
            if before:
                self.engines[e].tx_fifo.append(op[3])
        elif reg == host.REG_FLAGS:
            engine = self.engines[e]
            engine.flags &= ~(op[3] & 0xF)
            if e in ticked:
                engine.flags |= engine.flags_set
        else:
            self._write(e, reg, op[3])
        return None

    def run(self, clocks: int) -> None:
        for _ in range(clocks):
            self.clock()

    def _decide(self, op: tuple):
        kind, e, reg = op[:3]
        if kind == "read":
            value = self.read_reg(e, reg)
            return value, reg == host.REG_FIFO and bool(self.engines[e].rx_fifo)
        if kind != "write":
            raise ValueError(f"unknown access {op}")
        if reg == host.REG_FIFO:
            return len(self.engines[e].tx_fifo) < self.engines[e].fifo_depth
        return None

    def _check_fetch(self, i: int) -> None:
        block = self.engines[i].pc // isa.BLOCK_SIZE
        if self.owners[block] != i:
            raise ValueError(
                f"engine {i} fetched from address {self.engines[i].pc}, in block {block}, which belongs to engine {self.owners[block]}"
            )

    # --- registers -------------------------------------------------------

    def summary(self) -> int:
        byte = 0
        for i, engine in enumerate(self.engines):
            byte |= (bool(engine.rx_fifo) << i) | (bool(engine.flags) << (4 + i))
        return byte

    def read_reg(self, engine: int, reg: int) -> int:
        """What a read of a register returns. It changes nothing; see clock() for taking a FIFO byte."""
        e, regs = self.engines[engine], self.regs[engine]
        if reg == host.REG_STATUS:
            return (self.running[engine] << 7) | (len(e.rx_fifo) << 4) | (bool(e.flags) << 3) | len(e.tx_fifo)
        if reg == host.REG_FIFO:
            return e.rx_fifo[0] if e.rx_fifo else 0
        if reg == host.REG_FLAGS:
            return e.flags
        if reg == host.REG_CLKDIV_L:
            return regs["clkdiv"] & 0xFF
        if reg == host.REG_CLKDIV_H:
            return regs["clkdiv"] >> 8
        if reg in SETTINGS.values():
            return regs[next(n for n, r in SETTINGS.items() if r == reg)]
        if reg == host.REG_CTRL:
            return sum(run << i for i, run in enumerate(self.running))
        if reg == host.REG_BLOCKS_LO:
            return sum(owner << (2 * i) for i, owner in enumerate(self.owners[:4]))
        if reg == host.REG_BLOCKS_HI:
            return sum(owner << (2 * i) for i, owner in enumerate(self.owners[4:]))
        if reg == host.REG_PROG_ADDR:
            return self.prog_addr
        if reg == host.REG_LINK:
            return self.link
        if reg == host.REG_DECODE:
            return int(self.decoder.on)
        if reg == host.REG_ID:
            return host.ID
        return 0

    def room(self, engine: int) -> bool:
        """The wide link's handshake in a write: the TX FIFO has room."""
        return len(self.engines[engine].tx_fifo) < self.engines[engine].fifo_depth

    def _write(self, engine: int, reg: int, byte: int) -> None:
        """A register write, other than to FIFO and FLAGS (see clock())."""
        regs = self.regs[engine]
        if reg == host.REG_CLKDIV_L or reg == host.REG_CLKDIV_H or reg in SETTINGS.values():
            if self.running[engine]:
                return
            if reg == host.REG_CLKDIV_L:
                regs["clkdiv"] = (regs["clkdiv"] & 0xFF00) | byte
            elif reg == host.REG_CLKDIV_H:
                regs["clkdiv"] = (regs["clkdiv"] & 0x00FF) | (byte << 8)
            else:
                name = next(n for n, r in SETTINGS.items() if r == reg)
                regs[name] = byte & SETTING_MASKS.get(name, 0xFF)
            self._configure(engine)
        elif reg == host.REG_CTRL:
            for i in range(len(self.engines)):
                if (byte >> (4 + i)) & 1:
                    run = bool((byte >> i) & 1)
                    if run and not self.running[i]:
                        # Held in reset until now, so it starts at its START
                        # (on the chip, the reset has had a clock since START was written).
                        self.engines[i].halt()
                        self.div[i] = 0
                    self.running[i] = run
        elif reg == host.REG_CLEAR:
            for i, e in enumerate(self.engines):
                if (byte >> i) & 1:
                    e.tx_fifo.clear()
                    e.rx_fifo.clear()
                    e.flags = 0
        elif reg in (host.REG_BLOCKS_LO, host.REG_BLOCKS_HI):
            first = 0 if reg == host.REG_BLOCKS_LO else 4
            for i in range(4):
                self.owners[first + i] = ((byte >> (2 * i)) & 3) % len(self.engines)
        elif reg == host.REG_LINK:
            self.link = byte & host.LINK_WIDE
        elif reg == host.REG_DECODE:
            self.decoder.on = bool(byte & 1)
        elif reg == host.REG_PROG_ADDR:
            self.prog_addr = byte
        elif reg == host.REG_PROG_DATA:
            if self.prog_hi is None:
                self.prog_hi = byte
                return
            word, self.prog_hi = (self.prog_hi << 8) | byte, None
            if not self.running[self.owners[self.prog_addr // isa.BLOCK_SIZE]]:
                self.memory[self.prog_addr] = word
                self.prog_addr = (self.prog_addr + 1) % isa.PROG_SIZE

    def _configure(self, engine: int) -> None:
        """Hand an engine's setting registers to its emulator."""
        regs, e = self.regs[engine], self.engines[engine]
        crc32 = bool(regs["pincfg"] & host.PINCFG_CRC32)
        e.prog = Program(
            [],
            clkdiv=regs["clkdiv"] + 1,
            msb_first=bool(regs["pincfg"] & 0x10),
            opendrain=regs["opendrain"],
            side_pin=regs["pincfg"] & 0xF,
            escape_pin=regs["esc_pin"],
            escape_addr=regs["esc_addr"],
            timeout=regs["timeout"] or isa.MAX_TIMEOUT,
            crc_poly=isa.CRC32_POLY if crc32 else regs["crc_poly_l"] | (regs["crc_poly_h"] << 8),
            crc_check=isa.CRC32_CHECK if crc32 else regs["crc_check_l"] | (regs["crc_check_h"] << 8),
        )
        e.start, e.last = regs["start"], regs["last"]

    def deselect(self) -> None:
        """The end of an SPI transaction: a half-written instruction is dropped."""
        self.prog_hi = None

    # --- the host's view -------------------------------------------------

    def transact(self, data: bytes) -> bytes:
        """One SPI transaction, between clocks: the reply is SUMMARY, then a byte per data byte."""
        cmd = data[0]
        engine, reg = (cmd >> host.ENGINE_SHIFT) & 3, cmd & 0x1F
        if engine >= len(self.engines):
            raise ValueError(f"there is no engine {engine}")
        reply = bytearray([self.summary()])
        self.deselect()
        for byte in data[1:]:
            if cmd & host.READ:
                reply.append(self.read_reg(engine, reg))
                if reg == host.REG_FIFO and self.engines[engine].rx_fifo:
                    self.engines[engine].rx_fifo.popleft()
            else:
                reply.append(0)
                if reg == host.REG_FIFO:
                    if len(self.engines[engine].tx_fifo) < self.engines[engine].fifo_depth:
                        self.engines[engine].tx_fifo.append(byte)
                elif reg == host.REG_FLAGS:
                    self.engines[engine].flags &= ~(byte & 0xF)
                else:
                    self._write(engine, reg, byte)
            if not host.stays_put(reg):
                reg = (reg + 1) % 32
        self.deselect()
        return bytes(reply)

    def status(self, engine: int) -> host.Status:
        return host.parse_status(self.read_reg(engine, host.REG_STATUS))


# Engine setting registers, other than CLKDIV, by name
SETTINGS = {
    "pincfg": host.REG_PINCFG,
    "opendrain": host.REG_OPENDRAIN,
    "esc_pin": host.REG_ESC_PIN,
    "esc_addr": host.REG_ESC_ADDR,
    "start": host.REG_START,
    "last": host.REG_LAST,
    "crc_poly_l": host.REG_CRC_POLY_L,
    "crc_poly_h": host.REG_CRC_POLY_H,
    "crc_check_l": host.REG_CRC_CHECK_L,
    "crc_check_h": host.REG_CRC_CHECK_H,
    "timeout": host.REG_TIMEOUT,
}
SETTINGS_ALL = ["clkdiv", *SETTINGS]
SETTING_MASKS = {"pincfg": 0x3F, "esc_pin": 0x0F}
