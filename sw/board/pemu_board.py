"""Drive the protocol emulator from the Tiny Tapeout demo board's RP2350, in MicroPython.

Copy this file and the program images you want to the board (see README.md
beside it), then at the REPL:

    import pemu_board, uart_tx              # uart_tx.py: python -m pemu.image programs/uart_tx.s
    chip = pemu_board.connect(tt)           # tt: the SDK's DemoBoard, made at boot; 50 MHz
    chip.load(0, uart_tx.IMAGE)
    chip.start(0)
    chip.send(0, b"Hello")                  # out on uo[4] at 115200 baud

The chip's host interface is SPI mode 0, MSB first, on ui[5] (CS), ui[6]
(SCK), ui[7] (MOSI) and uo[7] (MISO); its registers are described in
sw/pemu/host.py and docs/info.md. This file is that host side again, with
nothing MicroPython lacks, so it also runs on a PC (the tests in
sw/tests/test_board.py run it against the chip model).

Two ways to clock the SPI bits:
    SdkSpi(tt)    through the SDK's pin objects: slow (a few kbit/s), but
                  needs nothing else
    FastSpi()     the RP2350's GPIO registers, written directly: on the demo
                  board ui[n] is GPIO 17+n and uo[n] is GPIO 33+n. `half`
                  sets the length of each SCK phase in idle loops; each phase
                  must last at least 4 of the chip's clocks.
Either one's `transfer(data)` sends one transaction and returns the bytes
that came back, the SUMMARY byte first.
"""

try:
    import micropython
except ImportError:  # on a PC
    micropython = None

# --- the register map (sw/pemu/host.py) ------------------------------------

STATUS, FIFO, FLAGS, CLKDIV_L, CLKDIV_H, PINCFG, OPENDRAIN, ESC_PIN, ESC_ADDR, START, LAST = range(11)
CTRL, CLEAR, BLOCKS_LO, BLOCKS_HI, PROG_ADDR, PROG_DATA = range(16, 22)
ID_REG = 31
ID = 0x53
READ = 0x80
ENGINES = 4
BLOCK_SIZE = 32
BLOCKS = 8
FIFO_DEPTH = 4

# Pins, as bits of ui_in / uo_out
CS_BIT, SCK_BIT, MOSI_BIT = 5, 6, 7
MISO_BIT = 7


class PemuError(Exception):
    pass


def _stays_put(reg):
    return reg == FIFO or reg >= PROG_DATA


def relocate(words, shift):
    """The words with every jump target moved by `shift` (a JMP has opcode 0 in bits 15:13)."""
    moved = []
    for word in words:
        if word >> 13 == 0:
            target = (word & 0xFF) + shift
            if not 0 <= target < 256:
                raise PemuError("a jump target moves off the end of program memory")
            word = (word & 0xFF00) | target
        moved.append(word)
    return moved


# --- clocking the bits --------------------------------------------------------


class SdkSpi:
    """SPI through the Tiny Tapeout SDK's pins: works anywhere the SDK does, slowly."""

    def __init__(self, tt):
        self.tt = tt
        tt.ui_in[CS_BIT] = 1
        tt.ui_in[SCK_BIT] = 0

    def transfer(self, data):
        tt = self.tt
        reply = bytearray(len(data))
        tt.ui_in[CS_BIT] = 0
        for i, byte in enumerate(data):
            value = 0
            for bit in range(7, -1, -1):
                tt.ui_in[MOSI_BIT] = (byte >> bit) & 1
                value = (value << 1) | (1 if tt.uo_out[MISO_BIT] else 0)
                tt.ui_in[SCK_BIT] = 1
                tt.ui_in[SCK_BIT] = 0
            reply[i] = value
        tt.ui_in[CS_BIT] = 1
        return bytes(reply)


