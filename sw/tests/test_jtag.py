import random
from pathlib import Path

import pytest

from bus_models import Tap, TapChain, set_uio_in, uio_drive
from pemu.asm import assemble
from pemu.emu import Emu
from pemu.jtag import Jtag

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "jtag.s").read_text()
TMS, TDI, TDO, TCK = 0, 1, 2, 3  # uio bits, as in jtag.s
IDCODE_A, IDCODE_B = 0x2BADC0DF, 0x1F00D5E1  # made up; bit 0 of an IDCODE is 1
BYPASS = 0b1111


class Bench:
    def __init__(self, *taps: Tap):
        self.emu = Emu(assemble(SOURCE))
        self.chain = TapChain(*taps)
        self.reply = bytearray()
        self.trace: list[tuple[int, int, int]] = []  # (tck, tms, tdi) after every tick

    def tick(self) -> None:
        tdo = self.chain.tdo
        set_uio_in(self.emu, TDO, 1 if tdo is None else tdo)  # pull-up while no TAP drives it
        self.emu.tick()
        tms, tdi, tck = (uio_drive(self.emu, bit) for bit in (TMS, TDI, TCK))
        pins = (tck or 0, 1 if tms is None else tms, tdi or 0)  # pull-up on TMS
        self.chain.step(*pins)
        self.trace.append(pins)
        self.reply += self.emu.host_read()

    def run(self, jtag: Jtag, pace: int = 0) -> list[int]:
        """Send the commands (one byte every `pace` ticks if `pace`) and decode the reply."""
        self.reply.clear()
        data = jtag.commands()
        if pace:
            for byte in data:
                self.emu.host_write(bytes([byte]))
                for _ in range(pace):
                    self.tick()
        else:
            self.emu.host_write(data)
        for _ in range(100 + 40 * len(data)):
            if len(self.reply) >= jtag.reply_length:
                break
            self.tick()
        for _ in range(10):
            self.tick()
        assert not self.emu.tx_fifo, "every command must have been used"
        return jtag.decode(bytes(self.reply))


def test_command_format():
    j = Jtag()
    j.tms([1, 0])
    j.dr_scan(0b101, 3)
    # Ten cycles as (TMS, TDI): (1,0) (0,0) from tms(); (1,0) (0,0) (0,0) to reach
    # Shift-DR; (0,1) (0,0) (1,1) for the data, TMS high on the last; (1,0) (0,0)
    # to reach Run-Test/Idle. Three to a byte: bit 0 = 1, TMS at bits 1, 3, 5,
    # TDI at bits 2, 4, 6, then the end marker.
    assert j.commands() == bytes([0b1010_0011, 0b1100_0001, 0b1011_1001, 0b0000_1001])
    assert j.reply_length == 4

    j = Jtag()
    j.dr_scan(0x3_A5C3, 18)  # 17 bits with TMS low: two whole bytes, then cycles
    data = j.commands()
    assert data[1:4] == bytes([(2 - 1) << 1, 0xC3, 0xA5])
    assert j.reply_length == len(data) - 1, "a reply byte for every command byte but the bytes header"


def test_idcode_after_reset():
    tap = Tap(IDCODE_A)
    bench = Bench(tap)
    j = Jtag()
    j.reset()
    idcode = j.dr_scan(0, 32)
    assert bench.run(j)[idcode] == IDCODE_A
    assert tap.state == "Run-Test/Idle"


def test_reset_from_any_state():
    tap = Tap(IDCODE_A)
    bench = Bench(tap)
    for state in ["Shift-DR", "Pause-IR", "Exit2-DR", "Update-IR", "Select-IR-Scan"]:
        tap.state = state
        tap.ir = Tap.USER
        j = Jtag()
        j.reset()
        idcode = j.dr_scan(0, 32)
        assert bench.run(j)[idcode] == IDCODE_A, f"from {state}"


def test_ir_scan_captures_01_and_updates_the_ir():
    tap = Tap(IDCODE_A)
    bench = Bench(tap)
    j = Jtag()
    j.reset()
    captured = j.ir_scan(Tap.USER, 4)
    assert bench.run(j)[captured] == 0b0001
    assert tap.ir == Tap.USER
    assert tap.updates == [("ir", Tap.USER)]
    assert tap.state == "Run-Test/Idle"


