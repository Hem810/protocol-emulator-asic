"""Assembler for ISA v4. See isa.py for the instruction set.

Syntax
    label:                      ; comments start with ';'
    .define NAME value          ; value is a number, a pin name or a level
    .clkdiv N                   ; clocks per tick
    .order lsb|msb              ; shift direction (default lsb)
    .opendrain PIN [PIN ...]    ; uio pins where writing 1 releases the pin
    .side PIN                   ; output pin driven by `side low|high`
    .escape PIN, label          ; input pin and address used by `wait ... escape`
    .timeout N                  ; ticks a watch waits, 1-256
    .crc POLY, CHECK            ; CRC polynomial (reflected) and check value

    jmp [cond,] label           ; cond: always xz xdec yz ydec osr xney empty timeout crcok
    jmp pin PIN, label          ; jump if the input pin is high
    wait 0|1|low|high, PIN
    wait 0|1|low|high, PIN escape low|high
                                ; give up and jump to the escape address if the
                                ; escape pin is at that level
    in PIN
    in timeout                  ; 1 if the last watch gave up, 0 if it saw a change
    watch PIN                   ; wait for the pin to change, for at most .timeout ticks
    crc zero|ones               ; clear the CRC register
    out PIN
    pull
    peek                        ; like pull, but the byte stays in the fifo
    push
    set x|y, value              ; 0-127
    mov dst, src                ; x y isr osr
    pin low|high|float|toggle, PIN
    flag N                      ; set flag 0-3 for the host

    <instruction> side low|high [n]
        Optional, on anything but jmp: also drive the side pin, then wait
        n (0-7) extra ticks. On a wait they follow the escape.

    PIN is a number, a .define, or ui0-ui7 / uo0-uo7 / uio0-uio7.
    A level (in wait, side and escape) can also be a .define.

Defines given to the assembler replace the program's own .define of the same
name, so one source can be built in several variants (the SPI programs use
this for the four SPI modes). Each one must replace a .define in the source.

Usage: python -m pemu.asm [-D NAME=VALUE ...] program.s
"""

import re
import sys

from . import isa
from .isa import Instr, Program

MNEMONICS = {"jmp", "wait", "watch", "in", "out", "pin", "set", "mov", "pull", "peek", "push", "flag", "crc"}
MISC = {"pull": isa.MISC_PULL, "peek": isa.MISC_PEEK, "push": isa.MISC_PUSH}


class AsmError(Exception):
    pass


def _pin(tok: str, defines: dict, direction: str) -> int:
    tok = str(defines.get(tok, tok))
    m = re.fullmatch(r"(ui|uo|uio)(\d)", tok)
    if m:
        bank, n = m.group(1), int(m.group(2))
        if n > 7 or (bank == "ui" and direction == "out") or (bank == "uo" and direction == "in"):
            raise AsmError(f"'{tok}' is not a valid {direction}put pin")
        idx = n + (8 if bank == "uio" else 0)
    else:
        idx = _num(tok, defines)
        if not 0 <= idx <= 15:
            raise AsmError(f"pin index {idx} out of range 0-15")
    if direction == "out" and idx == isa.HOST_OUTPUT:
        raise AsmError("output 7 (uo7) is the host interface's MISO")
    return idx


def _num(tok: str, defines: dict) -> int:
    tok = str(defines.get(tok, tok))
    try:
        return int(tok, 0)
    except ValueError:
        raise AsmError(f"expected a number, got '{tok}'") from None


def _level(tok: str, defines: dict) -> int:
    """A wait, side or escape level: 0, 1, low or high, or a .define of one."""
    tok = str(defines.get(tok, tok)).lower()
    if tok not in ("0", "1", "low", "high"):
        raise AsmError(f"expected a level (0, 1, low or high), got '{tok}'")
    return int(tok in ("1", "high"))


def _lookup(tok: str, names: list[str], what: str) -> int:
    if tok not in names:
        raise AsmError(f"unknown {what} '{tok}' (expected one of: {', '.join(names)})")
    return names.index(tok)


def _operands(mnemonic: str, ops: list[str], count: int) -> list[str]:
    if len(ops) != count:
        raise AsmError(f"'{mnemonic}' takes {count} operand(s), got {len(ops)}")
    return ops


