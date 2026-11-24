from pathlib import Path

import pytest

from pemu import isa
from pemu.asm import AsmError, assemble
from pemu.emu import Emu
from pemu.isa import Instr

PROGRAMS = Path(__file__).resolve().parent.parent / "programs"


# --- encoding and assembler ----------------------------------------------


def test_encode_decode_round_trip():
    for op in range(1, 8):
        for side in range(3):
            for delay in (0, 5, 7):
                for arg in (0, 0x5A, 0xFF):
                    ins = Instr(op, arg, delay=delay, side=side)
                    assert isa.decode(isa.encode(ins)) == ins
    for cond in (0, 5, 16, 31):
        for target in (0, 0xA5, 0xFF):
            ins = Instr(isa.OP_JMP, target, cond=cond)
            assert isa.decode(isa.encode(ins)) == ins


def test_assemble_fields():
    prog = assemble(
        """
        .clkdiv 3
        .order msb
        .opendrain uio2 uio3
        .side uio2
        top:  set y, 127
              wait 1, ui3        side high [2]
              pin float, uio0
              mov x, osr         side low
              pull
              push               [7]
              jmp ydec, top
              jmp pin uio3, top
              jmp top
        """
    )
    assert (prog.clkdiv, prog.msb_first, prog.opendrain, prog.side_pin) == (3, True, 0b1100, 10)
    assert [isa.decode(w) for w in prog.words] == [
        Instr(isa.OP_SET, (1 << 7) | 127),
        Instr(isa.OP_WAIT, (1 << 7) | 3, delay=2, side=isa.SIDE_HIGH),
        Instr(isa.OP_PIN, (2 << 6) | 8),
        Instr(isa.OP_MISC, (isa.MISC_MOV << 4) | (0 << 2) | 3, side=isa.SIDE_LOW),
        Instr(isa.OP_MISC, isa.MISC_PULL << 4),
        Instr(isa.OP_MISC, isa.MISC_PUSH << 4, delay=7),
        Instr(isa.OP_JMP, 0, cond=4),
        Instr(isa.OP_JMP, 0, cond=isa.COND_PIN | 11),
        Instr(isa.OP_JMP, 0, cond=0),
    ]


def test_assemble_defaults():
    prog = assemble("pull")
    assert (prog.clkdiv, prog.msb_first, prog.opendrain, prog.side_pin) == (1, False, 0, None)


@pytest.mark.parametrize(
    "source",
    [
        "bogus x",
        "jmp nowhere",
        "set x, 128",
        "pull [8]",
        "out ui0",  # ui pins are inputs
        "out uo7",  # the host interface's MISO
        ".side 7",
        "pin float, uo0",  # only uio pins can float
        "a:\na:\npull",
        "pull\n" * 257,
        "pull side low",  # no .side pin
        ".side uo0\na: jmp a side low",  # jmp has no side-set
        "a: jmp a [1]",  # jmp has no delay
        ".opendrain uo0",  # only uio pins can be open drain
        ".order middle",
        ".clkdiv 0",
        ".clkdiv 65537",
        "mov x, pc",
        "set isr, 1",
        ".side uo0\npull side up",
    ],
)
def test_assemble_errors(source):
    with pytest.raises(AsmError):
        assemble(source)


def test_jump_target_must_be_an_instruction():
    assemble("pull\nend: jmp end")
    with pytest.raises(AsmError):
        assemble("jmp end\nend:")


# --- emulator: one behaviour per test ------------------------------------


def test_jmp_xdec_loop_count():
    # x = 3 runs the loop body 4 times.
    emu = Emu(assemble("set x, 3\nloop: pin toggle, uo0\njmp xdec, loop\nhalt: jmp halt"))
    emu.run(50)
    assert emu.uo_out & 1 == 0  # toggled an even number of times
    assert emu.x == 0xFF  # decremented once more on the fall-through


def test_wait_stalls_until_pin():
    emu = Emu(assemble("wait 1, ui0\npin high, uo1\nhalt: jmp halt"))
    emu.run(10)
    assert emu.uo_out == 0
    emu.ui_in = 1
    emu.run(2)
    assert emu.uo_out == 0b10


@pytest.mark.parametrize("order", ["lsb", "msb"])
def test_in_assembles_a_byte_in_arrival_order(order):
    emu = Emu(assemble(f".order {order}\nset x, 7\nbit: in ui0\njmp xdec, bit\npush\nhalt: jmp halt"))
    emu.tick()  # set
    first_to_last = range(8) if order == "lsb" else range(7, -1, -1)
    for i in first_to_last:
        emu.ui_in = (0xA6 >> i) & 1
        emu.run(2)  # in + jmp
    emu.run(2)
    assert emu.host_read() == b"\xa6"