if micropython is not None:

    @micropython.viper
    def _transfer_rp2350(buf: ptr8, n: int, half: int):
        # RP2350 SIO registers: GPIO_OUT_SET, GPIO_OUT_CLR, GPIO_IN for GPIOs 32-47
        out_set = ptr32(0xD0000018)
        out_clr = ptr32(0xD0000020)
        in_hi = ptr32(0xD0000008)
        cs = 1 << 22  # ui[5]
        sck = 1 << 23  # ui[6]
        mosi = 1 << 24  # ui[7]
        out_clr[0] = cs
        i = 0
        while i < n:
            byte = buf[i]
            value = 0
            bit = 7
            while bit >= 0:
                if (byte >> bit) & 1:
                    out_set[0] = mosi
                else:
                    out_clr[0] = mosi
                d = half
                while d > 0:
                    d -= 1
                value = (value << 1) | ((in_hi[0] >> 8) & 1)  # uo[7] is GPIO 40
                out_set[0] = sck
                d = half
                while d > 0:
                    d -= 1
                out_clr[0] = sck
                bit -= 1
            buf[i] = value
            i += 1
        d = half
        while d > 0:
            d -= 1
        out_set[0] = cs


class FastSpi:
    """SPI through the RP2350's GPIO registers (demo board pin mapping): a few hundred kbit/s."""

    def __init__(self, half=8):
        if micropython is None:
            raise PemuError("FastSpi runs on the board only")
        self.half = half

    def transfer(self, data):
        buf = bytearray(data)
        _transfer_rp2350(buf, len(buf), self.half)
        return bytes(buf)


# --- the chip -----------------------------------------------------------------


