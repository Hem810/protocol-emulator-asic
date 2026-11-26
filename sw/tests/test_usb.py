from pathlib import Path

import pytest

from bus_models import USB_CONFIG_DESCRIPTOR, USB_DEVICE_DESCRIPTOR, UsbDevice, set_uio_in, uio_drive
from pemu import usb
from pemu.asm import assemble
from pemu.emu import Emu

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "usb_host.s").read_text()
DP, DM = 0, 1  # uio bits, as in usb_host.s
TICK_NS = 1e9 / 48e6  # a tick per clock at 48 MHz: 32 ticks per bit


class Bench:
    """The firmware in the emulator with a device on the bus, and a host that waits for each exchange."""

    def __init__(self, device: UsbDevice, source: str = SOURCE):
        self.prog = assemble(source)
        self.emu = Emu(self.prog)
        self.device = device
        self.idle = 0  # the firmware's command loop is its first instruction
        self.ticks = 0

    def tick(self) -> bytes:
        dp, dm = self.device.lines()
        set_uio_in(self.emu, DP, dp)
        set_uio_in(self.emu, DM, dm)
        self.emu.tick()
        self.device.step(uio_drive(self.emu, DP), uio_drive(self.emu, DM))
        self.ticks += 1
        return self.emu.host_read()

    def exchange(self, commands: bytes, limit: int = 200_000) -> tuple[bytes, int]:
        """Send the commands; once the firmware is back waiting for a command, the bytes and flags it gave."""
        self.emu.host_write(commands)
        reply = bytearray()
        for _ in range(limit):
            reply += self.tick()
            if not self.emu.tx_fifo and self.emu.pc == self.idle and not self.emu.delay:
                break
        else:
            raise AssertionError("the firmware never finished the commands")
        for _ in range(64):  # four bit times, for the device to see the last EOP end
            reply += self.tick()
        flags, self.emu.flags = self.emu.flags, 0
        return bytes(reply), flags

    def host(self):
        return usb.blocking(self.exchange)


def enumerate_device(bench: Bench) -> bytes:
    host = bench.host()
    host.bus_reset()
    descriptor = host.get_descriptor(0, usb.DESC_DEVICE, 18)
    host.set_address(0, 5)
    host.set_configuration(5, 1)
    return descriptor


def test_get_the_device_descriptor():
    device = UsbDevice(TICK_NS)
    bench = Bench(device)
    host = bench.host()
    host.bus_reset()
    assert host.get_descriptor(0, usb.DESC_DEVICE, 18) == USB_DEVICE_DESCRIPTOR
    assert device.resets == 1
    assert device.missed_handshakes == 0
    assert "control done: GET_DESCRIPTOR" in device.log


def test_enumerate():
    device = UsbDevice(TICK_NS)
    bench = Bench(device)
    assert enumerate_device(bench) == USB_DEVICE_DESCRIPTOR
    assert device.address == 5 and device.configuration == 1
    assert bench.host().get_descriptor(5, usb.DESC_CONFIGURATION, 34) == USB_CONFIG_DESCRIPTOR
    assert device.missed_handshakes == 0
    # The gaps the host leaves, in bit times: the device checks the limits, this pins down the values.
    assert min(device.packet_gaps) >= 2.4
    assert all(2.5 <= gap <= 3.0 for gap in device.handshake_gaps)


@pytest.mark.parametrize("rate", [0.985, 1.0, 1.015])
@pytest.mark.parametrize("jitter_ns", [0, 48, 75])
def test_device_clock_off_and_jittery(rate, jitter_ns):
    # A low-speed device's clock may be 1.5% off, and the time from one
    # transition to the next may be off by 95 ns: 48 ns either way on each
    # transition. 75 ns gives 150 ns, about what a host must take from a
    # device behind a hub. The firmware copes with up to about 100 ns (80 with
    # the device's clock 1.5% fast).
    device = UsbDevice(TICK_NS, rate=rate, jitter_ns=jitter_ns, seed=int(rate * 1000) + jitter_ns)
    bench = Bench(device)
    host = bench.host()
    host.bus_reset()
    assert host.get_descriptor(0, usb.DESC_CONFIGURATION, 34) == USB_CONFIG_DESCRIPTOR
    assert device.missed_handshakes == 0


