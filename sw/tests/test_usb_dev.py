"""A low-speed USB device on two engines (usb_dev_rx.s and usb_dev.s), driven by
pemu.usb_dev, on the chip model, against a USB host modelled from the standard."""

from pathlib import Path

import pytest

from bus_models import USB_CONFIG_DESCRIPTOR, USB_DEVICE_DESCRIPTOR, LowSpeedHost
from pemu import host, usb, usb_dev
from pemu.asm import assemble
from pemu.chip import Chip

PROGRAMS = Path(__file__).resolve().parent.parent / "programs"
RX = assemble((PROGRAMS / "usb_dev_rx.s").read_text())
DEV = assemble((PROGRAMS / "usb_dev.s").read_text())
R, T = 0, 1  # the engines
TICK_NS = 1e9 / 48e6  # a tick per clock at 48 MHz: 32 ticks a bit
# A boot keyboard's report descriptor (HID 1.11, appendix B.1): the 63 bytes the configuration descriptor names.
KEYBOARD_REPORT = bytes.fromhex(
    "05010906a101050719e029e71500250175019508810295017508810195057501050819012905910295017503910195067508"
    "150025650507190029658100c0")
DESCRIPTORS = {(1, 0): USB_DEVICE_DESCRIPTOR, (2, 0): USB_CONFIG_DESCRIPTOR, (0x22, 0): KEYBOARD_REPORT}


class Bench:
    """The chip model with the two programs loaded, a USB host on D+ and D-
    (uio0 and uio1), and a host that services the FIFOs every few clocks."""

    def __init__(self, usb_host: LowSpeedHost | None = None, function: usb_dev.UsbFunction | None = None,
                 service_every: int = 16):
        self.chip = Chip()
        layout = host.Layout()
        for engine, prog in ((R, RX), (T, DEV)):
            for transaction in layout.load(engine, prog):
                self.chip.transact(transaction)
        self.host = usb_host or LowSpeedHost(TICK_NS)
        self.function = function or usb_dev.UsbFunction(DESCRIPTORS)
        self.service_every = service_every
        self.outbox = bytearray()
        self.restarts = 0
        self._apply(self.function.start())

    def _write(self, reg: int, data, engine: int = 0) -> None:
        self.chip.transact(host.write(reg, data, engine))

    def _read(self, reg: int, count: int, engine: int = 0) -> bytes:
        return self.chip.transact(host.read(reg, count, engine))[1:]

    def _apply(self, actions) -> None:
        for kind, arg in actions:
            if kind == "arm":
                self.outbox += arg
            else:
                assert kind == "restart"
                self.restarts += 1
                self._write(host.REG_CTRL, host.ctrl(stop=[R, T]))
                self._write(host.REG_CLEAR, [host.mask([R, T])])
                self.outbox[:] = bytes([arg])
                self._write(host.REG_CTRL, host.ctrl(start=[R, T]))

    def _fifo(self, engine: int) -> bytes:
        level = host.parse_status(self._read(host.REG_STATUS, 1, engine)[0]).rx_level
        return self._read(host.REG_FIFO, level, engine) if level else b""

    def service(self) -> None:
        rx = self._fifo(R)  # the receiver first: a packet's bytes come before its event
        events = self._fifo(T)
        flags = self._read(host.REG_FLAGS, 1, R)[0]
        if flags:
            self._write(host.REG_FLAGS, [flags], R)
        self._apply(self.function.take(rx, events, flags))
        room = host.parse_status(self._read(host.REG_STATUS, 1, T)[0]).tx_room
        if self.outbox and room:
            self._write(host.REG_FIFO, self.outbox[:room], T)
            del self.outbox[:room]

    def _lines(self, driven) -> tuple[int, int]:
        oe, out = self.chip.uio_oe, self.chip.uio_out
        lines = []
        for bit, idle in ((0, 0), (1, 1)):  # the host's pull-down on D+, the device's pull-up on D-
            if driven is not None:
                assert not (oe >> bit) & 1, f"{self.host.now:.0f} ns: the host and the device both drive the bus"
                lines.append(driven[bit])
            else:
                lines.append((out >> bit) & 1 if (oe >> bit) & 1 else idle)
        return lines[0], lines[1]

    def clock(self) -> None:
        driven = self.host.drive()
        dp, dm = self._lines(driven)
        self.chip.uio_in = (self.chip.uio_in & ~3) | dp | (dm << 1)
        self.chip.clock()
        self.host.step(*self._lines(driven))
        if self.chip.clocks % self.service_every == 0:
            self.service()

    def run(self, gen, limit: int = 3_000_000):
        self.host.start(gen)
        for _ in range(limit):
            if self.host.done:
                return self.host.result
            self.clock()
        raise AssertionError("the USB host never finished")

    def idle(self, bits: float) -> None:
        for _ in range(int(bits * 32)):
            self.clock()


