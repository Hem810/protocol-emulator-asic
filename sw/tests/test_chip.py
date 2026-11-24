"""The chip model: four engines sharing program memory and pins behind the host registers."""

import pytest

from pemu import host
from pemu.asm import assemble
from pemu.chip import Chip
from pemu.isa import BLOCK_SIZE, NUM_BLOCKS, NUM_ENGINES, relocate

ECHO = assemble("loop: pull\nmov isr, osr\npush\njmp loop")


def do(chip: Chip, *transactions: bytes) -> list[bytes]:
    return [chip.transact(t) for t in transactions]


def start(chip: Chip, *engines: int) -> None:
    do(chip, host.write(host.REG_CTRL, host.ctrl(start=engines)))


def load(chip: Chip, layout: host.Layout, engine: int, prog) -> None:
    do(chip, *layout.load(engine, prog))


def echo(chip: Chip, engine: int, data: bytes) -> bytes:
    do(chip, host.write(host.REG_FIFO, data, engine=engine))
    chip.run(40)
    level = chip.status(engine).rx_level
    return do(chip, host.read(host.REG_FIFO, level, engine=engine))[0][1:]


@pytest.mark.parametrize("block", range(NUM_BLOCKS))
@pytest.mark.parametrize("engine", range(NUM_ENGINES))
def test_a_program_runs_on_any_engine_from_any_block(engine, block):
    chip = Chip()
    owners = [engine if b == block else 0 for b in range(NUM_BLOCKS)]
    prog = relocate(ECHO, block * BLOCK_SIZE)
    do(chip, host.blocks(owners), *host.load(prog, engine))
    start(chip, engine)
    assert echo(chip, engine, b"\x01\xfe\x5a") == b"\x01\xfe\x5a"
    assert chip.owners == owners


def test_four_programs_at_once_each_with_its_own_fifos():
    chip, layout = Chip(), host.Layout()
    for engine in range(NUM_ENGINES):
        load(chip, layout, engine, ECHO)
    start(chip, 0, 1, 2, 3)
    for engine in range(NUM_ENGINES):
        do(chip, host.write(host.REG_FIFO, bytes([engine, 0x10 + engine]), engine=engine))
    chip.run(40)
    assert host.parse_summary(chip.summary()).rx_ready == 0b1111
    for engine in range(NUM_ENGINES):
        assert do(chip, host.read(host.REG_FIFO, 2, engine=engine))[0][1:] == bytes([engine, 0x10 + engine])
    assert chip.summary() == 0


def test_settings_read_back_and_are_locked_while_their_engine_runs():
    chip, layout = Chip(), host.Layout()
    prog = assemble((__import__("pathlib").Path(__file__).parent.parent / "programs" / "i2c_target.s").read_text())
    load(chip, layout, 1, prog)
    placed = layout.programs[1]
    expected = host.settings(placed)
    read_back = host.read(host.REG_CLKDIV_L, 13, engine=1)
    assert list(do(chip, read_back)[0][1:]) == expected

    start(chip, 1)
    do(chip, host.write(host.REG_CLKDIV_L, [9] * 13, engine=1))
    assert list(do(chip, read_back)[0][1:]) == expected
    # Another engine's settings are not locked by engine 1 running.
    do(chip, host.write(host.REG_CLKDIV_L, [9, 0, 0x1F, 0xFF, 0x1F], engine=2))
    assert list(do(chip, host.read(host.REG_CLKDIV_L, 5, engine=2))[0][1:]) == [9, 0, 0x1F, 0xFF, 0x0F]


def test_ctrl_starts_and_halts_only_the_engines_it_names():
    chip, layout = Chip(), host.Layout()
    for engine in range(NUM_ENGINES):
        load(chip, layout, engine, ECHO)
    start(chip, 1, 3)
    assert do(chip, host.read(host.REG_CTRL, 1))[0][1] == 0b1010
    start(chip, 0)
    do(chip, host.write(host.REG_CTRL, host.ctrl(stop=[3])))
    assert do(chip, host.read(host.REG_CTRL, 1))[0][1] == 0b0011
    assert [chip.status(e).run for e in range(NUM_ENGINES)] == [True, True, False, False]