@pytest.mark.parametrize("order, expected", [("lsb", [0, 1, 1, 0, 0, 1, 0, 1]), ("msb", [1, 0, 1, 0, 0, 1, 1, 0])])
def test_out_shift_order(order, expected):
    emu = Emu(assemble(f".order {order}\npull\nset x, 7\nbit: out uo0\njmp xdec, bit\nhalt: jmp halt"))
    emu.host_write(b"\xa6")
    emu.run(2)  # pull, set
    seen = []
    for _ in range(8):
        emu.tick()  # out
        seen.append(emu.uo_out & 1)
        emu.tick()  # jmp
    assert seen == expected


def test_jmp_osr_branches_on_host_data():
    source = """
        .order msb
              pull
              jmp osr, a
        n1:   jmp osr, b
        n2:   jmp osr, c
        halt: jmp halt
        a:    pin high, uo0
              jmp n1
        b:    pin high, uo1
              jmp n2
        c:    pin high, uo2
              jmp halt
    """
    for flags, pins in ((0b10100000, 0b101), (0b01000000, 0b010), (0b00011111, 0b000)):
        emu = Emu(assemble(source))
        emu.host_write(bytes([flags]))
        emu.run(20)
        assert emu.uo_out == pins


def test_mov_loads_a_loop_count_from_the_host():
    emu = Emu(assemble("pull\nmov y, osr\nloop: pin toggle, uo0\njmp ydec, loop\nhalt: jmp halt"))
    emu.host_write(bytes([200]))  # more than `set` can express
    emu.run(2 + 2 * 201 + 5)
    assert emu.uo_out & 1 == 1  # toggled 201 times
    assert emu.y == 0xFF


def test_mov_to_isr_returns_a_register():
    emu = Emu(assemble("set x, 99\nmov isr, x\npush\nhalt: jmp halt"))
    emu.run(5)
    assert emu.host_read() == bytes([99])


def test_jmp_pin_selects_any_input():
    source = "top: jmp pin ui5, hit\njmp top\nhit: pin high, uo0\nhalt: jmp halt"
    emu = Emu(assemble(source))
    emu.ui_in = 0xFF & ~(1 << 5)  # every pin but ui5
    emu.run(10)
    assert emu.uo_out == 0
    emu.ui_in = 1 << 5
    emu.run(3)
    assert emu.uo_out == 1


def test_side_set_applies_with_the_instruction_even_when_stalled():
    emu = Emu(assemble(".side uo3\npin high, uo0 side high [1]\nwait 1, ui0 side low\nhalt: jmp halt"))
    emu.tick()
    assert emu.uo_out == 0b1001  # the pin write and the side-set land together
    emu.tick()  # delay
    assert emu.uo_out == 0b1001
    emu.tick()  # wait stalls, but its side-set still happens
    assert emu.uo_out == 0b0001
    assert emu.pc == 1


def test_side_set_reads_pins_before_it_writes():
    # `in` must see the level from before this tick's side-set.
    emu = Emu(assemble(".order msb\n.side uio0\npin high, uio0\nin uio0 side low\nin uio0\npush\nhalt: jmp halt"))
    emu.run(4)
    assert emu.host_read() == bytes([0b10])


def test_open_drain_pin_releases_instead_of_driving_high():
    emu = Emu(assemble(".opendrain uio1\npin low, uio1\npin high, uio1\npin toggle, uio1\npin toggle, uio1\nhalt: jmp halt"))
    bit = 1 << 1
    emu.tick()
    assert emu.uio_oe & bit and not emu.uio_out & bit  # driving low
    emu.tick()
    assert not emu.uio_oe & bit  # released, not driven high
    emu.tick()
    assert emu.uio_oe & bit and not emu.uio_out & bit
    emu.tick()
    assert not emu.uio_oe & bit
    # A released pin reads whatever is on the bus.
    emu.uio_in = bit
    assert emu.read_pin(9) == 1


def test_open_drain_applies_to_out():
    emu = Emu(assemble(".opendrain uio1\npull\nout uio1\nout uio1\nhalt: jmp halt"))
    emu.host_write(b"\x02")  # lsb first: 0 then 1
    emu.run(2)
    assert emu.uio_oe & 0b10 and not emu.uio_out & 0b10
    emu.tick()
    assert not emu.uio_oe & 0b10


# --- programs -------------------------------------------------------------