@pytest.mark.parametrize("response_bits", [2.0, 4.0, 7.5])  # 7.5: the latest a reply may reach the host
def test_device_answers_early_or_late(response_bits):
    device = UsbDevice(TICK_NS, response_bits=response_bits)
    bench = Bench(device)
    assert enumerate_device(bench) == USB_DEVICE_DESCRIPTOR


def test_naks_are_retried():
    device = UsbDevice(TICK_NS, naks=3)
    bench = Bench(device)
    host = bench.host()
    host.bus_reset()
    assert host.get_descriptor(0, usb.DESC_DEVICE, 18) == USB_DEVICE_DESCRIPTOR
    assert device.log.count("device NAK") == 3
    assert "ACK" not in [entry for i, entry in enumerate(device.log) if i and device.log[i - 1] == "device NAK"]


def test_interrupt_reports():
    device = UsbDevice(TICK_NS)
    bench = Bench(device)
    enumerate_device(bench)
    host = bench.host()
    assert host.interrupt_in(5, 1) is None  # nothing yet: NAK
    device.reports += [bytes([0, 0, 4, 0, 0, 0, 0, 0]), bytes(8)]  # 'a' pressed, released
    assert host.interrupt_in(5, 1) == bytes([0, 0, 4, 0, 0, 0, 0, 0])
    assert host.interrupt_in(5, 1) == bytes(8)
    assert host.interrupt_in(5, 1) is None
    assert device.missed_handshakes == 0
    assert not device.reports


def test_bit_stuffing_both_ways():
    # 0xFF bytes make long runs of 1s in both directions.
    device = UsbDevice(TICK_NS)
    device.descriptors[0x3F] = bytes([0xFF] * 7 + [0x7E, 0x3F, 0xFC, 0xFF, 0xFF])
    bench = Bench(device)
    host = bench.host()
    host.bus_reset()
    data = host.control_in(0, 0x80, usb.GET_DESCRIPTOR, 0x3FFF, 0xFFFF, 0xFFFF)
    assert data == device.descriptors[0x3F]
    assert "DATA0 8006ff3fffffffffd00a" in device.log  # the host's SETUP data, with its own runs of 1s


def test_no_reply_times_out():
    device = UsbDevice(TICK_NS)
    bench = Bench(device)
    bench.emu.host_write(usb.packet(usb.token(usb.IN, 9, 1)) + usb.receive() + usb.handshake(usb.ACK))
    while not bench.emu.flags:
        bench.tick()
    waited = (device.now - device._last_eop) / device.bit_ns
    assert 16 <= waited <= 18, f"gave up {waited:.1f} bit times after the token"  # the standard's limits
    reply, flags = bench.exchange(b"")
    assert flags == usb.FLAG_TIMEOUT
    assert reply == b""
    assert len(device.log) == 1 and device.log[0].startswith("IN")  # the token went out, nothing came back
    assert not bench.emu.tx_fifo, "the unused handshake was dropped"


def test_keep_alive_and_reset():
    device = UsbDevice(TICK_NS)
    bench = Bench(device)
    bench.exchange(usb.keep_alive())
    bench.exchange(usb.reset())
    for _ in range(int(3000 / TICK_NS)):
        bench.tick()
    bench.exchange(usb.keep_alive())
    assert device.log == ["keep-alive", "reset"]
    assert bench.emu.uio_oe & 0b11 == 0, "the lines are let go"


