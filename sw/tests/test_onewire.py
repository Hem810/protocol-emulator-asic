import random
from pathlib import Path

import pytest

from bus_models import OneWireBus, OneWireDevice, onewire_crc, set_uio_in, uio_drive
from pemu import onewire
from pemu.asm import assemble
from pemu.emu import Emu
from pemu.onewire import CrcError, OneWire

SOURCE = (Path(__file__).resolve().parent.parent / "programs" / "onewire.s").read_text()
DQ = 0  # uio bit, as in onewire.s
TICK_US = 2.0


class Bench:
    def __init__(self, *devices: OneWireDevice, rise_us: float = 2.5):
        self.emu = Emu(assemble(SOURCE))
        self.bus = OneWireBus(*devices, tick_us=TICK_US, rise_us=rise_us)
        self.commands = 0  # host transactions

    def tick(self) -> None:
        set_uio_in(self.emu, DQ, self.bus.level())
        self.emu.tick()
        self.bus.step(uio_drive(self.emu, DQ) == 0)

    def transact(self, commands: bytes, reply_length: int) -> bytes:
        self.commands += 1
        self.emu.host_write(commands)
        reply = bytearray()
        for _ in range(400 * len(commands) + 1000):
            self.tick()
            reply += self.emu.host_read()
            if len(reply) == reply_length:
                return bytes(reply)
        raise AssertionError(f"got {len(reply)} of {reply_length} reply bytes")


def test_crc_matches_the_maxim_example():
    rom = bytes.fromhex("021cb80100000000")[:7]
    assert onewire.crc8(rom) == onewire_crc(rom) == 0xA2


@pytest.mark.parametrize("rise_us", [0, 8])  # a bus that rises at once ends the shortest pulse soonest
@pytest.mark.parametrize("wait_us, low_us", [(15, 60), (60, 240), (30, 120)])
def test_presence_at_the_limits_of_the_standard(wait_us, low_us, rise_us):
    bench = Bench(OneWireDevice(1, wait_us=wait_us, low_us=low_us), rise_us=rise_us)
    assert OneWire(bench.transact).reset()


def test_no_presence_on_an_empty_bus():
    bench = Bench()
    assert not OneWire(bench.transact).reset()


@pytest.mark.parametrize("hold_us", [15, 30, 60])
def test_read_rom(hold_us):
    device = OneWireDevice(0x0000_0001_B81C, family=0x02, hold_us=hold_us)
    bench = Bench(device)
    bus = OneWire(bench.transact)
    assert bus.reset()
    bus.write(b"\x33")
    rom = bus.read(8, crc=True)
    assert rom == device.rom == bytes.fromhex("021cb801000000a2")


def test_a_rom_with_a_bad_crc_is_caught_on_the_chip():
    device = OneWireDevice(0x1234)
    device.rom = device.rom[:7] + bytes([device.rom[7] ^ 0x10])
    bus = OneWire(Bench(device).transact)
    assert bus.reset()
    bus.write(b"\x33")
    with pytest.raises(CrcError):
        bus.read(8, crc=True)


@pytest.mark.parametrize("seed", range(4))
def test_the_chip_checks_the_scratchpad_crc(seed):
    # The CRC unit against the 1-Wire CRC8 on random data, and on data with
    # one bit wrong: every one of the 72 bits read counts.
    rng = random.Random(seed)
    device = OneWireDevice(0x1234)
    bench = Bench(device)
    bus = OneWire(bench.transact)
    data = bytes(rng.randrange(256) for _ in range(8))
    assert bus.reset()
    bus.write(b"\xcc\x4e" + data)  # SKIP ROM, WRITE SCRATCHPAD
    assert bus.reset()
    bus.write(b"\xcc\xbe")  # SKIP ROM, READ SCRATCHPAD
    assert bus.read(9, crc=True) == data + bytes([onewire.crc8(data)])
    device.flip = rng.randrange(72)
    assert bus.reset()
    bus.write(b"\xcc\xbe")
    with pytest.raises(CrcError):
        bus.read(9, crc=True)


