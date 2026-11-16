# Verification

The design is checked in layers. Each layer is tested against something written independently
of it, and a mutation check then tests the tests.

| Layer | Checked against | Where |
| --- | --- | --- |
| Assembler and emulator | Hand-written expectations, one behaviour per test | `sw/tests/test_pemu.py` |
| Firmware (UART, SPI, I2C) | Bus models that follow the protocol, not the program | `sw/tests/` |
| RTL core | The emulator, compared after every tick | `test/engine/` |
| The whole chip, through its pins | An SPI host and the same bus models | `test/test.py` |
| All of the tests | Deliberately broken RTL and firmware | `test/mutation.py` |

Run everything with `make test`, and the mutation check with `make mutation`.

## Firmware against bus models

`sw/tests/bus_models.py` has an SPI target, an I2C memory device, an SPI controller and a UART
line generator. They work in ticks from the levels on the bus and know nothing about the
firmware. The I2C target firmware is tested differently: it shares a bus with the I2C
controller firmware in a second emulator, each at its own clock divider. On top of the data
being right, the tests check:

- **SPI:** mode 0 edges (MOSI stable while SCK is high, SCK low when CS changes), a 50% clock,
  and CS framing set by the host.
- **I2C:** every minimum time in the specification for standard mode at 100 kHz and fast mode
  at 385 kHz, clock stretching after every bit, and that the controller never drives SCL or SDA
  high or touches any other pin.
- **UART receive:** start edges at every eighth of a tick, bytes back to back with the sender
  2% fast and 2% slow, a framing error, and a glitch too short to be a start bit.
- **SPI target:** the measured fastest clock at every alignment, MISO released while CS is
  high, a transaction cut short mid-byte, and a reply that arrives late.
- **I2C target:** only its own address is acknowledged, writes and reads, a write then a read
  after a repeated START, a STOP followed at once by a START, and a slow host in both
  directions: the clock is stretched and no byte is lost. Bus timing is checked throughout,
  including when the target is the one releasing the clock.

## RTL core against the emulator

The emulator is the golden model. `test/engine/test_engine.py` runs a program in the emulator
and in `src/pemu_core.v` at the same time, with the same pin inputs and host traffic. After
every tick these must be identical: `pc`, `x`, `y`, `isr`, `osr`, the delay counter, `uo_out`,
`uio_out`, `uio_oe`, and both FIFO levels. Every byte the host reads is also compared.

Two kinds of program are run:

- **The firmware.** Each of the six programs, with its bus model attached, at its own clock
  divider and at a second one. The I2C target is fed what it saw when the I2C controller
  firmware talked to it in the emulator.
- **Random programs.** 300 programs of random valid instructions, 400 ticks each (120,000
  ticks). Settings, pin inputs and host behaviour are random too, including a careless host
  that writes to a full FIFO and reads from an empty one. Bits that an instruction ignores are
  randomised as well.

The random test keeps functional coverage counters and fails if any item was hit fewer than 50
times: every instruction, every `jmp` condition both taken and not taken, each instruction
that can stall actually stalling, side-set in both directions including on a stalled
instruction, a `wait` escaping, open-drain writes, a flag cleared by the host, and the
careless host cases.

A failure prints the tick, the registers that differ, the program and its settings.
`PEMU_SEED` and `PEMU_RANDOM_PROGRAMS` change the seed and the number of programs.

## The whole chip, through its pins

`test/test.py` uses only the chip's ports, so it also runs on the gate-level netlist. A host
bit-bangs the SPI interface on `ui[5..7]` and `uo[7]`, with an SCK that is not aligned to the
chip's clock, and device models sit on the program's pins.

- **Host interface:** the ID and status bytes at three SCK speeds (the fastest is 5.6 MHz, the
  limit of clk/8 is 6.25 MHz), settings read back, FIFO limits, clearing the FIFOs, the flags,
  a transaction cut short mid-byte, and writes to the settings and the program being ignored
  while the engine runs.
- **A race:** a byte that the program pushes while the host is part-way through reading an
  empty FIFO must not be lost.
- **Firmware end to end:** each program is loaded over SPI and run. The UART output is decoded
  at 115200 baud, the SPI controller talks to the SPI target, and the I2C controller reads a
  register from the I2C device with clock stretching on every bit. The UART receiver is fed
  bytes on `ui[3]`, the SPI target is driven by an SPI controller, and the I2C target is
  written to and read by the I2C controller firmware running in the emulator. A second
  program is loaded without a reset in between.

## Mutation check

`test/mutation.py` applies one small change at a time to the RTL or a firmware program and
runs the tests. A change the tests do not catch is a gap in the tests. There are 37 firmware
mutants, 18 host-interface mutants and 27 engine mutants, and all 82 are caught.

It has found four real gaps, all now closed:

- The I2C device model only stretched the clock before the ACK slot, so a program that ignored
  stretching on data bits passed. The model now stretches after every clock edge.
- The test host never read an empty FIFO or wrote a full one, so a FIFO that mishandled those
  cases passed. The random tests now include a careless host.
- I2C bus timing was only checked while the controller was releasing the clock, so an I2C
  target that set up its ACK too late passed. Timing is now also checked while the target is
  stretching the clock.
- A test wrote a setting while the engine was running and checked that it had not changed,
  but the value it wrote was the value already there. It now writes different values.

## Not covered yet

- The Tiny Tapeout flow has only been run on an earlier version (GitHub `gds` workflow,
  commit `0f05106`: instruction set v1, 32 instructions of memory, 8x4 tiles, 20 ns clock).
  That build passed: the precheck passed, there were no setup, hold, slew, capacitance or
  antenna violations, and all 12 end-to-end tests of the time passed on the gate-level
  netlist. Effective utilisation was 6.7%. The build took 70 minutes and the precheck 34.
  The current version (v2, 64 instructions) has not been through the flow. Locally:
  - `make lint`: Verilator 5.050 with `-Wall` reports nothing. (`-Wno-DECLFILENAME` is needed
    because the template calls the top-level file `project.v`.)
  - `make synth`: Yosys maps the chip to about 4,900 generic gates and flip-flops, with a
    longest path of 28 gates. This is a rough guide only: it uses no IHP cells and does no
    placement or routing.
- No formal properties and no FPGA run.
- The top level synchronises every input, so a program sees its inputs two clocks late. The
  emulator does not model this. The end-to-end tests run with it at each program's own clock
  divider; a program running at one or two clocks per tick has to allow for it.
- There is no driver for the demo board's RP2350 yet. `sw/pemu/host.py` builds the SPI bytes;
  sending them from MicroPython is not written.