def enumerate_device(bench: Bench, address: int = 5) -> None:
    h = bench.host
    bench.run(h.bus_reset())
    assert bench.run(h.get_descriptor(0, 1, 64)) == USB_DEVICE_DESCRIPTOR
    bench.run(h.bus_reset())
    assert bench.run(h.set_address(0, address)) == "ACK"
    bench.idle(10)
    assert bench.run(h.get_descriptor(address, 1, 18)) == USB_DEVICE_DESCRIPTOR
    assert bench.run(h.get_descriptor(address, 2, 9)) == USB_CONFIG_DESCRIPTOR[:9]
    assert bench.run(h.get_descriptor(address, 2, 34)) == USB_CONFIG_DESCRIPTOR
    assert bench.run(h.set_configuration(address, 1)) == "ACK"


def test_enumerate():
    bench = Bench()
    enumerate_device(bench)
    assert bench.function.address == 5 and bench.function.configuration == 1
    assert bench.run(bench.host.get_descriptor(5, 0x22, 63, request_type=0x81)) == KEYBOARD_REPORT
    assert bench.host.timeouts == 0
    # The device answers 3 bit times after the host's EOP (2 to 6.5 allowed), and
    # its transitions are where its own clock puts them, to the tick.
    assert all(2.9 <= gap <= 3.1 for gap in bench.host.response_gaps)
    assert bench.host.worst_jitter_ns < TICK_NS
    assert "dropped a stale packet" not in bench.function.log


@pytest.mark.parametrize("rate", [0.995, 1.0, 1.005])
@pytest.mark.parametrize("jitter_ns", [0, 25, 50])
def test_the_hosts_clock_off_and_jittery(rate, jitter_ns):
    # A host's clock is within 0.25% (0.5% here) and moves each transition by up
    # to 25 ns; 50 ns is more than a hub adds.
    bench = Bench(LowSpeedHost(TICK_NS, rate=rate, jitter_ns=jitter_ns, seed=int(rate * 1000) + jitter_ns))
    enumerate_device(bench)
    assert bench.host.timeouts == 0


@pytest.mark.parametrize("gap_bits", [2.0, 7.0])
def test_the_host_leaves_short_and_long_gaps(gap_bits):
    bench = Bench(LowSpeedHost(TICK_NS, gap_bits=gap_bits, ack_bits=min(gap_bits, 7.5)))
    enumerate_device(bench)
    assert bench.host.timeouts == 0


def test_interrupt_reports():
    bench = Bench()
    enumerate_device(bench)
    h = bench.host
    assert bench.run(h.interrupt_in(5, 1)) == "NAK"  # nothing yet
    press, release = bytes([0, 0, 4, 0, 0, 0, 0, 0]), bytes(8)
    bench.function.reports += [press, release]
    bench.idle(4)  # for the chip's host to arm the first
    assert bench.run(h.interrupt_in(5, 1)) == ("DATA0", press)
    bench.idle(4)
    assert bench.run(h.interrupt_in(5, 1)) == ("DATA1", release)
    bench.idle(4)
    assert bench.run(h.interrupt_in(5, 1)) == "NAK"
    assert not bench.function.reports


