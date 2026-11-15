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
