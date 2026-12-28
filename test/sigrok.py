# SPDX-License-Identifier: Apache-2.0
r"""An outside opinion on every protocol: sigrok's decoders read the chip's pins.

The bus models that the other tests use were written for this project, so a model and
a program could share one misreading of a standard. sigrok's protocol decoders were
not. This runs the end-to-end tests on the RTL with the chip's pins recorded, hands
the lines of each bus to sigrok-cli, and compares everything it reports, warnings and
errors included, with what the test sent and received.

Run with `make sigrok`. It needs sigrok-cli; SIGROK says how to run it if it is not
on the PATH, for example in a container (the capture goes in on standard input):

    printf 'FROM debian:bookworm-slim\nRUN apt-get update && apt-get install -y sigrok-cli\n' |
        docker build -t pemu-sigrok -
    SIGROK="docker run --rm -i pemu-sigrok sigrok-cli" make sigrok
"""

import os
import re
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "test"
SIGROK = shlex.split(os.environ.get("SIGROK", "sigrok-cli"))
CLOCK_NS = 20  # the chip's clock in the end-to-end tests


# --- recording the pins ----------------------------------------------------------


def record() -> tuple[list, dict]:
    """Run the end-to-end tests. Returns the pin changes [(ns, port, value)] and when each test ran."""
    env = dict(os.environ, PATH=f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    env.update(FST="", COMPILE_ARGS="-DPINS_VCD", SIM_BUILD="sim_build/pins", COCOTB_RESULTS_FILE="sim_build/pins/results.xml")
    run = subprocess.run(["make", "-C", str(HERE), "-B", *(f"{k}={env[k]}" for k in ("SIM_BUILD", "COCOTB_RESULTS_FILE"))],
                         env=env, capture_output=True, text=True)
    if run.returncode or " FAIL=0 " not in run.stdout:
        sys.exit("the end-to-end tests fail; fix that first\n" + run.stdout[-2000:] + run.stderr[-2000:])

    names, changes, now = {}, [], 0.0
    for line in (HERE / "pins.vcd").read_text().splitlines():
        if line.startswith("$var"):
            _, _, _, code, name, *_ = line.split()
            names[code] = name
        elif line.startswith("#"):
            now = int(line[1:]) / 1000  # the timescale is 1 ps
        elif line.startswith("b"):
            value, code = line[1:].split()
            changes.append((now, names[code], int(re.sub("[xz]", "0", value), 2)))

    spans, start = {}, 0.0
    for case in ET.parse(HERE / env["COCOTB_RESULTS_FILE"]).iter("testcase"):
        end = start + float(case.get("sim_time_ns"))
        spans[case.get("name")] = (start, end)
        start = end
    return changes, spans


def uio(bit: int, pull: int | None = None):
    """The line on uio[bit]: what the chip drives; else `pull`, or what the test puts on the pin."""

    def level(pins: dict) -> int:
        if (pins["uio_oe"] >> bit) & 1:
            return (pins["uio_out"] >> bit) & 1
        return (pins["uio_in"] >> bit) & 1 if pull is None else pull

    return level


def pin(port: str, bit: int):
    return lambda pins: (pins[port] >> bit) & 1


def capture(changes: list, span: tuple, lines: list, step_ns: float) -> bytes:
    """The lines sampled every step_ns, one byte a sample, line n in bit n."""
    start, end = span
    pins = dict.fromkeys(("ui_in", "uo_out", "uio_in", "uio_out", "uio_oe"), 0)
    samples, level = bytearray(), 0
    for ns, port, value in changes:
        if ns >= end:
            break
        due = int((min(ns, end) - start) / step_ns)
        if due > len(samples):
            samples += bytes([level]) * (due - len(samples))
        pins[port] = value
        level = sum(line(pins) << n for n, line in enumerate(lines))
    samples += bytes([level]) * (int((end - start) / step_ns) - len(samples))
    return bytes(samples)


# --- sigrok ----------------------------------------------------------------------


def decode(samples: bytes, rate: float, decoders: str, annotations: str) -> list[str]:
    """What sigrok-cli reports, line by line, without the "decoder-1: " in front."""
    command = [*SIGROK, "-I", f"binary:numchannels=8:samplerate={round(rate)}", "-i", "-", "-P", decoders, "-A", annotations]
    run = subprocess.run(command, input=samples, capture_output=True)
    if run.returncode or run.stderr:
        sys.exit(f"{shlex.join(command)}\n{run.stderr.decode()}")
    return [line.split(": ", 1)[1].strip() for line in run.stdout.decode().splitlines()]


def ps2_frames(samples: bytes) -> list[bytes]:
    """The PS/2 capture in pieces. sigrok's decoder reports a frame of 11 clocks at the 12th
    falling edge, and so loses the start bit of a frame that follows. The capture is cut wherever
    both lines have been high for longer than half a clock, and one more clock is put after each
    piece. (The host's own frame needs no cut before it: it pulls the clock low to ask for the bus.)"""
    half, idle = 40, b"\x03" * 80  # samples; the keyboard model's half clock is 40 us
    pieces = re.finditer(rb"[^\x03](?:(?!\x03{%d}).)*" % half, samples, re.S)
    return [idle + piece[0] + idle + b"\x02" * half + idle for piece in pieces]


# --- the buses, and what each test puts on them ----------------------------------


def hexes(data: bytes, sep: str = " ") -> str:
    return sep.join(f"{byte:02X}" for byte in data)


def usb_in(address: int, *packets: bytes, first: int = 1, endpoint: int = 0) -> list[str]:
    """IN transactions, with the data toggling from DATA`first`."""
    out = []
    for n, packet in enumerate(packets):
        out += [f"IN ADDR {address} EP {endpoint}", f"DATA{(first + n) % 2} [ {hexes(packet)}{' ' if packet else ''}]", "ACK"]
    return out


def usb_out(address: int, setup: bytes | None = None) -> list[str]:
    """A SETUP transaction, or the empty OUT that ends a read."""
    if setup is None:
        return [f"OUT ADDR {address} EP 0", "DATA1 [ ]", "ACK"]
    return [f"SETUP ADDR {address} EP 0", f"DATA0 [ {hexes(setup)} ]", "ACK"]


DESCRIPTOR = bytes.fromhex("12 01 10 01 00 00 00 08  34 12 78 56 00 01 01 02  00 01")
IN_EIGHTS = [DESCRIPTOR[:8], DESCRIPTOR[8:16], DESCRIPTOR[16:]]

USB_HOST = [
    "Reset",
    *usb_out(0, bytes.fromhex("80 06 00 01 00 00 12 00")), *usb_in(0, *IN_EIGHTS), *usb_out(0),
    *usb_out(0, bytes.fromhex("00 05 09 00 00 00 00 00")), *usb_in(0, b""),
    "IN ADDR 9 EP 1",  # answered with a NAK, but the device is unplugged before the NAK's EOP ends
]
USB_DEVICE = [
    "Reset",
    *usb_out(0, bytes.fromhex("80 06 00 01 00 00 08 00")), *usb_in(0, DESCRIPTOR[:8]), *usb_out(0),
    *usb_out(0, bytes.fromhex("00 05 07 00 00 00 00 00")), *usb_in(0, b""),
    *usb_out(7, bytes.fromhex("80 06 00 01 00 00 12 00")), *usb_in(7, *IN_EIGHTS), *usb_out(7),
    *usb_out(7, bytes.fromhex("00 09 01 00 00 00 00 00")), *usb_in(7, b""),
    *usb_in(7, bytes.fromhex("00 00 0B 00 00 00 00 00"), first=0, endpoint=1),
]


def can_frame(ident: list[str], data: bytes) -> list[str]:
    return [*ident, f"Data length code: {len(data)}", *(f"Data byte {n}: 0x{byte:02x}" for n, byte in enumerate(data)),
            "ACK slot: ACK", "End of frame"]


CAN = [
    *can_frame(["Identifier: 2024 (0x7e8)"], bytes.fromhex("06 50 03 00 32 01 f4 00")),
    *can_frame(["Identifier: 291 (0x123)"], b"\x11\x22"),
    *can_frame([f"Identifier: {0x18DA00F1 >> 18} (0x636)", f"Extended Identifier: {0x18DA00F1 & 0x3FFFF} (0x200f1)",
                f"Full Identifier: {0x18DA00F1} (0x18da00f1)"], b"\x02\x10\x03"),
]


def dali_forward(first: int, second: int, *meaning: str) -> list[str]:
    return ["Startbit: 1", f"Raw data: {first:02X}", f"Raw data: {second:02X}", *meaning]


def dali_reply(byte: int) -> list[str]:
    return ["Startbit: 1", f"Reply: {byte:02X}", f"Reply: {byte}"]


DALI = [
    *dali_forward(0x07, 0x91, "Short address: 3", "Command: 145 (Query Ballast)"), *dali_reply(0xFF),
    *dali_forward(0x06, 0x66, "Short address: 3", "Arc Power Level: 102"),
    *dali_forward(0x07, 0xA0, "Short address: 3", "Command: 160 (Query Level)"), *dali_reply(0x66),
    # two gear answer the last one at once, and nothing can be read from that
    *dali_forward(0xFF, 0x91, "BROADCAST", "Command: 145 (Query Ballast)"),
]


def bits(value: int, width: int) -> str:
    return f"{value:0{width}b} (0x{value:x}), {width} bits"


JTAG = [
    *["TEST-LOGIC-RESET"] * 3,
    f"DR TDI: {bits(0, 64)}", f"DR TDO: {bits(0x2BADC0DF_1F00D5E1, 64)}", "UPDATE-DR",
    # The IR of 4 bits and of 5 bits capture 0001 and 00001; then USER in one tap and BYPASS in the other.
    f"IR TDI: {bits((0b0010 << 5) | 0b11111, 9)}", f"IR TDO: {bits(0b0001_00001, 9)}", "UPDATE-IR",
    f"DR TDI: {bits((0xC0FFE << 1) | 1, 21)}", f"DR TDO: {bits(0, 21)}", "UPDATE-DR",
    f"DR TDI: {bits(0, 21)}", f"DR TDO: {bits(0xC0FFE << 1, 21)}", "UPDATE-DR",
]

I2C_CONTROLLER = ["Start", "Write", "Address write: 50", "ACK", "Data write: 20", "ACK",
                  "Start repeat", "Read", "Address read: 50", "ACK",
                  "Data read: 11", "ACK", "Data read: A5", "ACK", "Data read: 00", "NACK", "Stop"]
I2C_TARGET = ["Start", "Write", "Address write: 50", "ACK", "Data write: 20", "ACK", "Data write: 55", "ACK",
              "Start repeat", "Read", "Address read: 50", "ACK", "Data read: C3", "ACK", "Data read: 3C", "NACK"]
# (test_i2c_target ends at that NACK, before the controller's STOP)


def i2c_write(address: int, *data: tuple[int, bool], ack: bool = True) -> list[str]:
    """A write to a device, with whether it acknowledged each byte."""
    out = ["Start", "Write", f"Address write: {address:02X}", "ACK" if ack else "NACK"]
    for byte, acknowledged in data:
        out += [f"Data write: {byte:02X}", "ACK" if acknowledged else "NACK"]
    return [*out, "Stop"]


# With the fault injector: a transfer left alone, a bit forced low, and an ACK from nobody. These are
# also the lines that the recorder on the same chip wrote down.
I2C_FAULTS = [*i2c_write(0x50, (0x20, True), (0xFF, True)), *i2c_write(0x50, (0x20, True), (0xEF, True)),
              *i2c_write(0x33, (0x01, False))]

USB_ERRORS = "packet-stall:packet-reserved:packet-invalid:crc5-err:crc16-err:sync-err"
USB = ("usb_signalling:dp=0:dm=1:signalling=low-speed,usb_packet:signalling=low-speed",
       "usb_packet=packet-setup:packet-in:packet-out:packet-data0:packet-data1:packet-ack:packet-nak:"
       f"{USB_ERRORS},usb_signalling=reset:error")
I2C = ("i2c:scl=0:sda=1", "i2c=addr-data:warnings")
SPI_LINES = [uio(0, 1), uio(1, 0), uio(2)]

# What is being checked: the test, the lines, their level when the bus is idle, the time between
# samples, how much slower than the real protocol the test runs it, the decoders and what to
# report, and what that has to be.
#
# The USB tests run at 1/4.8 of low speed (a bit is 3.2 us, not 2/3 us) and the 1-Wire, PS/2 and
# DALI ones ten times too fast, to keep the simulation short. sigrok is told a sample rate that
# puts them back at the protocol's own speed.
CHECKS = [
    ("UART transmit", "test_uart_tx", [pin("uo_out", 4)], 1, 100, 1,
     "uart:rx=0:baudrate=115200", "uart=rx-data:rx-warnings", ["48", "69"]),
    ("UART receive", "test_uart_rx", [pin("ui_in", 3)], 1, 100, 1,
     "uart:rx=0:baudrate=115200", "uart=rx-data:rx-warnings", ["48", "69", "00", "FF"]),
    *((f"SPI controller, mode {mode}", f"test_spi_controller/mode={mode}", [*SPI_LINES, uio(3, mode >> 1)], None, 20, 1,
       f"spi:clk=3:miso=2:mosi=1:cs=0:cpol={mode >> 1}:cpha={mode & 1}", "spi=mosi-transfer:miso-transfer:warnings",
       ["A0 A1 A2", "9F 00 01"]) for mode in range(4)),
    ("SPI target", "test_spi_target", [uio(0), uio(1), uio(2), uio(3)], 1, 20, 1,
     "spi:clk=3:miso=2:mosi=1:cs=0", "spi=mosi-transfer:miso-transfer:warnings", ["A0 5A", "9F 00", "C3", "55"]),
    ("I2C controller", "test_i2c_controller", [uio(2), uio(3)], 3, 20, 1, *I2C, I2C_CONTROLLER),
    ("I2C target", "test_i2c_target", [uio(2), uio(3)], 3, 20, 1, *I2C, I2C_TARGET),
    ("I2C, both on one chip", "test_i2c_controller_and_target_on_one_chip", [uio(2), uio(3)], 3, 20, 1, *I2C,
     [*I2C_TARGET, "Stop"]),
    ("I2C, with faults injected", "test_debugging_a_bus", [uio(2), uio(3)], 3, 20, 1, *I2C, I2C_FAULTS),
    ("JTAG", "test_jtag", [uio(0, 1), uio(1, 0), uio(2), uio(3, 0)], None, 20, 1, "jtag:tms=0:tdi=1:tdo=2:tck=3",
     "jtag=bitstring-tdi:bitstring-tdo:update-ir:update-dr:test-logic-reset", JTAG),
    ("SWD", "test_swd", [uio(0, 1), uio(1)], None, 20, 1, "swd:swclk=0:swdio=1", "swd",
     ["LINERESET", "JTAG->SWD", "LINERESET", "IDCODE", "OK", "0x1ba02477",
      "W CTRL/STAT", "OK", "0x50000000", "R CTRL/STAT", "OK", "0xf0000000"]),
    ("WS2812", "test_ws2812", [pin("uo_out", 0)], None, 20, 1, "rgb_led_ws281x:din=0", "rgb_led_ws281x=rgb:reset",
     ["#00ff80", "#fe0155", "RESET"]),  # sent as green, red, blue
    ("1-Wire", "test_onewire", [uio(0)], 1, 100, 0.1, "onewire_link:owr=0,onewire_network",
     "onewire_link=reset:presence:warnings,onewire_network",
     ["Reset", "Presence: true", "Reset/presence: true", "ROM command: 0x33 'Read ROM'", "ROM: 0xa200000001b81c02"]),
    ("PS/2", "test_ps2_host", [uio(0), uio(1)], 3, 100, 0.1, "ps2:clk=0:data=1", "ps2=word:parity-ok:parity-err",
     ["Data: 1c", "Parity OK", "Data: ed", "Parity OK", "Data: f0", "Parity OK", "Data: fa", "Parity OK"]),
    ("CAN", "test_can_node", [uio(0)], 1, 100, 1, "can:can_rx=0:nominal_bitrate=125000",
     "can=id:ext-id:full-id:dlc:data:ack-slot:eof:warnings", CAN),
    ("USB host", "test_usb_host", [uio(0), uio(1)], 2, 80, 4.8, *USB, USB_HOST),
    ("USB device", "test_usb_device", [uio(0), uio(1)], 2, 80, 4.8, *USB, USB_DEVICE),
    ("DALI", "test_dali", [uio(0)], 1, 200, 0.1, "dali:dali=0", "dali=raw:address:command:reply", DALI),
]


def check(changes: list, spans: dict, name, test, lines, idle, step_ns, slowed, decoders, annotations, expected) -> str:
    """Decode one bus; returns "" or what is wrong."""
    samples = capture(changes, spans[test], lines, step_ns)
    if idle is not None:  # start where the bus is first idle; before that nothing drives it
        samples = samples[samples.index(idle):]
    captures = ps2_frames(samples) if name == "PS/2" else [samples]
    got = [line for part in captures for line in decode(part, 1e9 / step_ns * slowed, decoders, annotations)]
    if got == expected:
        return ""
    first = next((n for n, (a, b) in enumerate(zip(got, expected)) if a != b), min(len(got), len(expected)))
    return f"line {first + 1}: expected {expected[first:first + 3]}, sigrok reads {got[first:first + 3]}"


def main() -> int:
    if not shutil.which(SIGROK[0]):
        sys.exit(f"{SIGROK[0]} not found: install sigrok-cli, or say how to run it in SIGROK")
    changes, spans = record()
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda c: check(changes, spans, *c), CHECKS))
    for (name, *_, expected), wrong in zip(CHECKS, results):
        print(f"{'FAILED' if wrong else 'agrees'}  {name}: {wrong or f'{len(expected)} items'}")
    failed = sum(map(bool, results))
    print(f"\nsigrok agrees with {len(CHECKS) - failed} of {len(CHECKS)} buses")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
