# Protocol Emulator ASIC

Entry for the [Jane Street protocol emulator ASIC competition](https://blog.janestreet.com/protocol-emulator-asic-competition/):
a reprogrammable chip for bit-level protocols (UART, SPI, I2C, ...), targeting IHP CMOS5L on
Tiny Tapeout at 8x4 tiles. Built on the
[Tiny Tapeout IHP Verilog template](https://github.com/TinyTapeout/ttihp-verilog-template).

## Status

- **Chip (`src/project.v`)**: the engine with its program memory and FIFOs, and an SPI host
  interface, wired to the pins. End-to-end tests load each firmware program over SPI and check
  it against a device model on the pins. This version
  (instruction set v2, 64 instructions of memory) passes the Tiny Tapeout flow: GDS,
  precheck, no timing violations at 50 MHz, and all end-to-end tests on the gate-level
  netlist, at 11.1% utilisation of 8x4 tiles. See `docs/verification.md`.
- **RTL engine (`src/pemu_core.v`)**: matches the emulator tick for tick on every firmware
  program and on 120,000 ticks of random programs.
- **Software model (`sw/pemu/`)**: instruction set v2 (see `sw/pemu/isa.py`), an assembler and
  a tick-accurate emulator. Iterate on the architecture here first; the emulator is the golden
  model for the RTL.
- **Firmware (`sw/programs/`)**: UART transmit and receive, an SPI controller and an SPI target
  (all four modes, chosen when the program is assembled), an I2C controller and an I2C target
  (START, repeated START, STOP, read, write, clock stretching), a JTAG controller (IR and DR
  scans of any length, daisy chains), a WS2812 LED driver, a 1-Wire controller (with ROM
  search), a PS/2 host (both ways, parity on the chip) and an SWD debug probe (with a MEM-AP
  driver). Each is tested against a bus model or against its counterpart, and all eleven run on
  the chip. SPI modes 1-3 and everything from JTAG on were written after the instruction set
  was frozen and needed no change to it.
  `docs/isa-notes.md` records what each round of firmware found missing in the instruction set
  and how the next version answered it.

## Layout

| Path | Contents |
| --- | --- |
| `info.yaml` | Tiny Tapeout project config (tiles, top module, pinout) |
| `src/` | Verilog: `project.v` (chip top level), `pemu_host.v` (SPI host interface), `pemu_core.v` with the engine, FIFOs and program memory; LibreLane `config.json` |
| `test/` | End-to-end tests of the chip through its pins; they also run on the gate-level netlist |
| `test/engine/` | Lockstep tests: the RTL core against the emulator |
| `test/mutation.py` | Mutation check for the RTL and the firmware |
| `sw/pemu/` | `isa.py` (instruction set), `asm.py` (assembler), `emu.py` (emulator), `host.py` (host side of the SPI interface); host-side drivers for firmware: `jtag.py`, `onewire.py`, `swd.py` |
| `sw/programs/` | Firmware: `uart_tx.s`, `uart_rx.s`, `spi_controller.s`, `spi_target.s`, `i2c_controller.s`, `i2c_target.s`, `jtag.s`, `ws2812.s`, `onewire.s`, `ps2_host.s`, `swd.s` |
| `sw/tests/` | pytest tests for the assembler, emulator and firmware; `bus_models.py` has a model of the device or bus for each protocol |
| `docs/info.md` | Datasheet page used by Tiny Tapeout: pins, host interface, how to test |
| `docs/verification.md` | How the design is verified, and what is not covered yet |
| `docs/isa-notes.md` | Why the instruction set looks the way it does: what each version fixed, and open questions |

## Running the tests

Needs Python 3.10+ and Icarus Verilog (`brew install icarus-verilog`).

    python3 -m venv .venv && .venv/bin/pip install -r test/requirements.txt
    make test        # or: make test-sw / make test-rtl
    make mutation    # break the RTL and firmware on purpose; the tests must notice
    make lint        # Verilator lint (brew install verilator)
    make synth       # rough cell count and longest path with Yosys (brew install yosys)

Assemble a program:

    cd sw && ../.venv/bin/python -m pemu.asm programs/uart_tx.s

Build a variant by replacing the program's `.define`s, for example the SPI controller in mode 3:

    cd sw && ../.venv/bin/python -m pemu.asm -D IDLE=high -D SHIFT=low -D SAMPLE=high programs/spi_controller.s

## Hardening

Push to GitHub and the `gds` workflow runs the Tiny Tapeout flow and precheck. To run it locally,
see <https://tinytapeout.com/guides/local-hardening/>.

## Before submitting

- Make the repository public. It is private during development; the competition asks for an
  open-source submission.
- Check `author` in `info.yaml`, and add `discord` if you want a Tapeout role.
