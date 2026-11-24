import pytest

from pemu import host
from pemu.isa import BLOCK_SIZE, PROG_SIZE, Program


def test_command_byte_carries_the_engine():
    assert host.write(host.REG_FIFO, b"\x01\x02", engine=2) == bytes([0x41, 0x01, 0x02])
    assert host.read(host.REG_FIFO, 2, engine=3) == bytes([0xE1, 0x00, 0x00])
    assert host.read(host.REG_ID, 1) == bytes([0x9F, 0x00])
    with pytest.raises(ValueError):
        host.write(host.REG_FIFO, b"", engine=4)


def test_ctrl_names_only_the_engines_it_changes():
    assert host.ctrl(start=[0, 2]) == [0b0101_0101]
    assert host.ctrl(stop=[1]) == [0b0010_0000]
    assert host.ctrl(start=[3], stop=[0]) == [0b1001_1000]
    with pytest.raises(ValueError):
        host.ctrl(start=[1], stop=[1])


def test_load_writes_the_program_where_it_sits_then_the_settings():
    prog = Program(
        [0x1234, 0xABCD],
        clkdiv=0x0203,
        msb_first=True,
        opendrain=0x0C,
        side_pin=10,
        escape_pin=11,
        escape_addr=0x41,
        origin=0x40,
        timeout=17,
        crc_poly=0xA001,
        crc_check=0xB001,
    )
    words, settings = host.load(prog, engine=1)
    assert words == bytes([host.REG_PROG_ADDR, 0x40, 0x12, 0x34, 0xAB, 0xCD])
    assert settings == bytes([0x20 | host.REG_CLKDIV_L, 0x02, 0x02, 0x1A, 0x0C, 0x0B, 0x41, 0x40, 0x41,
                              0x01, 0xA0, 0x01, 0xB0, 17])


def test_load_defaults():
    assert host.load(Program([0x0000]))[1] == bytes([host.REG_CLKDIV_L] + [0] * 13)  # timeout 0 is 256


@pytest.mark.parametrize("size", [0, PROG_SIZE + 1])
def test_load_rejects_programs_that_do_not_fit(size):
    with pytest.raises(ValueError):
        host.load(Program([0] * size))


def test_blocks_packs_two_bits_per_block():
    assert host.blocks([0, 1, 2, 3, 3, 2, 1, 0]) == bytes([host.REG_BLOCKS_LO, 0b11_10_01_00, 0b00_01_10_11])
    with pytest.raises(ValueError):
        host.blocks([0] * 7)


def test_parse_status_and_summary():
    status = host.parse_status(0b1_011_0_100)
    assert (status.run, status.rx_level, status.tx_level, status.tx_room, status.flagged) == (True, 3, 4, 0, False)
    assert host.parse_status(0b0_000_1_000).flagged
    assert host.parse_summary(0b0100_1001) == host.Summary(rx_ready=0b1001, flagged=0b0100)


def test_registers_that_stay_put():
    assert [reg for reg in range(32) if host.stays_put(reg)] == [host.REG_FIFO] + list(range(host.REG_PROG_DATA, 32))


# --- placing programs ----------------------------------------------------------


def program(size: int) -> Program:
    return Program([0x0000] * size)


def test_layout_gives_each_program_whole_blocks_in_order():
    layout = host.Layout()
    assert layout.place(2, program(63)).origin == 0
    assert layout.place(0, program(1)).origin == 2 * BLOCK_SIZE
    assert layout.place(1, program(32)).origin == 3 * BLOCK_SIZE
    assert layout.owners() == [2, 2, 0, 1, 0, 0, 0, 0]


def test_layout_reuses_an_engines_blocks_and_fills_gaps():
    layout = host.Layout()
    layout.place(0, program(10))
    layout.place(1, program(10))
    layout.place(0, program(40))  # engine 0 gives up block 0 and needs two
    assert layout.programs[0].blocks == range(2, 4)
    assert layout.place(2, program(32)).origin == 0  # block 0 is free again


def test_layout_runs_out_of_room():
    layout = host.Layout()
    layout.place(0, program(190))  # six blocks
    layout.place(1, program(32))
    with pytest.raises(ValueError, match="no room"):
        layout.place(2, program(33))
    layout.place(2, program(24))


def test_layout_load_halts_clears_and_hands_over_the_blocks():
    layout = host.Layout()
    layout.place(0, program(40))
    steps = layout.load(3, program(5))
    assert steps[0] == host.write(host.REG_CTRL, host.ctrl(stop=[3]))
    assert steps[1] == host.write(host.REG_CLEAR, [0b1000])
    assert steps[2] == host.blocks([0, 0, 3, 0, 0, 0, 0, 0])
    assert steps[3][:2] == bytes([host.REG_PROG_ADDR, 2 * BLOCK_SIZE])