def _directive(text: str, defines: dict, settings: dict, overrides: dict) -> None:
    name, *ops = re.split(r"[,\s]+", text)
    name = name.lower()
    if name == ".define":
        key, value = _operands(name, ops, 2)
        settings["defined"].add(key)
        if key not in overrides:
            defines[key] = value
    elif name == ".clkdiv":
        settings["clkdiv"] = _num(_operands(name, ops, 1)[0], defines)
        if not 1 <= settings["clkdiv"] <= isa.MAX_CLKDIV:
            raise AsmError(f".clkdiv must be 1-{isa.MAX_CLKDIV}")
    elif name == ".order":
        order = _operands(name, ops, 1)[0].lower()
        settings["msb_first"] = _lookup(order, ["lsb", "msb"], "bit order") == 1
    elif name == ".opendrain":
        if not ops:
            raise AsmError(".opendrain needs at least one pin")
        for tok in ops:
            idx = _pin(tok, defines, "out")
            if idx < 8:
                raise AsmError("only uio pins can be open drain")
            settings["opendrain"] |= 1 << (idx - 8)
    elif name == ".side":
        settings["side_pin"] = _pin(_operands(name, ops, 1)[0], defines, "out")
    elif name == ".escape":
        pin, label = _operands(name, ops, 2)
        settings["escape_pin"] = _pin(pin, defines, "in")
        settings["escape_label"] = label
    elif name == ".timeout":
        settings["timeout"] = _num(_operands(name, ops, 1)[0], defines)
        if not 1 <= settings["timeout"] <= isa.MAX_TIMEOUT:
            raise AsmError(f".timeout must be 1-{isa.MAX_TIMEOUT}")
    elif name == ".crc":
        poly, check = (_num(op, defines) for op in _operands(name, ops, 2))
        if (poly, check) == (isa.CRC32_POLY, isa.CRC32_CHECK):
            pass  # CRC-32: the one polynomial of 32 bits the chip has
        elif not (0 < poly <= 0xFFFF and 0 <= check <= 0xFFFF):
            raise AsmError(".crc takes a 16-bit polynomial (not 0) and a 16-bit check value")
        if check & ~isa.crc_ones(poly):
            raise AsmError(f".crc check value {check:#x} is wider than the polynomial: `jmp crcok` could never jump")
        settings["crc_poly"], settings["crc_check"] = poly, check
    else:
        raise AsmError(f"unknown directive '{name}'")


def _target(label: str, labels: dict, size: int) -> int:
    if label not in labels:
        raise AsmError(f"unknown label '{label}'")
    if labels[label] >= size:
        raise AsmError(f"label '{label}' is after the last instruction")
    return labels[label]


def _encode(mnemonic: str, ops: list[str], delay: int, side: int, escape: int, labels: dict, defines: dict, size: int) -> Instr:
    if escape and mnemonic != "wait":
        raise AsmError("only wait can take an escape")

    if mnemonic == "jmp":
        if delay or side:
            raise AsmError("jmp cannot take a delay or a side-set")
        if ops and ops[0].lower() == "pin":
            _, pin, target = _operands("jmp pin", ops, 3)
            cond = isa.COND_PIN | _pin(pin, defines, "in")
        else:
            if len(ops) == 1:
                ops = ["always"] + ops
            name, target = _operands(mnemonic, ops, 2)
            cond = _lookup(name.lower(), isa.CONDS, "condition")
        return Instr(isa.OP_JMP, _target(target, labels, size), cond=cond)

    if mnemonic == "wait":
        level, pin = _operands(mnemonic, ops, 2)
        op, arg = isa.OP_WAIT, (isa.WAIT_LEVEL if _level(level, defines) else 0) | _pin(pin, defines, "in")
        if escape:
            arg |= isa.WAIT_ESCAPE | (isa.WAIT_ESCAPE_HIGH if escape == 2 else 0)
    elif mnemonic == "in":
        source = _operands(mnemonic, ops, 1)[0]
        op, arg = isa.OP_IN, isa.IN_TIMEOUT if source.lower() == "timeout" else _pin(source, defines, "in")
    elif mnemonic == "watch":
        op, arg = isa.OP_WATCH, _pin(_operands(mnemonic, ops, 1)[0], defines, "in")
    elif mnemonic == "crc":
        kind = _lookup(_operands(mnemonic, ops, 1)[0].lower(), ["zero", "ones"], "crc clear")
        op, arg = isa.OP_MISC, (isa.MISC_CRC << 4) | kind
    elif mnemonic == "out":
        op, arg = isa.OP_OUT, _pin(_operands(mnemonic, ops, 1)[0], defines, "out")
    elif mnemonic == "pin":
        action, pin = _operands(mnemonic, ops, 2)
        idx = _pin(pin, defines, "out")
        if action.lower() == "float" and idx < 8:
            raise AsmError("only uio pins can float")
        op, arg = isa.OP_PIN, (_lookup(action.lower(), isa.PIN_ACTIONS, "pin action") << 6) | idx
    elif mnemonic == "set":
        reg, value = _operands(mnemonic, ops, 2)
        imm = _num(value, defines)
        if not 0 <= imm <= isa.SET_MAX:
            raise AsmError(f"set value {imm} out of range 0-{isa.SET_MAX}")
        op, arg = isa.OP_SET, (_lookup(reg.lower(), isa.REGS[:2], "register") << 7) | imm
    elif mnemonic == "mov":
        dst, src = (_lookup(r.lower(), isa.REGS, "register") for r in _operands(mnemonic, ops, 2))
        op, arg = isa.OP_MISC, (isa.MISC_MOV << 4) | (dst << 2) | src
    elif mnemonic == "flag":
        number = _num(_operands(mnemonic, ops, 1)[0], defines)
        if not 0 <= number < isa.NUM_FLAGS:
            raise AsmError(f"flag {number} out of range 0-{isa.NUM_FLAGS - 1}")
        op, arg = isa.OP_MISC, (isa.MISC_FLAG << 4) | number
    else:  # pull, peek, push
        _operands(mnemonic, ops, 0)
        op, arg = isa.OP_MISC, MISC[mnemonic] << 4
    return Instr(op, arg, delay=delay, side=side)


