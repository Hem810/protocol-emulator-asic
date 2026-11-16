import pytest

from pemu import host
from pemu.isa import Program


def test_load_writes_settings_then_program():
    prog = Program(
        [0x1234, 0xABCD], clkdiv=0x0203, msb_first=True, opendrain=0x0C, side_pin=10, escape_pin=11, escape_addr=1
    )
    assert host.load(prog) == bytes(
        [host.REG_CLKDIV_L, 0x02, 0x02, 0x1A, 0x0C, 0x0B, 0x01, 0x01, 0x00, 0x12, 0x34, 0xAB, 0xCD]
    )


def test_load_defaults():
    assert host.load(Program([0x0000])) == bytes([host.REG_CLKDIV_L] + [0] * 10)


@pytest.mark.parametrize("size", [0, host.PROG_SIZE + 1])
def test_load_rejects_programs_that_do_not_fit(size):
    with pytest.raises(ValueError):
        host.load(Program([0] * size))


def test_read_and_write_transactions():
    assert host.write(host.REG_FIFO, b"\x01\x02") == bytes([0x0B, 0x01, 0x02])
    assert host.read(host.REG_FIFO, 2) == bytes([0x8B, 0x00, 0x00])


def test_parse_status():
    status = host.parse_status(0b1_011_0_100)
    assert (status.run, status.rx_level, status.tx_level, status.tx_room, status.flagged) == (True, 3, 4, 0, False)
    assert host.parse_status(0b0_000_1_000).flagged