def test_a_report_the_host_did_not_take_goes_again_with_the_same_toggle():
    bench = Bench()
    enumerate_device(bench)
    h = bench.host
    report = bytes([2, 0, 5, 0, 0, 0, 0, 0])
    bench.function.reports.append(report)
    bench.idle(4)
    h.skip_acks = 1
    assert bench.run(h.interrupt_in(5, 1)) == "lost"
    # The chip's host learns it was not taken from the next IN, which gets a
    # NAK while the report is armed again.
    assert bench.run(h.interrupt_in(5, 1)) == "NAK"
    bench.idle(4)
    assert bench.run(h.interrupt_in(5, 1)) == ("DATA0", report)
    assert "not taken" in bench.function.log


def test_lost_acks_in_a_control_read():
    bench = Bench()
    h = bench.host
    bench.run(h.bus_reset())
    h.skip_acks = 2
    assert bench.run(h.get_descriptor(0, 2, 34)) == USB_CONFIG_DESCRIPTOR
    assert bench.function.log.count("not taken") == 2


def test_a_setup_with_a_bad_crc_gets_no_ack():
    bench = Bench()
    h = bench.host
    bench.run(h.bus_reset())
    h.bad_crc16 = 1
    assert bench.run(h.get_descriptor(0, 1, 18)) == USB_DEVICE_DESCRIPTOR
    assert h.timeouts == 1  # the first SETUP went unanswered, and the host sent it again


def test_a_token_with_a_bad_crc5_is_ignored():
    bench = Bench()
    h = bench.host
    bench.run(h.bus_reset())
    h.bad_crc5 = 1
    assert bench.run(h.get_descriptor(0, 1, 18)) == USB_DEVICE_DESCRIPTOR
    assert h.timeouts == 1


def test_a_token_to_endpoint_1_with_a_bad_crc5_is_ignored():
    bench = Bench()
    enumerate_device(bench)
    h = bench.host
    bench.function.reports.append(bytes(8))
    bench.idle(4)
    h.bad_crc5 = 1
    assert bench.run(h.transfer_in(5, 1)) is None
    assert bench.run(h.interrupt_in(5, 1)) == ("DATA0", bytes(8))


def test_a_stuffing_error_at_the_eop_is_not_acknowledged_even_with_a_good_crc():
    # This request's packet ends in six 1s, so a stuffed 0 belongs before the
    # EOP. Without it, the EOP comes as a seventh 1: a stuffing error, though
    # the CRC16 of the bits before it is good.
    bench = Bench()
    h = bench.host
    bench.run(h.bus_reset())
    h.unstuffed = 2  # the SETUP token (which needs no stuffing) and its data
    assert bench.run(h.setup(0, bytes.fromhex("80068a5b2505b287")))
    assert h.timeouts == 1  # the first went unanswered; the second, stuffed, was ACKed
    assert "bit-stuffing error" in bench.function.log


def test_another_devices_packets_are_ignored():
    bench = Bench()
    enumerate_device(bench)
    h = bench.host
    bench.function.reports.append(bytes(8))
    bench.idle(4)
    for addr in (0, 4, 6, 5 | 64, 127):
        assert bench.run(h.transfer_in(addr, 1)) is None  # silence: not this device
        assert bench.run(h.transfer_out(addr, 0, "DATA1", b"")) is None
        assert bench.run(h.setup(addr, bytes([0x80, 6, 0, 1, 0, 0, 18, 0]))) is False
    assert bench.run(h.interrupt_in(5, 1)) == ("DATA0", bytes(8))  # still armed for this one
    bench.idle(4)
    assert bench.run(h.transfer_in(5, 0)) == "NAK"  # and no transfer started by another device's SETUP


def test_an_unknown_request_is_stalled_and_the_next_works():
    bench = Bench()
    enumerate_device(bench)
    h = bench.host
    assert bench.run(h.control_in(5, bytes([0x80, 6, 0, 3, 0, 0, 255, 0]))) == "STALL"  # no string descriptors
    assert bench.run(h.control_out(5, bytes([0x00, 3, 1, 0, 0, 0, 0, 0]))) == "STALL"  # SET_FEATURE
    assert bench.run(h.get_descriptor(5, 1, 18)) == USB_DEVICE_DESCRIPTOR


