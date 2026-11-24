"""Program images for the board driver (sw/board/pemu_board.py).

An image is an assembled program as a plain dict, the way pemu_board.load
takes it: the instructions as assembled at address 0, and the settings. The
board places it in free blocks and moves its jump targets there itself.

Usage: python -m pemu.image [-D NAME=VALUE ...] [--clkdiv N] program.s > program.py
       then copy program.py to the board and `import program; chip.load(0, program.IMAGE)`.
"""

import sys
from pathlib import Path

from .asm import AsmError, assemble
from .isa import Program


def image(prog: Program) -> dict:
    if prog.origin:
        raise ValueError("make an image from the program as assembled, at address 0")
    return {
        "words": tuple(prog.words),
        "clkdiv": prog.clkdiv,
        "msb_first": prog.msb_first,
        "opendrain": prog.opendrain,
        "side_pin": prog.side_pin,
        "escape_pin": prog.escape_pin,
        "escape_addr": prog.escape_addr,
        "timeout": prog.timeout,
        "crc_poly": prog.crc_poly,
        "crc_check": prog.crc_check,
    }


def module(prog: Program, source: str, defines: dict | None = None) -> str:
    """MicroPython source that defines IMAGE."""
    img = image(prog)
    built = source + "".join(f" -D {k}={v}" for k, v in (defines or {}).items())
    lines = [f'"""{built}, assembled by pemu.image: {len(prog.words)} instructions."""', "", "IMAGE = {"]
    words = ", ".join(f"0x{word:04x}" for word in img.pop("words"))
    lines.append(f'    "words": ({words},),')
    lines += [f'    "{key}": {value!r},' for key, value in img.items()]
    lines.append("}")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    args, defines, clkdiv = argv[1:], {}, None
    while len(args) > 1 and args[0] in ("-D", "--clkdiv"):
        if args[0] == "-D" and "=" in args[1]:
            key, value = args[1].split("=", 1)
            defines[key] = value
        elif args[0] == "--clkdiv":
            clkdiv = int(args[1])
        else:
            break
        args = args[2:]
    if len(args) != 1:
        print(__doc__.strip().splitlines()[-2].strip(), file=sys.stderr)
        return 2
    try:
        prog = assemble(Path(args[0]).read_text(), defines)
    except AsmError as e:
        print(f"{args[0]}: {e}", file=sys.stderr)
        return 1
    if clkdiv is not None:
        prog.clkdiv = clkdiv
    print(module(prog, Path(args[0]).name, defines), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