def test_uart_tx_program():
    prog = assemble((PROGRAMS / "uart_tx.s").read_text())
    emu = Emu(prog)
    message = b"Hi\x00\xff\x55"
    emu.host_write(message)

    tx_pin = 4
    trace = []
    for _ in range(len(message) * 10 * 8 + 40):
        emu.tick()
        trace.append((emu.uo_out >> tx_pin) & 1)

    # Decode: 8 ticks per bit, sample mid-bit.
    received = []
    t = 0
    while len(received) < len(message):
        while trace[t] == 1:
            t += 1
        assert trace[t : t + 8] == [0] * 8, "start bit must last exactly 8 ticks"
        byte = 0
        for bit in range(8):
            window = trace[t + 8 * (bit + 1) : t + 8 * (bit + 2)]
            assert len(set(window)) == 1, "data bit must be stable for 8 ticks"
            byte |= window[0] << bit
        assert trace[t + 72 : t + 80] == [1] * 8, "stop bit must last at least 8 ticks"
        received.append(byte)
        t += 72

    assert bytes(received) == message
    # Baud rate within the usual +/-2% UART tolerance at 50 MHz.
    baud = 50_000_000 / prog.clkdiv / 8
    assert abs(baud - 115200) / 115200 < 0.02


# --- v2: what receive-side firmware needed ------------------------------------


def test_assemble_v2_fields():
    prog = assemble(
        """
        .escape uio0, out
        top:  wait 1, ui3 escape high [2]
              wait 0, uio3 escape low
              peek
              flag 3
              jmp xney, top
              jmp empty, top
        out:  jmp top
        """
    )
    assert (prog.escape_pin, prog.escape_addr) == (8, 6)
    assert [isa.decode(w) for w in prog.words] == [
        Instr(isa.OP_WAIT, 0x80 | 0x40 | 0x20 | 3, delay=2),
        Instr(isa.OP_WAIT, 0x40 | 11),
        Instr(isa.OP_MISC, isa.MISC_PEEK << 4),
        Instr(isa.OP_MISC, (isa.MISC_FLAG << 4) | 3),
        Instr(isa.OP_JMP, 0, cond=6),
        Instr(isa.OP_JMP, 0, cond=7),
        Instr(isa.OP_JMP, 0, cond=0),
    ]


@pytest.mark.parametrize(
    "source",
    [
        "wait 1, ui0 escape high",  # no .escape
        ".escape ui0, nowhere\npull",
        ".escape ui0, a\na: pull escape high",  # only wait can escape
        ".escape ui0, a\na: wait 1, ui1 escape up",
        "flag 4",
        "peek x",
    ],
)
def test_assemble_v2_errors(source):
    with pytest.raises(AsmError):
        assemble(source)


def test_jmp_xney_compares_two_registers():
    source = "pull\nmov x, osr\npull\nmov y, osr\njmp xney, differ\npin high, uo0\nhalt: jmp halt\ndiffer: pin high, uo1\njmp halt"
    for pair, pins in ((b"\x50\x50", 0b01), (b"\x50\x51", 0b10), (b"\x00\xff", 0b10)):
        emu = Emu(assemble(source))
        emu.host_write(pair)
        emu.run(10)
        assert emu.uo_out == pins


def test_jmp_empty_lets_a_program_carry_on_without_data():
    emu = Emu(assemble("top: jmp empty, idle\npull\npin toggle, uo0\njmp top\nidle: pin toggle, uo1\njmp top"))
    emu.run(6)  # nothing queued: the idle branch runs twice
    assert emu.uo_out == 0b00  # uo1 toggled twice, uo0 not at all
    emu.host_write(b"\x01")
    emu.run(4)
    assert emu.uo_out & 1 == 1 and not emu.tx_fifo


def test_peek_leaves_the_byte_in_the_fifo():
    emu = Emu(assemble("peek\nmov x, osr\npeek\nmov y, osr\npull\npeek\nhalt: jmp halt"))
    emu.run(3)
    assert emu.pc == 0, "peek stalls while the fifo is empty"
    emu.host_write(b"\x5a\x66")
    emu.run(6)
    assert (emu.x, emu.y, emu.osr) == (0x5A, 0x5A, 0x66)
    assert list(emu.tx_fifo) == [0x66]