def test_set_idle_and_the_hid_report_descriptor():
    bench = Bench()
    enumerate_device(bench)
    h = bench.host
    assert bench.run(h.control_out(5, bytes([0x21, 0x0A, 0, 0, 0, 0, 0, 0]))) == "ACK"
    assert bench.run(h.get_descriptor(5, 0x22, 63, request_type=0x81)) == KEYBOARD_REPORT


def test_bit_stuffing_both_ways():
    # Long runs of 1s each way: a descriptor of 0xFF bytes, and a request full of them.
    stuffed = bytes([0xFF] * 7 + [0x7E, 0x3F, 0xFC, 0xFF, 0xFF])
    bench = Bench(function=usb_dev.UsbFunction({**DESCRIPTORS, (0x3F, 0xFF): stuffed}))
    h = bench.host
    bench.run(h.bus_reset())
    assert bench.run(h.control_in(0, bytes([0x80, 6, 0xFF, 0x3F, 0xFF, 0xFF, 0xFF, 0xFF]))) == stuffed


def test_an_unstuffed_packet_is_a_stuffing_error_and_gets_no_ack():
    bench = Bench()
    h = bench.host
    bench.run(h.bus_reset())
    h.unstuffed = 2  # the SETUP token, and its data: 0xFF bytes give seven 1s in a row
    assert bench.run(h.control_in(0, bytes([0x80, 6, 0xFF, 0x3F, 0xFF, 0xFF, 0xFF, 0xFF]))) == "STALL"
    assert h.timeouts == 1
    assert "bit-stuffing error" in bench.function.log


def test_keep_alives_between_transactions():
    bench = Bench()
    h = bench.host
    bench.run(h.bus_reset())
    for _ in range(3):
        bench.run(h.keep_alive())
        assert bench.run(h.get_descriptor(0, 1, 8)) == USB_DEVICE_DESCRIPTOR[:8]
    assert bench.restarts == 1  # only the first, at the start: a keep-alive is not a reset


def test_a_bus_reset_takes_the_device_back_to_address_0():
    bench = Bench()
    enumerate_device(bench)
    h = bench.host
    bench.run(h.bus_reset())
    assert bench.function.address == 0 and bench.function.configuration == 0
    assert bench.run(h.transfer_in(5, 0)) is None
    assert bench.run(h.get_descriptor(0, 1, 18)) == USB_DEVICE_DESCRIPTOR


def test_a_control_read_the_host_gave_up_on():
    # The host reads one packet of the device descriptor and goes straight on
    # to a new SETUP: the packet armed for the rest must not answer it.
    bench = Bench()
    h = bench.host
    bench.run(h.bus_reset())
    assert bench.run(h.setup(0, bytes([0x80, 6, 0, 1, 0, 0, 64, 0])))
    assert bench.run(h.transfer_in(0, 0)) == ("DATA1", USB_DEVICE_DESCRIPTOR[:8])
    bench.idle(8)
    assert bench.run(h.get_descriptor(0, 2, 9)) == USB_CONFIG_DESCRIPTOR[:9]
    assert "dropped a stale packet" in bench.function.log


def test_a_waiting_report_holds_up_endpoint_0_until_it_is_polled():
    bench = Bench()
    enumerate_device(bench)
    h = bench.host
    bench.function.reports.append(bytes([0, 0, 0x29, 0, 0, 0, 0, 0]))
    bench.idle(4)
    assert bench.run(h.setup(5, bytes([0x80, 6, 0, 1, 0, 0, 18, 0])))
    assert bench.run(h.transfer_in(5, 0)) == "NAK"  # the report is armed
    assert bench.run(h.interrupt_in(5, 1)) == ("DATA0", bytes([0, 0, 0x29, 0, 0, 0, 0, 0]))
    bench.idle(4)
    assert bench.run(h._in_until_data(5, 0)) == ("DATA1", USB_DEVICE_DESCRIPTOR[:8])
