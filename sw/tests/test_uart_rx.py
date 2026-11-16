from pathlib import Path

import pytest

from bus_models import uart_line
from pemu.asm import assemble
from pemu.emu import Emu

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "uart_rx.s").read_text()
RX = 3  # ui bit, as in uart_rx.s

MESSAGE = bytes([0x00, 0xFF, 0x55, 0xAA, 0x01, 0x80, 0x7E, 0x48, 0x69])


def receive(line: list[int]) -> bytes:
    """Run the receiver over a line waveform (one level per tick) and return what it pushed."""
    emu = Emu(assemble(SOURCE))
    received = bytearray()
    for level in line:
        emu.ui_in = level << RX
        emu.tick()
        received += emu.host_read()
    return bytes(received)


@pytest.mark.parametrize("phase", [i / 8 for i in range(8)])
def test_receives_bytes_at_any_phase(phase):
    # The start edge falls at every eighth of a tick relative to the receiver's ticks.
    assert receive(uart_line(MESSAGE, start=20 + phase, gap=13.3)) == MESSAGE


@pytest.mark.parametrize("speed", [0.98, 1.0, 1.02])
@pytest.mark.parametrize("phase", [0.0, 0.5])
def test_back_to_back_bytes_within_two_percent(speed, phase):
    # No idle time between the stop bit and the next start bit, with the sender off by 2%.
    data = MESSAGE * 4
    assert receive(uart_line(data, bit_ticks=8 / speed, start=20 + phase)) == data


def test_framing_error_drops_the_byte_and_resynchronises():
    data = bytes([0x41, 0x42, 0x43])
    line = uart_line(data, gap=16, bad_stop={1})  # the second byte has a low stop bit
    assert receive(line) == bytes([0x41, 0x43])


def test_framing_error_sets_flag_0():
    emu = Emu(assemble(SOURCE))
    for level in uart_line(b"\x41", gap=16):
        emu.ui_in = level << RX
        emu.tick()
    assert emu.flags == 0
    for level in uart_line(b"\x42", gap=16, bad_stop={0}):
        emu.ui_in = level << RX
        emu.tick()
    assert emu.flags == 0b0001


def test_short_low_pulse_is_not_a_start_bit():
    line = uart_line(b"\x5a", start=60)
    line[20:22] = [0, 0]  # a 2-tick glitch well before the real byte
    assert receive(line) == b"\x5a"


def test_baud_rate():
    prog = assemble(SOURCE)
    assert abs(50e6 / prog.clkdiv / 8 - 115200) / 115200 < 0.02
