# Protocol Emulator ASIC

[![gds](https://github.com/Hem810/protocol-emulator-asic/actions/workflows/gds.yaml/badge.svg?branch=main)](https://github.com/Hem810/protocol-emulator-asic/actions/workflows/gds.yaml)
[![test](https://github.com/Hem810/protocol-emulator-asic/actions/workflows/test.yaml/badge.svg?branch=main)](https://github.com/Hem810/protocol-emulator-asic/actions/workflows/test.yaml)
[![docs](https://github.com/Hem810/protocol-emulator-asic/actions/workflows/docs.yaml/badge.svg?branch=main)](https://github.com/Hem810/protocol-emulator-asic/actions/workflows/docs.yaml)

Entry for the [Jane Street protocol emulator ASIC competition](https://blog.janestreet.com/protocol-emulator-asic-competition/):
a reprogrammable chip for bit-level protocols (UART, SPI, I2C, ...), targeting IHP CMOS5L on
Tiny Tapeout at 8x4 tiles. Built on the
[Tiny Tapeout IHP Verilog template](https://github.com/TinyTapeout/ttihp-verilog-template).

**Start with the write-up, [`docs/writeup.md`](docs/writeup.md):** what the chip is, how its
instruction set was designed by writing protocols against it, what it runs, and how it is
verified.

## Status

- **Chip (`src/project.v`)**: four engines that share 256 instructions of program memory and
  the pins (`src/pemu_cluster.v`), behind an SPI host interface. Each engine has its own FIFOs,
  flags and clock divider, and the host can load one engine while the others run. End-to-end
  tests load the firmware over SPI and check it against device models on the pins, including
  two engines talking to each other over the chip's own I2C pins. The previous version (one
  engine, instruction set v2, 64 instructions) passed the Tiny Tapeout flow: GDS, precheck, no
  timing violations at 50 MHz, and all end-to-end tests on the gate-level netlist, at 11.1%
  utilisation of 8x4 tiles. This version, four engines on instruction set v4 (with a CRC unit
  and a timed wait for a change) and the additions for Ethernet (a Manchester decoder, a four-bit
  host link and CRC-32), passed it too: precheck, timing at 50 MHz with 2.5 ns of setup slack, and
  all 38 end-to-end tests on the gate-level netlist, at 70.9% utilisation
  ([the run](https://github.com/Hem810/protocol-emulator-asic/actions/runs/52103506649)). See
  `docs/verification.md`, or [open the layout in a 3D viewer](https://hem810.github.io/protocol-emulator-asic/).
- **RTL (`src/`)**: matches the chip model clock for clock on every firmware program, on four
  programs at once, and on 120,000 ticks of random programs placed on random engines. The
  tests reach every line and branch of the RTL and all but 23 toggles, none of which can
  change (`make coverage`, under Verilator). The
  FIFOs, the program memory and the SPI interface are also proved formally against reference
  models, for every input sequence (`formal/run.py`). sigrok's protocol decoders, written by
  others, read the right data off the chip's pins for every protocol but Ethernet, which they do not
  cover (`make sigrok`).
- **Software model (`sw/pemu/`)**: instruction set v4 (see `sw/pemu/isa.py`), an assembler, a
  tick-accurate emulator of one engine and a model of the whole chip (`chip.py`) that takes
  the same SPI bytes as the real one. Iterate on the architecture here first; the model is the
  golden model for the RTL.
- **Firmware (`sw/programs/`)**: UART transmit and receive, an SPI controller and an SPI target
  (all four modes, chosen when the program is assembled), an I2C controller and an I2C target
  (START, repeated START, STOP, read, write, clock stretching), a JTAG controller (IR and DR
  scans of any length, daisy chains), a WS2812 LED driver, a 1-Wire controller (with ROM
  search; the CRC8 checked on the chip), a PS/2 host (both ways, parity on the chip), an SWD debug probe (with a MEM-AP
  driver), a low-speed USB host (it enumerates a device and reads a keyboard; the chip
  recovers the clock, checks the CRC and answers the handshake, the host side does the rest)
  a CAN node (`can_tx.s` and `can_rx.s` on two engines: arbitration, bit stuffing, the CRC
  and the acknowledgement on the chip), and a low-speed USB device, a keyboard (`usb_dev_rx.s`
  and `usb_dev.s` on two engines: the chip decodes the bus, checks the address and both CRCs and
  answers within the turnaround; `sw/pemu/usb_dev.py` does the requests), and DALI, the lighting
  bus, as a controller and as control gear (`dali.s` and `dali_gear.s`: Manchester coding both
  ways; `sw/pemu/dali.py` gives gear short addresses by the random address search), and a 10
  Mbit/s Ethernet station (`eth_tx.s` and `eth_rx.s` on two engines: half duplex, frames of up to
  1,518 bytes streamed by the host, collisions, the FCS checked on the chip). Three more debug a
  bus: an I2C recorder that never drives a pin (`i2c_spy.s`), an I2C fault injector that spoils one
  chosen bit (`i2c_fault.s`), and a timer for unknown lines (`edges.s`); `make demo` runs them
  beside an I2C controller and device on one chip. Each is
  tested against a bus model or against its counterpart, all 23 run on the chip, and they run side by side on the four engines.
  SPI modes 1-3 and everything from JTAG to SWD were written after the instruction set was
  frozen and needed no change to it, and neither did running them four at a time. The USB host
  was the first to ask for more: v4 is what it asked for, and it runs every earlier program
  unchanged. CAN, the USB device, DALI and the bus debugging programs were then written against v4 frozen, and
  needed no change either. Ethernet needed no new instruction, but three additions to the hardware: a line
  decoder, a wider host link and CRC-32.
  `docs/isa-notes.md` records what each round of firmware found missing and how the next
  version answered it.

## Layout

| Path | Contents |
| --- | --- |
| `info.yaml` | Tiny Tapeout project config (tiles, top module, pinout) |
| `src/` | Verilog: `project.v` (chip top level), `pemu_host.v` (SPI to register accesses), `pemu_cluster.v` (four engines, program memory blocks, shared pins, chip registers), `pemu_core.v` (one engine with its FIFOs, flags and settings), `pemu_engine.v`, `pemu_fifo.v`, `pemu_progmem.v`, `pemu_manchester.v` (the line decoder); LibreLane `config.json` |
| `test/` | End-to-end tests of the chip through its pins; they also run on the gate-level netlist |
| `test/engine/` | Lockstep tests: the RTL cluster against the chip model |
| `test/mutation.py`, `test/coverage.py` | Mutation check for the RTL and the firmware; RTL coverage |
| `test/sigrok.py` | Checks the signals on the chip's pins with sigrok's protocol decoders |
| `formal/run.py` | Formal proofs of the properties in the RTL's `ifdef FORMAL` blocks (Yosys and Z3) |
| `sw/pemu/` | `isa.py` (instruction set), `asm.py` (assembler), `emu.py` (one engine), `chip.py` (the whole chip as the host sees it), `manchester.py` (its line decoder), `host.py` (host side of the SPI interface, and placing programs in memory), `image.py` (programs as images for the board); host-side drivers for firmware: `can.py`, `dali.py`, `debug.py`, `eth.py`, `jtag.py`, `onewire.py`, `swd.py`, `usb.py`, `usb_dev.py` |
| `sw/programs/` | Firmware: `uart_tx.s`, `uart_rx.s`, `spi_controller.s`, `spi_target.s`, `i2c_controller.s`, `i2c_target.s`, `jtag.s`, `ws2812.s`, `onewire.s`, `ps2_host.s`, `swd.s`, `usb_host.s`, `usb_dev_rx.s`, `usb_dev.s`, `can_tx.s`, `can_rx.s`, `dali.s`, `dali_gear.s`, `eth_tx.s`, `eth_rx.s`, `i2c_spy.s`, `i2c_fault.s`, `edges.s` |
| `sw/demo.py` | Four engines debugging a bus, on the chip model (`make demo`) |
| `sw/board/` | `pemu_board.py`: the host side in MicroPython, for the demo board's RP2350; how to set it up and use it |
| `sw/tests/` | pytest tests for the assembler, emulator, chip model and firmware, alone and several at once; `bus_models.py` has a model of the device or bus for each protocol |
| `docs/writeup.md` | The write-up: the chip, its design, the protocols, the verification, and how AI was used |
| `docs/info.md` | Datasheet page used by Tiny Tapeout: pins, host interface, how to test |
| `docs/verification.md` | How the design is verified, and what is not covered yet |
| `docs/isa-notes.md` | Why the instruction set and the chip look the way they do: what each version fixed, and open questions |

## Running the tests

Needs Python 3.10+ and Icarus Verilog (`brew install icarus-verilog`).

    python3 -m venv .venv && .venv/bin/pip install -r test/requirements.txt
    make demo        # one chip runs an I2C bus, records it and injects faults, on the chip model
    make test        # or: make test-sw / make test-rtl
    make coverage    # the RTL tests again under Verilator, with line, branch and toggle coverage
    make formal      # prove the FIFO, memory and SPI interface properties (Yosys; Z3 comes from pip)
    make mutation    # break the RTL and firmware on purpose; the tests must notice
    make sigrok      # read every bus on the chip's pins with sigrok's decoders (needs sigrok-cli; see test/sigrok.py)
    make lint        # Verilator lint (brew install verilator)
    make synth       # rough cell count and longest path with Yosys (brew install yosys)

Assemble a program:

    cd sw && ../.venv/bin/python -m pemu.asm programs/uart_tx.s

Build a variant by replacing the program's `.define`s, for example the SPI controller in mode 3:

    cd sw && ../.venv/bin/python -m pemu.asm -D IDLE=high -D SHIFT=low -D SAMPLE=high programs/spi_controller.s

## Hardening

Push to GitHub and the `gds` workflow runs the Tiny Tapeout flow and precheck. To run it locally,
see <https://tinytapeout.com/guides/local-hardening/>.
