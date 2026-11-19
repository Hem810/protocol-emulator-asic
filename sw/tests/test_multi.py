"""Firmware on several engines at once, in the chip model.

The programs are the ones tested one at a time elsewhere. Here they share the
chip: four protocols run side by side, and two pairs of programs talk to each
other through the chip's own pins with nothing else attached but pull-ups.
"""

from pathlib import Path

import pytest

import test_i2c_target as i2c
from bus_models import USB_DEVICE_DESCRIPTOR, SpiTarget, UsbDevice, Ws2812Chain
from pemu import host, usb
from pemu.asm import assemble
from pemu.chip import Chip
from test_i2c import check_timing
from test_spi import mode_defines as controller_mode
from test_spi_target import mode_defines as target_mode

PROGRAMS = Path(__file__).resolve().parent.parent / "programs"
CLOCK_US = 0.02  # 50 MHz


def firmware(name: str, defines: dict | None = None):
    return assemble((PROGRAMS / name).read_text(), defines)


def pad(chip: Chip, bit: int, pull: int) -> int:
    """The level on uio[bit] outside the chip; `pull` when nothing drives it."""
    if (chip.uio_oe >> bit) & 1:
        return (chip.uio_out >> bit) & 1
    return pull


class Board:
    """The chip model, things attached to its pins, and a host that keeps every engine's FIFOs moving."""

    def __init__(self, service_every: int = 32):
        self.chip = Chip()
        self.layout = host.Layout()
        self.devices = []  # each is called with the chip after every clock
        self.outbox = [bytearray() for _ in self.chip.engines]
        self.inbox = [bytearray() for _ in self.chip.engines]
        self.service_every = service_every

    def load(self, engine: int, prog) -> None:
        for transaction in self.layout.load(engine, prog):
            self.chip.transact(transaction)

    def start(self, *engines: int) -> None:
        self.chip.transact(host.write(host.REG_CTRL, host.ctrl(start=engines)))

    def send(self, engine: int, data: bytes) -> None:
        self.outbox[engine] += data

    def service(self) -> None:
        for engine, (outbox, inbox) in enumerate(zip(self.outbox, self.inbox)):
            status = host.parse_status(self.chip.transact(host.read(host.REG_STATUS, 1, engine))[1])
            if outbox and status.tx_room:
                chunk = bytes(outbox[: status.tx_room])
                del outbox[: len(chunk)]
                self.chip.transact(host.write(host.REG_FIFO, chunk, engine))
            if status.rx_level:
                inbox += self.chip.transact(host.read(host.REG_FIFO, status.rx_level, engine))[1:]

    def run(self, clocks: int) -> None:
        for _ in range(clocks):
            self.chip.clock()
            for device in self.devices:
                device(self.chip)
            if self.chip.clocks % self.service_every == 0:
                self.service()

    def run_until(self, done, limit: int, step: int = 1000) -> None:
        for _ in range(limit // step):
            if done():
                return
            self.run(step)
        assert done(), "gave up waiting"


class UartMonitor:
    """Decodes 8N1 bytes from a line sampled once per clock."""

    def __init__(self, clocks_per_bit: int):
        self.clocks_per_bit = clocks_per_bit
        self.data = bytearray()
        self._prev = 0  # the line is low until the transmitter starts
        self._clocks: int | None = None
        self._bits: list[int] = []

    def step(self, level: int) -> None:
        if self._clocks is None:
            if self._prev and not level:
                self._clocks, self._bits = 0, []
        else:
            self._clocks += 1
            since_middle = self._clocks - self.clocks_per_bit // 2
            if since_middle % self.clocks_per_bit == 0:
                self._bits.append(level)
                if len(self._bits) == 10:
                    assert self._bits[0] == 0 and self._bits[9] == 1, f"bad frame {self._bits}"
                    self.data.append(sum(bit << i for i, bit in enumerate(self._bits[1:9])))
                    self._clocks = None
        self._prev = level


# --- four protocols at once -------------------------------------------------


def test_four_protocols_side_by_side():
    board = Board()
    uart_tx, uart_rx = firmware("uart_tx.s"), firmware("uart_rx.s")  # uo4 and ui3
    spi = firmware("spi_controller.s")  # uio0-3
    leds = firmware("ws2812.s")  # uo0

    target = SpiTarget(b"\xa0\xa1\xa2")
    chain = Ws2812Chain(2, tick_ns=20)
    monitor = UartMonitor(8 * uart_tx.clkdiv)

    def wiring(chip: Chip) -> None:
        tx = (chip.uo_out >> 4) & 1
        chip.ui_in = tx << 3  # UART TX looped back to UART RX
        monitor.step(tx)
        target.step(pad(chip, 0, 1), pad(chip, 3, 0), pad(chip, 1, 0))
        chip.uio_in = target.miso << 2
        chain.step(chip.uo_out & 1)

    board.devices.append(wiring)
    for engine, prog in enumerate((uart_tx, uart_rx, spi, leds)):
        board.load(engine, prog)
    assert board.layout.owners() == [0, 1, 2, 3, 0, 0, 0, 0]

    board.start(0, 2, 3)
    board.run(2000)  # the receiver must see the line idle before it starts
    board.start(1)

    colours = [(0xFF, 0x00, 0x80), (0x01, 0xFE, 0x55)]
    board.send(0, b"Hi!")
    board.send(2, b"\x02\x9f\x00\x01")
    board.send(3, bytes(c for colour in colours for c in colour))
    board.run_until(lambda: len(board.inbox[1]) == 3 and len(board.inbox[2]) == 3, 40_000)
    board.run(3000)  # the LEDs latch after 50 us low

    assert bytes(board.inbox[1]) == b"Hi!", "UART RX on engine 1 heard UART TX on engine 0"
    assert bytes(monitor.data) == b"Hi!"
    assert bytes(board.inbox[2]) == b"\xa0\xa1\xa2"
    assert target.transactions == [b"\x9f\x00\x01"]
    assert chain.colours == colours


def usb_link(board: Board, engine: int):
    """exchange(commands) for pemu.usb, through the host interface: send them, and once the
    program is back waiting for a command, the bytes it received and the flags it raised."""
    emu = board.chip.engines[engine]
    origin = board.layout.programs[engine].origin

    def exchange(commands: bytes) -> tuple[bytes, int]:
        start = len(board.inbox[engine])
        board.send(engine, commands)
        board.run_until(lambda: not board.outbox[engine] and not emu.tx_fifo and emu.pc == origin
                        and not emu.delay, 1_000_000, step=32)
        board.run(4 * 32 * 2)  # four bit times, then the last bytes
        flags = board.chip.transact(host.read(host.REG_FLAGS, 1, engine))[1]
        board.chip.transact(host.write(host.REG_FLAGS, [flags], engine))
        return bytes(board.inbox[engine][start:]), flags

    return exchange


def test_usb_beside_three_other_protocols():
    # USB takes five blocks of program memory; UART out and back and the LEDs fill the rest.
    board = Board()
    usb_host, uart_tx, uart_rx, leds = (firmware(name) for name in ("usb_host.s", "uart_tx.s", "uart_rx.s", "ws2812.s"))
    device = UsbDevice(tick_ns=20, bit_ns=32 * 20, rate=1.01, jitter_ns=40)  # 16 ticks of 2 clocks
    chain = Ws2812Chain(1, tick_ns=20)

    def wiring(chip: Chip) -> None:
        drive = [(chip.uio_out >> bit) & 1 if (chip.uio_oe >> bit) & 1 else None for bit in (0, 1)]
        device.step(*drive)
        dp, dm = device.lines()
        chip.uio_in = dp | (dm << 1)
        chip.ui_in = ((chip.uo_out >> 4) & 1) << 3  # UART TX looped back to UART RX
        chain.step(chip.uo_out & 1)

    board.devices.append(wiring)
    for engine, prog in enumerate((usb_host, uart_tx, uart_rx, leds)):
        board.load(engine, prog)
    assert sorted(board.layout.owners()) == [0, 0, 0, 0, 0, 1, 2, 3], "every block in use"
    board.start(0, 1, 3)
    board.run(2000)  # the receiver must see the line idle before it starts
    board.start(2)
    board.send(1, b"USB!")
    board.send(3, b"\x10\x20\x30")

    host_ = usb.blocking(usb_link(board, 0))
    host_.bus_reset()
    assert host_.get_descriptor(0, usb.DESC_DEVICE, 18) == USB_DEVICE_DESCRIPTOR
    host_.set_address(0, 7)
    assert device.address == 7 and device.missed_handshakes == 0
    board.run_until(lambda: len(board.inbox[2]) == 4, 100_000)
    board.run(3000)  # the LEDs latch after 50 us low
    assert bytes(board.inbox[2]) == b"USB!"
    assert chain.colours == [(0x10, 0x20, 0x30)]


def test_one_program_on_two_engines_at_two_speeds():
    board = Board()
    fast, slow = firmware("uart_tx.s"), firmware("uart_tx.s", {"TX": "uo5"})
    fast.clkdiv //= 2
    monitors = {4: UartMonitor(8 * fast.clkdiv), 5: UartMonitor(8 * slow.clkdiv)}
    board.devices.append(lambda chip: [m.step((chip.uo_out >> pin) & 1) for pin, m in monitors.items()])
    board.load(0, fast)
    board.load(1, slow)
    board.start(0, 1)
    board.send(0, b"fast")
    board.send(1, b"slow")
    board.run_until(lambda: len(monitors[5].data) == 4, 40_000)
    assert (bytes(monitors[4].data), bytes(monitors[5].data)) == (b"fast", b"slow")


# --- the chip talking to itself -----------------------------------------------


def test_i2c_controller_and_target_on_one_chip():
    board = Board()
    trace = []

    def bus(chip: Chip) -> None:
        driven_high = chip.uio_oe & chip.uio_out & 0b1100
        assert not driven_high, "nothing on an I2C bus may drive a line high"
        trace.append((pad(chip, 2, 1), pad(chip, 3, 1)))

    board.chip.uio_in = 0xFF  # pull-ups
    board.devices.append(bus)
    board.load(0, firmware("i2c_controller.s"))
    board.load(1, firmware("i2c_target.s"))  # the same pins, SCL uio2 and SDA uio3
    board.start(0, 1)

    board.send(1, b"\xc3\x3c")  # what the target answers a read with
    frames = i2c.write(i2c.WRITE, b"\x20\x55", stop=False) + i2c.read(2)
    board.send(0, b"".join(bytes([flags, data]) for data, flags in frames))
    board.run_until(lambda: len(board.inbox[0]) == 2 * len(frames), 400_000)
    board.run(5000)  # the STOP

    replies = board.inbox[0]
    assert bytes(replies[0::2]) == bytes([i2c.WRITE, 0x20, 0x55, i2c.READ, 0xC3, 0x3C])
    assert [byte & 1 for byte in replies[1::2]] == [0, 0, 0, 0, 0, 1], "ACK levels the controller saw"
    assert bytes(board.inbox[1]) == b"\x20\x55", "what the target received"
    assert trace[-1] == (1, 1), "the bus ends idle"
    check_timing(trace, CLOCK_US, "standard")


@pytest.mark.parametrize("mode", range(4))
def test_spi_controller_and_target_on_one_chip(mode):
    board = Board()
    board.chip.uio_in = 1 | ((mode >> 1) << 3)  # pull-up on CS; SCK held at its idle level until driven
    board.load(0, firmware("spi_controller.s", controller_mode(mode)))
    board.load(1, firmware("spi_target.s", target_mode(mode)))  # the same pins, uio0-3
    board.start(0, 1)

    board.send(1, b"\x5a\xc3")  # the target's answers
    board.send(0, b"\x01\x9f\x42")  # a two-byte transaction
    board.run_until(lambda: len(board.inbox[0]) == 2 and len(board.inbox[1]) == 2, 40_000)
    assert bytes(board.inbox[0]) == b"\x5a\xc3"
    assert bytes(board.inbox[1]) == b"\x9f\x42"