def test_wait_escape_jumps_when_the_escape_pin_is_at_its_level():
    source = """
        .escape ui1, gave_up
        wait 1, ui0 escape high [3]
        pin high, uo0
        halt: jmp halt
        gave_up: pin high, uo1
        jmp halt
    """
    emu = Emu(assemble(source))
    emu.run(5)
    assert emu.pc == 0, "neither pin is high: the wait stalls"
    emu.ui_in = 0b10
    emu.run(2)  # escapes at once, without the wait's delay
    assert emu.uo_out == 0b10

    # The pin being waited for wins if both are true on the same tick.
    emu = Emu(assemble(source))
    emu.ui_in = 0b11
    emu.run(6)
    assert emu.uo_out == 0b01


def test_wait_escape_level_low():
    emu = Emu(assemble(".escape ui1, out\nwait 1, ui0 escape low\nhalt: jmp halt\nout: pin high, uo0\njmp halt"))
    emu.ui_in = 0b10
    emu.run(3)
    assert emu.pc == 0
    emu.ui_in = 0b00
    emu.run(2)
    assert emu.uo_out == 1


def test_flag_sets_sticky_bits_for_the_host():
    emu = Emu(assemble("flag 0\nflag 2\nhalt: jmp halt"))
    emu.run(1)
    assert emu.flags == 0b0001
    emu.run(3)
    assert emu.flags == 0b0101


def test_defines_given_to_the_assembler_replace_the_programs_own():
    source = ".side uo1\n.define EDGE high\n.define LEVEL 1\nwait LEVEL, ui0 side EDGE\nhalt: jmp halt"
    assert isa.decode(assemble(source).words[0]) == Instr(isa.OP_WAIT, isa.WAIT_LEVEL | 0, side=isa.SIDE_HIGH)
    replaced = assemble(source, {"EDGE": "low", "LEVEL": "low"})
    assert isa.decode(replaced.words[0]) == Instr(isa.OP_WAIT, 0, side=isa.SIDE_LOW)
    with pytest.raises(AsmError, match="no .define for EGDE"):
        assemble(source, {"EGDE": "low"})
    with pytest.raises(AsmError, match="expected a level"):
        assemble(source, {"EDGE": "2"})


# --- v4: WATCH, `in timeout` and the CRC unit -----------------------------

WATCH = """
.timeout {timeout}
        watch ui0
        jmp timeout, gave_up
        pin high, uo0       ; saw a change
halt:   jmp halt
gave_up: pin high, uo1
        jmp halt
"""


def watch_emu(timeout: int) -> Emu:
    return Emu(assemble(WATCH.format(timeout=timeout)))


@pytest.mark.parametrize("timeout", [1, 2, 5, 21, 256])
def test_watch_gives_up_on_its_timeout_tick(timeout):
    emu = watch_emu(timeout)
    emu.run(timeout - 1)
    assert emu.pc == 0, "still watching"
    emu.run(1)
    assert emu.pc == 1 and emu.timed_out
    emu.run(2)
    assert emu.uo_out == 0b10


def test_watch_ends_on_the_tick_its_pin_changes():
    emu = watch_emu(10)
    emu.run(3)
    emu.ui_in = 1
    emu.run(1)  # the fourth tick sees it
    assert emu.pc == 1 and not emu.timed_out
    emu.run(2)
    assert emu.uo_out == 0b01


def test_watch_takes_the_level_on_its_first_tick_as_the_one_to_leave():
    emu = watch_emu(10)
    emu.ui_in = 1  # already high when the watch starts: not a change
    emu.run(9)
    assert emu.pc == 0
    emu.ui_in = 0
    emu.run(1)  # the tenth tick: a change on the tick it would give up still counts
    assert emu.pc == 1 and not emu.timed_out


def test_watch_takes_its_delay_after_it_ends():
    emu = Emu(assemble(".timeout 3\nwatch ui0 [2]\npin high, uo0\nhalt: jmp halt"))
    emu.run(5)
    assert emu.uo_out == 0  # 3 ticks of watching, then 2 of delay
    emu.run(1)
    assert emu.uo_out == 1


def test_in_timeout_shifts_the_timed_out_bit():
    source = ".timeout 2\n.order msb\nwatch ui0\nin timeout\nwatch ui0\nin timeout\nhalt: jmp halt"
    emu = Emu(assemble(source))
    emu.run(3)  # gave up
    emu.run(1)
    emu.ui_in = 1
    emu.run(2)  # saw a change
    assert emu.isr == 0b10


def crc_reference(data: bytes, poly: int, init: int, msb_first: bool = False) -> int:
    crc = init
    for byte in data:
        for i in range(7, -1, -1) if msb_first else range(8):
            crc = isa.crc_step(crc, poly, (byte >> i) & 1)
    return crc


