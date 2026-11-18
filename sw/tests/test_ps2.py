from pathlib import Path

import pytest

from bus_models import Ps2Device, set_uio_in, uio_drive
from pemu.asm import assemble
from pemu.emu import Emu

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "ps2_host.s").read_text()
CLK, DATA = 0, 1  # uio bits, as in ps2_host.s
TICK_US = 1.0


class Bench:
    def __init__(self, device: Ps2Device):
        self.emu = Emu(assemble(SOURCE))
        self.device = device
        self.received = bytearray()

    def run(self, us: float, read: bool = True) -> None:
        for _ in range(int(us / TICK_US)):
            clk, data = self.device.lines()
            set_uio_in(self.emu, CLK, clk)
            set_uio_in(self.emu, DATA, data)
            self.emu.tick()
            self.device.step(uio_drive(self.emu, CLK) == 0, uio_drive(self.emu, DATA) == 0)
            if read:
                self.received += self.emu.host_read()


SCAN_CODES = bytes([0x1C, 0xF0, 0x1C, 0x12, 0x00, 0xFF, 0x80, 0x55])  # 'A' pressed and released, ...


@pytest.mark.parametrize("half_us", [30, 40, 50])
def test_receive_from_the_device(half_us):
    device = Ps2Device(TICK_US, half_us, send=SCAN_CODES)
    bench = Bench(device)
    bench.run(len(SCAN_CODES) * 1200)
    assert bytes(bench.received) == SCAN_CODES
    assert bench.emu.flags == 0


@pytest.mark.parametrize("fault", ["bad_parity", "bad_stop"])
def test_a_bad_frame_is_dropped_and_flagged(fault):
    device = Ps2Device(TICK_US, send=b"\x11\x22\x33", **{fault: [1]})
    bench = Bench(device)
    bench.run(4000)
    assert bytes(bench.received) == b"\x11\x33"
    assert bench.emu.flags == 0b01


@pytest.mark.parametrize("half_us", [30, 50])
def test_send_commands(half_us):
    device = Ps2Device(TICK_US, half_us)
    bench = Bench(device)
    bench.emu.host_write(b"\xed\x02\xff")  # set the LEDs, then reset
    bench.run(12000)
    assert device.received == [0xED, 0x02, 0xFF]
    assert bytes(bench.received) == b"\xfa\xfa\xfa\xaa"
    assert bench.emu.flags == 0


def test_send_every_byte_value():
    # The device checks the parity the chip works out, for every value.
    device = Ps2Device(TICK_US, 30, replies=lambda byte: [])
    bench = Bench(device)
    bench.emu.host_write(bytes(range(256)))
    bench.run(256 * 1100)
    assert device.received == list(range(256))


def test_slow_host_loses_nothing():
    data = bytes(range(0x40, 0x4C))  # three FIFOs' worth
    device = Ps2Device(TICK_US, send=data)
    bench = Bench(device)
    bench.run(len(data) * 1200, read=False)  # nobody reads: the FIFO fills and the clock is held
    assert len(bench.emu.rx_fifo) == 4
    assert len(device.sent) < len(data)
    bench.run(len(data) * 1200)
    assert bytes(bench.received) == data
    assert device.aborts == 0, "the hold comes after a frame, never during one"


def test_command_sent_as_the_device_starts_a_frame():
    # The device sets its start bit 50 us after the bus goes idle and pulls CLK
    # low 20 us later. A command arriving in between makes the host inhibit the
    # clock first, so the device must give up its frame and send it again.
    device = Ps2Device(TICK_US, send=b"\x1c\xf0\x1c")
    bench = Bench(device)
    bench.run(55)
    assert device.data_low and not device.clk_low, "the start bit is out, its clock is not"
    bench.emu.host_write(b"\xee")  # echo
    bench.run(6000)
    assert device.aborts == 1
    assert device.received == [0xEE]
    assert bytes(bench.received) == b"\x1c\xf0\x1c\xee", "every byte arrives once, the echo after"
    assert bench.emu.flags == 0


def test_command_sent_while_the_device_is_talking_waits_for_the_frame():
    device = Ps2Device(TICK_US, send=b"\x1c")
    bench = Bench(device)
    bench.run(300)  # part-way into the frame: the host is receiving it
    bench.emu.host_write(b"\xee")
    bench.run(4000)
    assert device.aborts == 0
    assert bytes(bench.received) == b"\x1c\xee"


def test_no_acknowledge_raises_flag_1():
    device = Ps2Device(TICK_US, ack=False, replies=lambda byte: [])
    bench = Bench(device)
    bench.emu.host_write(b"\xf4")
    bench.run(3000)
    assert device.received == [0xF4]
    assert bench.emu.flags == 0b10