class Pemu:
    """The chip, as its host sees it, over any object with transfer(data) -> reply."""

    def __init__(self, spi):
        self.spi = spi
        self.programs = {}  # engine -> (first block, number of blocks)

    # registers

    def write(self, reg, data, engine=0):
        self.spi.transfer(bytes([(engine << 5) | reg]) + bytes(data))

    def read(self, reg, count=1, engine=0):
        return self.spi.transfer(bytes([READ | (engine << 5) | reg]) + bytes(count))[1:]

    def id(self):
        return self.read(ID_REG)[0]

    def summary(self):
        """(engines with bytes for the host, engines that have set a flag), as bit masks."""
        byte = self.spi.transfer(bytes([READ | ID_REG]))[0]
        return byte & 0xF, byte >> 4

    def status(self, engine):
        """(running, RX FIFO level, a flag is set, TX FIFO level)."""
        byte = self.read(STATUS, 1, engine)[0]
        return bool(byte >> 7), (byte >> 4) & 7, bool(byte & 8), byte & 7

    def flags(self, engine):
        return self.read(FLAGS, 1, engine)[0] & 0xF

    def clear_flags(self, engine, mask=0xF):
        self.write(FLAGS, [mask], engine)

    def running(self):
        return self.read(CTRL)[0] & 0xF

    def start(self, *engines):
        on = _mask(engines)
        self.write(CTRL, [(on << 4) | on])

    def stop(self, *engines):
        self.write(CTRL, [_mask(engines) << 4])

    # programs

    def load(self, engine, image):
        """Halt `engine`, empty its FIFOs and flags, and load a program image on it, in free blocks."""
        _mask([engine])
        words = list(image["words"])
        size = -(-len(words) // BLOCK_SIZE)
        used = set()
        for other, (first, count) in self.programs.items():
            if other != engine:
                used.update(range(first, first + count))
        for first in range(BLOCKS - size + 1):
            if not used.intersection(range(first, first + size)):
                break
        else:
            raise PemuError("no room for %d instructions" % len(words))
        self.programs[engine] = (first, size)
        origin = first * BLOCK_SIZE
        words = relocate(words, origin)

        self.stop(engine)
        self.write(CLEAR, [1 << engine])
        owners = 0
        for other, (block, count) in self.programs.items():
            for b in range(block, block + count):
                owners |= other << (2 * b)
        self.write(BLOCKS_LO, [owners & 0xFF, owners >> 8])
        data = bytearray([origin])
        for word in words:
            data += bytes([word >> 8, word & 0xFF])
        self.write(PROG_ADDR, data)  # PROG_DATA follows PROG_ADDR, then stays put
        div = image["clkdiv"] - 1
        side = image.get("side_pin") or 0
        crc_poly, crc_check = image.get("crc_poly", 0), image.get("crc_check", 0)
        self.write(CLKDIV_L, [
            div & 0xFF, div >> 8,
            (0x10 if image.get("msb_first") else 0) | side,
            image.get("opendrain", 0),
            image.get("escape_pin") or 0,
            image.get("escape_addr", 0) + origin,
            origin,
            origin + len(words) - 1,
            crc_poly & 0xFF, crc_poly >> 8,
            crc_check & 0xFF, crc_check >> 8,
            image.get("timeout", 256) & 0xFF,
        ], engine)

    # FIFOs

    def send(self, engine, data, timeout_ms=1000):
        """Queue bytes for a program, as fast as its TX FIFO takes them."""
        data = bytes(data)
        deadline = _ticks() + timeout_ms
        while data:
            room = FIFO_DEPTH - self.status(engine)[3]
            if room:
                self.write(FIFO, data[:room], engine)
                data = data[room:]
            elif _ticks() > deadline:
                raise PemuError("engine %d took no bytes for %d ms" % (engine, timeout_ms))

    def receive(self, engine, count=None, timeout_ms=1000):
        """Bytes a program has pushed: what is there now, or wait for `count` of them."""
        got = bytearray()
        deadline = _ticks() + timeout_ms
        while True:
            level = self.status(engine)[1]
            if count is not None:
                level = min(level, count - len(got))
            if level:
                got += self.read(FIFO, level, engine)
            if count is None or len(got) >= count:
                return bytes(got)
            if _ticks() > deadline:
                raise PemuError("engine %d gave %d of %d bytes" % (engine, len(got), count))

    def exchange(self, engine, data, count, timeout_ms=1000):
        """Send bytes to a program and collect `count` bytes back, keeping both FIFOs moving."""
        data, got = bytes(data), bytearray()
        deadline = _ticks() + timeout_ms
        while data or len(got) < count:
            running, rx, _, tx = self.status(engine)
            if data and tx < FIFO_DEPTH:
                room = FIFO_DEPTH - tx
                self.write(FIFO, data[:room], engine)
                data = data[room:]
            rx = min(rx, count - len(got))
            if rx:
                got += self.read(FIFO, rx, engine)
            if _ticks() > deadline:
                raise PemuError("engine %d: %d bytes unsent, %d of %d received" % (engine, len(data), len(got), count))
        return bytes(got)


def _mask(engines):
    bits = 0
    for engine in engines:
        if not 0 <= engine < ENGINES:
            raise PemuError("there is no engine %d" % engine)
        bits |= 1 << engine
    return bits


try:
    from time import ticks_ms as _ticks
except ImportError:  # a PC
    from time import monotonic

    def _ticks():
        return int(monotonic() * 1000)


def connect(tt, clock_hz=50000000, fast=True, half=8):
    """Select this design on the demo board, clock it, reset it and check that it answers.

    The programs' clock dividers assume 50 MHz, except the USB host, which needs exactly 48 MHz.
    """
    try:
        from ttboard.mode import RPMode

        tt.mode = RPMode.ASIC_RP_CONTROL  # the RP2350 drives the chip's inputs
    except ImportError:  # not on the board
        pass
    tt.shuttle.tt_um_hem810_protocol_emulator.enable()
    tt.ui_in.value = 1 << CS_BIT  # CS idles high
    tt.clock_project_PWM(int(clock_hz))
    tt.reset_project(True)
    tt.reset_project(False)
    chip = Pemu(FastSpi(half) if fast else SdkSpi(tt))
    found = chip.id()
    if found != ID:
        raise PemuError("the chip answered %#04x, not %#04x: is the design selected and clocked?" % (found, ID))
    return chip
