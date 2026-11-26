"""The I2C target firmware, driven by the I2C controller firmware.

Two emulators share one open-drain bus and are stepped clock by clock, each at
its own clock divider. The controller was tested against an independent device
model in test_i2c.py, so here it is the reference.
"""

from pathlib import Path

from bus_models import PulledUp, set_uio_in, uio_drive
from pemu.asm import assemble
from pemu.emu import Emu
from test_i2c import ACK, NACK, RISE_US, START, STOP, check_timing

PROGRAMS = Path(__file__).resolve().parent.parent / "programs"
SCL, SDA = 2, 3  # uio bits in both programs
CLOCK_US = 0.02  # 50 MHz

ADDR = 0x50  # as in i2c_target.s
WRITE, READ = ADDR << 1, (ADDR << 1) | 1
RELEASE = NACK  # the controller leaves the ACK slot to the target
WAITING_FOR_START = 1  # the target's `wait 0, SDA`, where it sits while the bus is idle


class Link:
    def __init__(self, rise_us: float = 0.0):
        self.controller = Emu(assemble((PROGRAMS / "i2c_controller.s").read_text()))
        self.target = Emu(assemble((PROGRAMS / "i2c_target.s").read_text()))
        self.scl = self.sda = 1
        self.clock = 0
        self.trace: list[tuple[int, int]] = []  # (scl, sda) after every clock
        self.replies = bytearray()  # what the controller reported to its host
        self.received = bytearray()  # what the target passed to its host
        self.target_host_reads = True
        self.target_inputs: list[tuple[int, int]] = []  # (scl, sda) the target saw on each of its ticks
        self.lines = [PulledUp(round(rise_us / CLOCK_US)) for _ in (SCL, SDA)]

    def step(self) -> None:
        """One clock. An engine ticks on the last clock of its tick, and all see the bus as it was."""
        due = [emu for emu in (self.controller, self.target) if (self.clock + 1) % emu.prog.clkdiv == 0]
        for emu in due:
            set_uio_in(emu, SCL, self.scl)
            set_uio_in(emu, SDA, self.sda)
        if self.target in due:
            self.target_inputs.append((self.scl, self.sda))
        for emu in due:
            emu.tick()

        levels = []
        for bit in (SCL, SDA):
            drives = [uio_drive(emu, bit) for emu in (self.controller, self.target)]
            assert 1 not in drives, "nothing on an I2C bus may drive a line high"
            levels.append(self.lines[len(levels)].level(0 in drives))
            self.lines[len(levels) - 1].commit(0 in drives)
        self.scl, self.sda = levels
        self.trace.append((self.scl, self.sda))
        self.clock += 1

        self.replies += self.controller.host_read()
        if self.target_host_reads:
            self.received += self.target.host_read()

    def run(self, clocks: int) -> None:
        for _ in range(clocks):
            self.step()

    def transfer(self, frames: list[tuple[int, int]]) -> list[tuple[int, int]]:
        """Have the controller send (byte, flags) frames; return (byte seen, ACK level) for each."""
        self.replies.clear()
        for data, flags in frames:
            self.controller.host_write(bytes([flags, data]))
        for _ in range(20000 * len(frames)):
            if len(self.replies) == 2 * len(frames):
                break
            self.step()
        else:
            raise AssertionError(f"only {len(self.replies)} of {2 * len(frames)} bytes came back")
        self.run(2000)  # let a STOP finish
        return [(self.replies[2 * i], self.replies[2 * i + 1] & 1) for i in range(len(frames))]


def write(address_byte: int, data: bytes, stop: bool = True) -> list[tuple[int, int]]:
    frames = [(address_byte, START | RELEASE)] + [(byte, RELEASE) for byte in data]
    if stop:
        byte, flags = frames[-1]
        frames[-1] = (byte, flags | STOP)
    return frames


def test_write_is_acknowledged_and_received():
    link = Link()
    data = bytes([0x10, 0xDE, 0xAD, 0x00, 0xFF])
    result = link.transfer(write(WRITE, data))

    assert [ack for _, ack in result] == [0] * 6, "address and every byte acknowledged"
    assert bytes(link.received) == data
    assert (link.scl, link.sda) == (1, 1), "bus must end idle"
    assert link.target.pc == WAITING_FOR_START


def test_other_address_is_ignored():
    link = Link()
    for address in (0x51, 0x28, 0x00, 0x7F):
        result = link.transfer(write(address << 1, b"\x99"))
        assert [ack for _, ack in result] == [1, 1], f"address {address:#x} must not be acknowledged"
    assert bytes(link.received) == b""

    # ...and the target still answers when it is addressed afterwards.
    assert [ack for _, ack in link.transfer(write(WRITE, b"\x42"))] == [0, 0]
    assert bytes(link.received) == b"\x42"