def test_crc_settings_match_the_standard_check_values():
    # Each CRC's catalogue check value: the CRC of the ASCII digits 1 to 9.
    data = b"123456789"
    assert crc_reference(data, 0xA001, isa.crc_ones(0xA001)) ^ 0xFFFF == 0xB4C8  # USB CRC16
    assert crc_reference(data, 0x14, isa.crc_ones(0x14)) ^ 0x1F == 0x19  # USB CRC5
    assert crc_reference(data, 0x8C, 0) == 0xA1  # 1-Wire CRC8
    can = crc_reference(data, 0x4CD1, 0, msb_first=True)
    assert int(f"{can:015b}"[::-1], 2) == 0x059E  # CAN CRC15, MSB first: the register holds it reversed


def test_a_crc_with_polynomial_1_is_parity():
    # x + 1: the register is one bit, flipped by every 1 that goes in.
    source = ".crc 1, 0\ncrc zero\n" + "in ui0\n" * 9 + "jmp crcok, even\nhalt: jmp halt\neven: pin high, uo0\njmp halt"
    for value in (0x000, 0x001, 0x155, 0x1FF, 0x0F0, 0x123):
        emu = Emu(assemble(source))
        emu.run(1)
        for i in range(9):
            emu.ui_in = (value >> i) & 1
            emu.run(1)
        emu.run(3)
        assert emu.crc == bin(value).count("1") % 2
        assert emu.uo_out == (1 - emu.crc)


def test_crc_ones_is_as_wide_as_the_polynomial():
    assert [isa.crc_ones(p) for p in (0xA001, 0x14, 0x8C, 0x4CD1, 1)] == [0xFFFF, 0x1F, 0xFF, 0x7FFF, 1]


def test_in_feeds_the_crc_and_crcok_checks_it():
    # A USB data packet's payload and CRC, received LSB first from all ones,
    # leave 0xB001 in the register; one bit wrong does not.
    payload = bytes([0x80, 0x06, 0x00, 0x01])
    crc = crc_reference(payload, 0xA001, 0xFFFF) ^ 0xFFFF
    packet = payload + crc.to_bytes(2, "little")
    bits = [(byte >> i) & 1 for byte in packet for i in range(8)]
    source = ".crc 0xA001, 0xB001\ncrc zero\ncrc ones\n" + "in ui0\n" * len(bits)
    source += "jmp crcok, good\nhalt: jmp halt\ngood: pin high, uo0\njmp halt"
    for flip in (None, 5, len(bits) - 1):
        emu = Emu(assemble(source))
        emu.run(2)
        assert emu.crc == 0xFFFF
        for i, bit in enumerate(bits):
            emu.ui_in = bit ^ (i == flip)
            emu.run(1)
        emu.run(3)
        assert (emu.crc == 0xB001) == (flip is None)
        assert emu.uo_out == (1 if flip is None else 0)


def test_in_timeout_feeds_the_crc_too():
    emu = Emu(assemble(".timeout 1\n.crc 0x8C, 0\nwatch ui0\nin timeout\nhalt: jmp halt"))
    emu.run(2)
    assert emu.crc == isa.crc_step(0, 0x8C, 1)


def test_assemble_v4_fields():
    prog = assemble(".timeout 21\n.crc 0xA001, 0xB001\ntop: watch uio0 [3]\nin timeout\ncrc zero\ncrc ones\njmp timeout, top\njmp crcok, top")
    assert (prog.timeout, prog.crc_poly, prog.crc_check) == (21, 0xA001, 0xB001)
    assert [isa.decode(w) for w in prog.words] == [
        Instr(isa.OP_WATCH, 8, delay=3),
        Instr(isa.OP_IN, isa.IN_TIMEOUT),
        Instr(isa.OP_MISC, isa.MISC_CRC << 4),
        Instr(isa.OP_MISC, (isa.MISC_CRC << 4) | isa.CRC_ONES),
        Instr(isa.OP_JMP, 0, cond=8),
        Instr(isa.OP_JMP, 0, cond=9),
    ]
    defaults = assemble("pull")
    assert (defaults.timeout, defaults.crc_poly, defaults.crc_check) == (256, 0, 0)


@pytest.mark.parametrize(
    "source",
    [
        ".timeout 0",
        ".timeout 257",
        ".crc 0, 0",
        ".crc 0x10000, 0",
        ".crc 0x14, 0x20",  # a check value wider than the polynomial
        "crc both",
        "watch uo0",  # an output
        "watch",
    ],
)
def test_assemble_v4_errors(source):
    with pytest.raises(AsmError):
        assemble(source)