def test_engines_started_together_tick_together():
    chip, layout = Chip(), host.Layout()
    for engine, pin in ((0, "uo1"), (1, "uo2"), (2, "uo3")):
        load(chip, layout, engine, assemble(f".clkdiv 3\nloop: pin toggle, {pin} [2]\njmp loop"))
    start(chip, 0, 1)
    chip.run(5)
    start(chip, 2)
    waves = {1: [], 2: [], 3: []}
    for _ in range(200):
        chip.clock()
        for pin in waves:
            waves[pin].append((chip.uo_out >> pin) & 1)
    assert waves[1] == waves[2], "started by one write: in step"
    assert waves[1] != waves[3], "started later: not in step"
    assert sum(a != b for a, b in zip(waves[1], waves[1][1:])) == 200 // 12  # a toggle every 4 ticks of 3 clocks


def test_program_words_for_a_running_engines_blocks_are_dropped():
    chip, layout = Chip(), host.Layout()
    load(chip, layout, 0, ECHO)  # block 0
    layout.place(1, ECHO)  # block 1, for engine 1
    do(chip, host.blocks(layout.owners()))
    start(chip, 0)
    before = list(chip.memory)

    do(chip, host.write(host.REG_PROG_ADDR, [2, 0xFF, 0xFF, 0xEE, 0xEE]))
    assert chip.memory == before and chip.prog_addr == 2, "engine 0 is running: nothing written, the address stays"
    do(chip, host.write(host.REG_PROG_ADDR, [BLOCK_SIZE, 0x12, 0x34, 0x56]))
    assert chip.memory[BLOCK_SIZE] == 0x1234, "engine 1 is halted, so its block can be written"
    assert chip.memory[BLOCK_SIZE + 1] is None, "half an instruction is dropped at the end of a transaction"
    assert do(chip, host.read(host.REG_PROG_ADDR, 1))[0][1] == BLOCK_SIZE + 1
    assert echo(chip, 0, b"\x77") == b"\x77"


def test_running_into_another_engines_block_is_an_error():
    chip = Chip()
    do(chip, *host.load(ECHO, engine=0))  # block 0, which belongs to engine 0
    do(chip, *host.load(ECHO, engine=1))
    start(chip, 1)
    with pytest.raises(ValueError, match="belongs to engine 0"):
        chip.run(5)


def test_a_program_can_span_blocks():
    lines = [f"set x, {i % 128}" for i in range(99)] + ["set y, 99"]
    prog = relocate(assemble("\n".join(lines)), 4 * BLOCK_SIZE + 20)  # blocks 4 to 7
    chip = Chip()
    do(chip, host.blocks([0, 0, 0, 0, 3, 3, 3, 3]), *host.load(prog, engine=3))
    start(chip, 3)
    engine = chip.engines[3]
    chip.run(100)
    assert (engine.x, engine.y, engine.pc) == (98, 99, prog.origin), "the pc wraps back to the start"
    chip.run(1)
    assert engine.x == 0


def test_outputs_are_shared_between_engines():
    chip, layout = Chip(), host.Layout()
    load(chip, layout, 0, assemble(".opendrain uio0\npin high, uo1\npin high, uio0\npin high, uio1\nh: jmp h"))
    load(chip, layout, 1, assemble(".opendrain uio0\npin low, uo1\npin low, uio0\npin low, uio2\nh: jmp h"))
    start(chip, 0, 1)
    chip.run(5)
    assert chip.uo_out == 0b10, "an output is high if any engine drives it high"
    assert chip.uio_oe == 0b111
    assert chip.uio_out == 0b010, "the open-drain pin is low: engine 1 pulls it, engine 0 lets go"
    do(chip, host.write(host.REG_CTRL, host.ctrl(stop=[1])))
    chip.run(1)
    assert (chip.uio_oe, chip.uio_out) == (0b010, 0b010), "a halted engine lets go of its pins"