def assemble(source: str, defines: dict | None = None) -> Program:
    """Assemble a program. `defines` replace the program's .defines of the same name."""
    overrides = {key: str(value) for key, value in (defines or {}).items()}
    defines = dict(overrides)
    labels: dict[str, int] = {}
    lines: list[tuple] = []  # line number, mnemonic, operands, delay, side, escape
    settings = {
        "clkdiv": 1,
        "msb_first": False,
        "opendrain": 0,
        "side_pin": None,
        "escape_pin": None,
        "escape_label": None,
        "timeout": isa.MAX_TIMEOUT,
        "crc_poly": 0,
        "crc_check": 0,
        "defined": set(),  # names the source .defines
    }

    for lineno, raw in enumerate(source.splitlines(), 1):
        text = raw.split(";", 1)[0].strip()
        try:
            while m := re.match(r"(\w+):\s*", text):
                if m.group(1) in labels:
                    raise AsmError(f"duplicate label '{m.group(1)}'")
                labels[m.group(1)] = len(lines)
                text = text[m.end():]
            if not text:
                continue
            if text.startswith("."):
                _directive(text, defines, settings, overrides)
                continue

            delay = side = escape = 0
            if m := re.search(r"\[\s*(\w+)\s*\]$", text):
                delay = _num(m.group(1), defines)
                if not 0 <= delay <= isa.MAX_DELAY:
                    raise AsmError(f"delay {delay} out of range 0-{isa.MAX_DELAY}")
                text = text[: m.start()].strip()
            if m := re.search(r"\bside\s+(\w+)$", text):
                side = 1 + _level(m.group(1), defines)
                text = text[: m.start()].strip()
            if m := re.search(r"\bescape\s+(\w+)$", text):
                escape = 1 + _level(m.group(1), defines)
                text = text[: m.start()].strip()

            mnemonic, *ops = re.split(r"[,\s]+", text)
            mnemonic = mnemonic.lower()
            if mnemonic not in MNEMONICS:
                raise AsmError(f"unknown instruction '{mnemonic}'")
            lines.append((lineno, mnemonic, ops, delay, side, escape))
        except AsmError as e:
            raise AsmError(f"line {lineno}: {e}") from None

    unknown = sorted(set(overrides) - settings["defined"])
    if unknown:
        raise AsmError(f"the program has no .define for {', '.join(unknown)}")

    size = len(lines)
    if size > isa.PROG_SIZE:
        raise AsmError(f"program has {size} instructions, the limit is {isa.PROG_SIZE}")

    escape_addr = 0
    if settings["escape_label"] is not None:
        try:
            escape_addr = _target(settings["escape_label"], labels, size)
        except AsmError as e:
            raise AsmError(f".escape: {e}") from None

    words = []
    for lineno, mnemonic, ops, delay, side, escape in lines:
        try:
            if side and settings["side_pin"] is None:
                raise AsmError("side-set used, but the program has no .side pin")
            if escape and settings["escape_pin"] is None:
                raise AsmError("escape used, but the program has no .escape pin")
            words.append(isa.encode(_encode(mnemonic, ops, delay, side, escape, labels, defines, size)))
        except AsmError as e:
            raise AsmError(f"line {lineno}: {e}") from None

    return Program(
        words=words,
        clkdiv=settings["clkdiv"],
        msb_first=settings["msb_first"],
        opendrain=settings["opendrain"],
        side_pin=settings["side_pin"],
        escape_pin=settings["escape_pin"],
        escape_addr=escape_addr,
        timeout=settings["timeout"],
        crc_poly=settings["crc_poly"],
        crc_check=settings["crc_check"],
    )


def main(argv: list[str]) -> int:
    args, defines = argv[1:], {}
    while len(args) > 1 and args[0] == "-D" and "=" in args[1]:
        key, value = args[1].split("=", 1)
        defines[key] = value
        args = args[2:]
    if len(args) != 1:
        print(__doc__.strip().splitlines()[-1], file=sys.stderr)
        return 2
    with open(args[0]) as f:
        try:
            prog = assemble(f.read(), defines)
        except AsmError as e:
            print(f"{args[0]}: {e}", file=sys.stderr)
            return 1
    print(
        f"; clkdiv={prog.clkdiv} order={'msb' if prog.msb_first else 'lsb'}"
        f" opendrain=0x{prog.opendrain:02x} side_pin={prog.side_pin}"
        f" escape_pin={prog.escape_pin} escape_addr={prog.escape_addr}"
    )
    for addr, word in enumerate(prog.words):
        print(f"{addr:02x}: {word:04x}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