def read(count: int, stop: bool = True) -> list[tuple[int, int]]:
    """The controller reads `count` bytes: it ACKs all but the last."""
    frames = [(READ, START | RELEASE)] + [(0xFF, ACK)] * (count - 1) + [(0xFF, NACK)]
    if stop:
        frames[-1] = (0xFF, NACK | STOP)
    return frames


def test_read_returns_the_bytes_the_host_queued():
    link = Link()
    data = bytes([0x11, 0xA5, 0x00, 0xFF])
    link.target.host_write(data)
    result = link.transfer(read(len(data)))

    assert result[0] == (READ, 0), "address acknowledged"
    assert bytes(byte for byte, _ in result[1:]) == data
    assert not link.target.tx_fifo
    assert link.target.pc == WAITING_FOR_START
    assert (link.scl, link.sda) == (1, 1)


def test_write_then_read_with_a_repeated_start():
    link = Link()
    link.target.host_write(b"\xc3\x3c")
    result = link.transfer(write(WRITE, b"\x20", stop=False) + read(2))

    assert [ack for _, ack in result[:3]] == [0, 0, 0]
    assert bytes(link.received) == b"\x20"
    assert bytes(byte for byte, _ in result[3:]) == b"\xc3\x3c"
    assert link.target.pc == WAITING_FOR_START


def test_read_waits_for_a_slow_host():
    link = Link()
    for byte, flags in read(2):
        link.controller.host_write(bytes([flags, byte]))
    link.run(60000)  # the controller has asked; the host has given the target nothing yet
    assert link.scl == 0 and uio_drive(link.target, SCL) == 0, "the target is holding the clock"

    link.target.host_write(b"\x77\x88")
    link.run(60000)
    assert bytes(link.replies[2::2]) == b"\x77\x88"
    assert (link.scl, link.sda) == (1, 1)
    check_timing(link.trace, CLOCK_US, "standard")


def test_repeated_start():
    link = Link()
    frames = write(WRITE, b"\x01\x02", stop=False) + write(WRITE, b"\x03")
    result = link.transfer(frames)

    assert [ack for _, ack in result] == [0] * 5
    assert bytes(link.received) == b"\x01\x02\x03"
    assert link.target.pc == WAITING_FOR_START


def test_back_to_back_transactions():
    link = Link()
    for byte in (0x11, 0x22, 0x33):
        assert [ack for _, ack in link.transfer(write(WRITE, bytes([byte])))] == [0, 0]
    assert bytes(link.received) == b"\x11\x22\x33"


def test_slow_host_stretches_the_clock_and_loses_nothing():
    link = Link()
    link.target_host_reads = False
    data = bytes(range(0x30, 0x36))  # six bytes; the FIFO holds four
    for byte, flags in write(WRITE, data):
        link.controller.host_write(bytes([flags, byte]))

    link.run(120000)
    assert len(link.target.rx_fifo) == 4, "the FIFO is full"
    assert link.scl == 0, "the target is holding the clock"
    assert uio_drive(link.target, SCL) == 0

    link.target_host_reads = True
    link.run(60000)
    assert bytes(link.received) == data
    assert [byte & 1 for byte in link.replies[1::2]] == [0] * 7, "address and every byte acknowledged"
    assert (link.scl, link.sda) == (1, 1)
    check_timing(link.trace, CLOCK_US, "standard")  # the target was the one letting the clock go


def test_bus_timing_with_the_target_on_it():
    link = Link()
    link.target.host_write(b"\x00\xff\xa5")
    link.transfer(write(WRITE, b"\x00\xff\x55", stop=False) + write(0x51 << 1, b"\x01") + write(WRITE, b"\xaa"))
    link.transfer(read(3))
    check_timing(link.trace, CLOCK_US, "standard")


def test_with_the_slowest_rise_the_standard_allows():
    link = Link(rise_us=RISE_US["standard"])
    link.target.host_write(b"\xc3\x3c")
    result = link.transfer(write(WRITE, b"\x20", stop=False) + read(2))
    assert [ack for _, ack in result[:3]] == [0, 0, 0]
    assert bytes(link.received) == b"\x20"
    assert bytes(byte for byte, _ in result[3:]) == b"\xc3\x3c"
    assert link.target.pc == WAITING_FOR_START
    check_timing(link.trace, CLOCK_US, "standard")