def test_an_engine_sees_another_engines_output_on_the_next_clock():
    chip, layout = Chip(), host.Layout()
    load(chip, layout, 0, assemble("pin high, uio5 [5]\npin low, uio5\nh: jmp h"))
    load(chip, layout, 1, assemble("wait 1, uio5\nflag 0\nwait 0, uio5\nflag 1\nh: jmp h"))
    start(chip, 0, 1)
    seen = []
    for _ in range(12):
        chip.clock()
        seen.append(chip.engines[1].flags)
    # Engine 0 drives the pin on clock 1 and lets it fall on clock 7. Engine 1's
    # waits see each change on the next clock, and its flags follow a clock later.
    assert seen == [0, 0, 1, 1, 1, 1, 1, 1, 3, 3, 3, 3]


def test_fifo_limits_clear_and_flags_per_engine():
    chip, layout = Chip(), host.Layout()
    for engine in (1, 2):
        load(chip, layout, engine, ECHO)
    do(chip, host.write(host.REG_FIFO, b"\x11\x22\x33\x44\x55\x66", engine=2))  # only four fit
    assert chip.status(2) == host.Status(run=False, rx_level=0, tx_level=4)
    assert do(chip, host.read(host.REG_FIFO, 2, engine=2))[0] == b"\x00\x00\x00", "nothing to read: zeros"

    load(chip, layout, 0, assemble("flag 2\nflag 0\nh: jmp h"))
    start(chip, 0, 1, 2)
    do(chip, host.write(host.REG_FIFO, b"\x99", engine=1))
    chip.run(30)
    assert host.parse_summary(chip.summary()) == host.Summary(rx_ready=0b110, flagged=0b001)
    assert do(chip, host.read(host.REG_FLAGS, 1, engine=0))[0][1] == 0b0101
    do(chip, host.write(host.REG_FLAGS, [0b0001], engine=0))
    assert chip.engines[0].flags == 0b0100
    do(chip, host.write(host.REG_CLEAR, [0b0101]))  # engines 0 and 2
    assert host.parse_summary(chip.summary()) == host.Summary(rx_ready=0b010, flagged=0)


def test_a_flag_set_on_the_edge_the_host_clears_it_stays_set():
    chip = Chip()
    do(chip, *host.load(assemble("flag 1\nh: jmp h")))
    start(chip, 0)
    chip.clock(("write", 0, host.REG_FLAGS, 0b0010))  # the edge where `flag 1` runs
    assert chip.engines[0].flags == 0b0010
    chip.clock(("write", 0, host.REG_FLAGS, 0b0010))
    assert chip.engines[0].flags == 0


def test_a_write_to_a_full_fifo_is_dropped_even_as_the_program_pulls():
    chip = Chip()
    do(chip, *host.load(assemble("pull\nh: jmp h")))
    do(chip, host.write(host.REG_FIFO, b"\x01\x02\x03\x04"))
    start(chip, 0)
    chip.clock(("write", 0, host.REG_FIFO, 0x05))  # `pull` takes a byte on this edge
    assert list(chip.engines[0].tx_fifo) == [2, 3, 4]
    chip.clock(("write", 0, host.REG_FIFO, 0x06))
    assert list(chip.engines[0].tx_fifo) == [2, 3, 4, 6]


def test_a_read_takes_the_byte_that_was_there_before_the_edge():
    chip = Chip()
    do(chip, *host.load(assemble("set x, 5\nmov isr, x\npush\nh: jmp h")))
    start(chip, 0)
    chip.run(2)
    assert chip.clock(("read", 0, host.REG_FIFO)) == 0, "the push happens on this edge"
    assert chip.status(0).rx_level == 1
    assert chip.clock(("read", 0, host.REG_FIFO)) == 5
    assert chip.status(0).rx_level == 0


def test_id_and_the_summary_byte():
    chip = Chip()
    assert do(chip, host.read(host.REG_ID, 3)) == [bytes([0x00, host.ID, host.ID, host.ID])]