@pytest.mark.parametrize("length", [1, 7, 8, 9, 16, 17, 40, 63, 64, 65])
def test_user_register_write_then_read_back(length):
    rng = random.Random(length)
    tap = Tap(IDCODE_A, user_length=length)
    bench = Bench(tap)
    first, second = rng.getrandbits(length), rng.getrandbits(length)
    j = Jtag()
    j.reset()
    j.ir_scan(Tap.USER, 4)
    old = j.dr_scan(first, length)
    back = j.dr_scan(second, length)
    values = bench.run(j)
    assert values[old] == 0
    assert values[back] == first
    assert tap.user == second


def test_scan_longer_than_one_bytes_command():
    length = 1100  # 137 whole bytes: two bytes commands, then cycles
    rng = random.Random(1)
    tap = Tap(IDCODE_A, user_length=length)
    bench = Bench(tap)
    value = rng.getrandbits(length)
    j = Jtag()
    j.reset()
    j.ir_scan(Tap.USER, 4)
    j.dr_scan(value, length)
    back = j.dr_scan(0, length)
    assert sum(1 for byte in j.commands() if byte == 127 << 1) >= 2
    assert bench.run(j)[back] == value


def test_bypass_delays_by_one_bit():
    tap = Tap(IDCODE_A)
    bench = Bench(tap)
    j = Jtag()
    j.reset()
    j.ir_scan(BYPASS, 4)
    out = j.dr_scan(0b1011_0011_1100_0101_1, 17)
    assert bench.run(j)[out] == (0b1011_0011_1100_0101_1 << 1) & 0x1FFFF, "BYPASS captures 0, then passes TDI on a bit late"


def test_two_taps_in_a_chain():
    # TDI -> a (4-bit IR) -> b (5-bit IR) -> TDO
    a, b = Tap(IDCODE_A, ir_length=4, user_length=24), Tap(IDCODE_B, ir_length=5)
    bench = Bench(a, b)
    j = Jtag()
    j.reset()
    ids = j.dr_scan(0, 64)  # both select IDCODE after a reset; b's comes out first
    # The first bits shifted in end up furthest along: b's IR, then a's.
    ir = j.ir_scan((Tap.USER << 5) | 0b11111, 9)
    old = j.dr_scan((0xABCDEF << 1) | 1, 25)  # b's 1-bit BYPASS, then a's 24-bit USER
    back = j.dr_scan(0, 25)
    values = bench.run(j)
    assert values[ids] == (IDCODE_A << 32) | IDCODE_B
    assert values[ir] == (0b0001 << 5) | 0b00001, "both IRs capture ...01"
    assert (a.ir, b.ir) == (Tap.USER, 0b11111)
    assert values[old] >> 1 == 0
    assert values[back] >> 1 == 0xABCDEF
    assert a.user == 0


def test_slow_host_pauses_tck_low():
    tap = Tap(IDCODE_A, user_length=40)
    bench = Bench(tap)
    j = Jtag()
    j.reset()
    j.ir_scan(Tap.USER, 4)
    j.dr_scan(0x12_3456_789A, 40)
    back = j.dr_scan(0, 40)
    assert bench.run(j, pace=97)[back] == 0x12_3456_789A
    # While waiting for the host the clock rests low.
    longest_high = max(len(run) for run in "".join(str(t) for t, _, _ in bench.trace).split("0"))
    assert longest_high <= 4


def test_tck_shape():
    tap = Tap(IDCODE_A, user_length=64)
    bench = Bench(tap)
    j = Jtag()
    j.reset()
    j.ir_scan(Tap.USER, 4)
    j.dr_scan(0, 64)
    bench.run(j)
    levels = "".join(str(t) for t, _, _ in bench.trace).strip("0")
    highs = [len(run) for run in levels.split("0") if run]
    lows = [len(run) for run in levels.split("1") if run]
    assert set(highs) <= {2, 4}, "2 ticks high in a bytes command, 4 in a cycles command"
    assert min(lows) == 2
    assert highs.count(2) >= 56, "the 64-bit scan goes out mostly as bytes"
    tck_hz = 50e6 / bench.emu.prog.clkdiv / 4
    assert 3.0e6 < tck_hz < 3.2e6