def test_crc_replies():
    # The first reply means nothing (here it covers the reset and the command
    # byte); a good CRC answers 0, a bad one 0x80.
    device = OneWireDevice(0x1234)
    device.scratchpad[:] = b"12345678"
    bench = Bench(device)
    read = onewire.CRC + onewire.touch(0xFF) * 9 + onewire.CRC
    reply = bench.transact(onewire.RESET + onewire.touch(0xCC) + onewire.touch(0xBE) + read, 14)
    assert reply[3] != 0 and reply[-1] == 0
    device.flip = 70
    reply = bench.transact(onewire.RESET + onewire.touch(0xCC) + onewire.touch(0xBE) + read, 14)
    assert reply[-1] == 0x80


def test_write_and_read_the_scratchpad():
    device = OneWireDevice(0x1234)
    bench = Bench(device)
    bus = OneWire(bench.transact)
    data = bytes([0x00, 0xFF, 0x4B, 0x46, 0x7F, 0x80, 0x01, 0xA5])
    assert bus.reset()
    bus.write(b"\xcc\x4e" + data)  # SKIP ROM, WRITE SCRATCHPAD
    assert device.scratchpad == data
    assert bus.reset()
    bus.write(b"\xcc\xbe")  # SKIP ROM, READ SCRATCHPAD
    back = bus.read(9)
    assert back[:8] == data
    assert onewire.crc8(back[:8]) == back[8]


def test_match_rom_picks_one_device():
    a, b = OneWireDevice(0xAAAA), OneWireDevice(0xBBBB)
    a.scratchpad[:] = b"aaaaaaaa"
    b.scratchpad[:] = b"bbbbbbbb"
    bench = Bench(a, b)
    bus = OneWire(bench.transact)
    for device in (b, a):
        assert bus.reset()
        bus.write(b"\x55" + device.rom + b"\xbe")  # MATCH ROM, READ SCRATCHPAD
        assert bus.read(8) == bytes(device.scratchpad)


def test_search_finds_every_device():
    serials = [0x0000_0000_0001, 0x0000_0000_0003, 0x8000_0000_0001, 0x7FFF_FFFF_FFFF, 0x0000_0000_0002]
    devices = [OneWireDevice(s) for s in serials]
    bench = Bench(*devices)
    found = OneWire(bench.transact).search()
    assert sorted(found) == sorted(d.rom for d in devices)
    assert len(found) == len(devices)


@pytest.mark.parametrize("rise_us", [0, 8])
def test_a_bus_that_is_slow_to_rise(rise_us):
    # 8 us is about 4.7k and 1.4 nF, a long cable. A 1 is let go at 6 us and
    # read at 14, and the 10 us of recovery leaves the bus high for 2 us
    # between slots; the 6 us it had before failed beyond 5 us.
    devices = [OneWireDevice(s, hold_us=15) for s in (0x0001, 0x8003)]
    bench = Bench(*devices, rise_us=rise_us)
    bus = OneWire(bench.transact)
    assert sorted(bus.search()) == sorted(d.rom for d in devices)
    assert bus.reset()
    bus.write(b"\x55" + devices[1].rom + b"\xbe")  # MATCH ROM, READ SCRATCHPAD
    assert bus.read(9, crc=True)[:8] == bytes(devices[1].scratchpad)


def test_search_with_one_device_and_with_none():
    device = OneWireDevice(0x5A5A)
    assert OneWire(Bench(device).transact).search() == [device.rom]
    assert OneWire(Bench().transact).search() == []


def test_slot_timing():
    bench = Bench(OneWireDevice(1))
    bench.transact(onewire.touch(0b10, 2), 1)
    lows, highs, level, run = [], [], 1, 0
    bench.emu.host_write(onewire.touch(0b10, 2))
    for _ in range(100):
        bench.tick()
        now = 0 if uio_drive(bench.emu, DQ) == 0 else 1
        if now == level:
            run += 1
        else:
            (lows if level == 0 else highs).append(run * TICK_US)
            level, run = now, 1
    assert lows == [62, 6], "a 0 is low for 62 us, a 1 for 6 us"
    assert highs[1] == 10, "10 us of recovery between slots (highs[0] is the idle bus before them)"
