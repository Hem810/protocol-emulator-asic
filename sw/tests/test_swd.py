from pathlib import Path

import pytest

from bus_models import SwdTarget, set_uio_in, uio_drive
from pemu import swd
from pemu.asm import assemble
from pemu.emu import Emu
from pemu.swd import AP, CSW, CTRL_STAT, DP, IDR, RDBUFF, Swd, SwdError

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "swd.s").read_text()
SWCLK, SWDIO = 0, 1  # uio bits, as in swd.s


class Bench:
    def __init__(self, target: SwdTarget):
        self.emu = Emu(assemble(SOURCE))
        self.target = target
        self.trace: list[int] = []  # SWCLK after every tick

    def tick(self) -> None:
        set_uio_in(self.emu, SWDIO, self.target.swdio())
        self.emu.tick()
        clk = uio_drive(self.emu, SWCLK)
        self.target.step(1 if clk is None else clk, uio_drive(self.emu, SWDIO))
        self.trace.append(clk)

    def transact(self, commands: bytes, reply_length: int) -> bytes:
        self.emu.host_write(commands)
        reply = bytearray()
        idle = 0
        for _ in range(20 * 8 * len(commands) + 200):
            self.tick()
            reply += self.emu.host_read()
            # Done when every command has been taken and the program waits at `next` for more.
            idle = idle + 1 if not self.emu.tx_fifo and self.emu.pc == 1 else 0
            if idle > 2 and len(reply) >= reply_length:
                assert len(reply) == reply_length
                return bytes(reply)
        raise AssertionError(f"got {len(reply)} of {reply_length} reply bytes")


def connected(**kwargs) -> tuple[Bench, Swd]:
    target = SwdTarget(**kwargs)
    bench = Bench(target)
    probe = Swd(bench.transact)
    assert probe.connect() == target.dpidr
    return bench, probe


def test_request_encoding():
    # Start, APnDP, RnW, A2, A3, parity, stop, park: the usual first request reads DPIDR.
    assert swd.request(DP, True, 0x0) == 0xA5
    assert swd.request(AP, True, 0xC) == 0x9F
    assert swd.request(DP, False, 0x8) == 0xB1


def test_connect_reads_dpidr():
    bench, probe = connected()
    assert bench.target.mode == "swd"
    assert bench.target.transfers == [("DP", "r", 0, 0x1BA0_2477, 1)]


def test_without_the_jtag_to_swd_switch_nothing_answers():
    target = SwdTarget()
    bench = Bench(target)
    probe = Swd(bench.transact)
    probe.line_reset()
    with pytest.raises(SwdError, match="no acknowledge"):
        probe.read(DP, 0)


def test_power_up_and_read_the_ap_id():
    bench, probe = connected()
    probe.write(DP, CTRL_STAT, 0x5000_0000)
    assert probe.read(DP, CTRL_STAT) >> 28 == 0xF, "both power-ups requested and acknowledged"
    assert probe.read_ap(IDR) == SwdTarget.IDR_VALUE


def test_memory_write_and_read_back():
    bench, probe = connected()
    words = {0x2000_0000: 0xDEAD_BEEF, 0x2000_0004: 0x0000_0001, 0x2000_0100: 0x8000_0000, 0x2000_0104: 0x7FFF_FFFF}
    for address, value in words.items():
        probe.write_mem(address, value)
    assert bench.target.memory == words
    for address, value in words.items():
        assert probe.read_mem(address) == value


def test_posted_reads_and_auto_increment():
    bench, probe = connected()
    bench.target.memory.update({0x100: 11, 0x104: 22, 0x108: 33})
    probe.write_ap(CSW, 0x0000_0012)  # word size, single increment
    probe.write_ap(swd.TAR, 0x100)
    probe.select(0, 0)
    assert probe.read(AP, swd.DRW) == 0, "the first AP read returns the previous result"
    assert probe.read(AP, swd.DRW) == 11
    assert probe.read(AP, swd.DRW) == 22
    assert probe.read(DP, RDBUFF) == 33


def test_wait_is_retried():
    bench, probe = connected(waits=3)
    probe.write_mem(0x40, 0x1234_5678)
    assert probe.waits == 3
    assert bench.target.memory == {0x40: 0x1234_5678}
    assert probe.read_mem(0x40) == 0x1234_5678


def test_fault_is_reported():
    bench, probe = connected()
    probe.write(DP, swd.SELECT, 0x0100_0000)  # APSEL 1: no such AP
    with pytest.raises(SwdError, match="FAULT"):
        probe.read(AP, 0x0)


def test_parity_error_on_a_read_is_caught():
    bench, probe = connected()
    bench.target.bad_parity = True
    with pytest.raises(SwdError, match="parity"):
        probe.read(DP, CTRL_STAT)


def test_clock_shape():
    bench, probe = connected()
    trace = "".join(str(level) for level in bench.trace if level is not None)
    lows = [len(run) for run in trace.split("1") if run]
    highs = [len(run) for run in trace.strip("1").split("0") if run]
    assert set(lows) == {2}, "SWCLK low for 2 ticks per bit"
    assert min(highs) == 3
    sclk_hz = 50e6 / bench.emu.prog.clkdiv / 5
    assert sclk_hz == 2e6