def test_a_bit_stuffing_error_is_flagged():
    device = UsbDevice(TICK_NS, unstuffed=1)
    device.descriptors[0x3F] = bytes([0xFF] * 8)
    bench = Bench(device)
    host = bench.host()
    host.bus_reset()
    host.setup(0, usb.setup_request(0x80, usb.GET_DESCRIPTOR, 0x3F00, 0, 8))
    with pytest.raises(usb.UsbError, match="bit-stuffing"):
        host.transfer_in(0, 0)
    # The firmware waited for the end of the packet and did not acknowledge
    # it, so the device sends it again.
    assert host.transfer_in(0, 0) == (usb.DATA1, bytes([0xFF] * 8))
    assert device.missed_handshakes == 1


def test_a_stuffing_error_is_not_acknowledged_even_with_a_good_crc_so_far():
    # In these 6 bytes, sent without stuffing, the 7th 1 in a row comes just
    # as the CRC of the bits before it is the value a good packet leaves
    # (found by search). The chip must not acknowledge the packet all the same.
    payload = bytes.fromhex("3dbe6efffa4a")
    device = UsbDevice(TICK_NS, unstuffed=1)
    device.descriptors[0x3F] = payload
    host = Bench(device).host()
    host.bus_reset()
    host.setup(0, usb.setup_request(0x80, usb.GET_DESCRIPTOR, 0x3F00, 0, len(payload)))
    with pytest.raises(usb.UsbError, match="bit-stuffing"):
        host.transfer_in(0, 0)
    assert host.transfer_in(0, 0) == (usb.DATA1, payload)
    assert device.missed_handshakes == 1


def test_a_bad_crc_is_not_acknowledged():
    # The chip checks the CRC before it answers, so the device sends the packet again.
    device = UsbDevice(TICK_NS, bad_crc=1)
    bench = Bench(device)
    host = bench.host()
    host.bus_reset()
    host.setup(0, usb.setup_request(0x80, usb.GET_DESCRIPTOR, 0x0100, 0, 18))
    with pytest.raises(usb.UsbError, match="bad CRC"):
        host.transfer_in(0, 0)
    assert host.transfer_in(0, 0) == (usb.DATA1, USB_DEVICE_DESCRIPTOR[:8])
    assert device.missed_handshakes == 1  # the damaged one


@pytest.mark.parametrize("descriptor", [False, True])
def test_a_device_unplugged_during_its_eop(descriptor):
    # The pull-downs hold the bus in SE0, so the EOP never ends. The chip
    # gives up on it within 8 bit times, sends no handshake, and says so.
    device = UsbDevice(TICK_NS)
    bench = Bench(device)
    host = bench.host()
    host.bus_reset()
    if descriptor:  # a data packet, which would get a handshake
        host.setup(0, usb.setup_request(0x80, usb.GET_DESCRIPTOR, 0x0100, 0, 18))
    device.unplug = True
    bench.emu.host_write(usb.packet(usb.token(usb.IN, 0, 0)) + usb.receive() + usb.handshake(usb.ACK))
    while not bench.emu.flags & usb.FLAG_PACKET:
        bench.tick()
    waited = (device.now - device.unplugged_at) / device.bit_ns
    assert waited <= 8, f"gave up {waited:.1f} bit times after the SE0 began"
    reply, flags = bench.exchange(b"")
    assert flags == usb.FLAG_PACKET | usb.FLAG_GONE
    assert bench.emu.uio_oe & 0b11 == 0, "no handshake went out"
    assert not bench.emu.tx_fifo, "the unused handshake was dropped"
    assert host.transfer_in(0, 0) is None  # nothing there now


def test_the_host_reports_an_unplugged_device():
    device = UsbDevice(TICK_NS)
    host = Bench(device).host()
    host.bus_reset()
    host.setup(0, usb.setup_request(0x80, usb.GET_DESCRIPTOR, 0x0100, 0, 18))
    device.unplug = True
    with pytest.raises(usb.UsbError, match="gone"):
        host.transfer_in(0, 0)
