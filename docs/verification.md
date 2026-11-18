# Verification

The design is checked in layers. Each layer is tested against something written independently
of it, and a mutation check then tests the tests.

| Layer | Checked against | Where |
| --- | --- | --- |
| Assembler and emulator | Hand-written expectations, one behaviour per test | `sw/tests/test_pemu.py` |
| Chip model: four engines, shared memory and pins, host registers | Hand-written expectations | `sw/tests/test_chip.py`, `test_host.py` |
| Firmware (UART, SPI, I2C, JTAG, WS2812, 1-Wire, PS/2, SWD) | Bus models that follow the protocol, not the program | `sw/tests/` |
| Firmware on several engines at once | The same bus models, and each other | `sw/tests/test_multi.py` |
| RTL: the four engines with their memory, pins and registers | The chip model, compared at every tick | `test/engine/` |
| The whole chip, through its pins | An SPI host and the same bus models | `test/test.py` |
| All of the tests | Deliberately broken RTL and firmware | `test/mutation.py` |

Run everything with `make test`, and the mutation check with `make mutation`.

## Firmware against bus models

`sw/tests/bus_models.py` has an SPI target, an I2C memory device, an SPI controller, a UART
line generator, JTAG TAPs that follow the IEEE 1149.1 state machine and can be chained, a chain
of WS2812 LEDs, a 1-Wire bus with devices, a PS/2 keyboard, and an ARM SWD debug port with a
MEM-AP. They work from the levels on the bus, in ticks or in microseconds, and know nothing
about the firmware. The I2C target firmware is tested differently: it shares a bus with the I2C
controller firmware in a second emulator, each at its own clock divider. On top of the data
being right, the tests check:

- **SPI:** all four modes. MOSI is steady for a tick before the edge that samples it and
  between the leading and trailing edges, SCK is at its idle level when CS changes, the clock
  is 50%, and CS framing is set by the host. A controller built for any other mode is caught,
  which checks that the device model really tells the modes apart.
- **I2C:** every minimum time in the specification for standard mode at 100 kHz and fast mode
  at 385 kHz, clock stretching after every bit, and that the controller never drives SCL or SDA
  high or touches any other pin.
- **UART receive:** start edges at every eighth of a tick, bytes back to back with the sender
  2% fast and 2% slow, a framing error, and a glitch too short to be a start bit.
- **SPI target:** in all four modes, the measured fastest clock at every alignment, MISO released while CS is
  high, a transaction cut short mid-byte, and a reply that arrives late.
- **I2C target:** only its own address is acknowledged, writes and reads, a write then a read
  after a repeated START, a STOP followed at once by a START, and a slow host in both
  directions: the clock is stretched and no byte is lost. Bus timing is checked throughout,
  including when the target is the one releasing the clock.

- **JTAG:** IDCODE after a reset, and a reset from any state; the IR captures `...01` and
  updates; a USER register written and read back at lengths from 1 to 65 bits and at 1,100
  bits (more than one bytes command); BYPASS delays by one bit; two TAPs in a chain with
  different IR lengths; and a host that is slow to send. TMS and TDI must be steady on the tick
  before and the tick after every rising edge of TCK.
- **WS2812:** every pulse is judged against the datasheet's windows (a 0 high for 250-550 ns
  and low for 700-1000, a 1 high for 650-950 and low for 300-600), and only 50 us low latches.
  Frames reach every LED in a chain at 25, 50 and 60 MHz; frames shorter and longer than the
  chain; a second frame; and a host pause in the middle of a frame.
- **1-Wire:** the master's pulses are checked against standard-speed timing (a reset of
  480-960 us and 480 us before the next slot; a slot low for 1-15 or 60-120 us, at least 60 us
  apart, with 1 us of recovery). Presence pulses at both ends of the standard's range, a device
  that holds a 0 for only the minimum 15 us, an empty bus, READ ROM, MATCH ROM with two
  devices, the scratchpad with its CRC, and a ROM search over five devices.
- **PS/2:** the keyboard model clocks frames, honours inhibit and request-to-send, aborts and
  resends when the host takes the bus mid-frame, acknowledges and answers commands, and checks
  that the host held the clock low for 100 us and changed DATA only while the clock was low. Its
  lines take 5 us to rise. Clocks at both ends of the standard, bad parity and stop bits,
  every byte value sent, a slow host, a command that collides with a frame, and a missing
  acknowledge.
- **SWD:** the debug port model switches from JTAG, answers only after a line reset, insists
  on DPIDR first, locks up on a malformed request, posts AP reads, and checks that the host
  never drives SWDIO while it does and holds it steady on each rising edge. Tests: connect,
  power-up, memory written and read back, posted reads with auto-increment, WAIT retried,
  FAULT and a parity error reported.

## Firmware on several engines

`sw/tests/test_multi.py` runs the firmware in the chip model (`sw/pemu/chip.py`), several
programs at a time, each loaded through the same host code that drives the real chip:

- **Four protocols side by side:** UART transmit and receive, the SPI controller with its
  device model, and WS2812 LEDs, on four engines with four clock dividers. The UART transmitter
  is looped back into the receiver, and the LED and SPI models check their timing as before.
- **One program on two engines:** the UART transmitter on two pins at two speeds.
- **The chip talking to itself:** the I2C controller and target on two engines, sharing SCL and
  SDA with only pull-ups, with the I2C bus timing checked; and the SPI controller and target on
  two engines in all four modes.

## RTL against the chip model

The chip model is the golden model. `test/engine/test_engine.py` runs programs in the model and
in `src/pemu_cluster.v` (four engines, the program memory, the pins and the host's registers) at
the same time, with the same pin inputs and the same register accesses, one per clock at most,
as the SPI interface makes them. At every tick these must be identical: each running engine's
`pc`, `x`, `y`, `isr`, `osr` and delay counter, its FIFO levels and flags, `uo_out`, `uio_out`,
`uio_oe` and the summary byte. Every register the host reads is also compared, before the clock
edge that takes it.

Each program is loaded the way the host loads it: block owners, then the instructions, then the
settings, then a start. A single program goes on a different engine and at a different address
in each test, and the blocks it does not use are given to random engines, which must make no
difference.

Three kinds of run:

- **The firmware.** Each of the eleven programs, with its bus model attached, at its own clock
  divider and at a second one (one clock per tick for all but the SPI target, which needs
  three); the two SPI programs in all four modes. The I2C target is fed what it saw when the
  I2C controller firmware talked to it in the emulator.
- **Several engines at once:** the I2C controller and target on one chip; UART out and back,
  an SPI controller and WS2812 LEDs on four engines; and 30 sets of four random programs on
  four engines at once, sharing pins and fed by one host, compared at every clock. These must
  have had two engines driving one `uo` pin, two driving one `uio` pin, and one `uio` pin
  driven high and low at once, at least 50 times each.
- **An engine started just after a write.** Program memory holds each write for a clock before
  it goes in (see the Tiny Tapeout flow below). An engine started on the clock after a word of
  its program is written must run its first word: the new one if that write was to the first
  word, read from the held write, and the one in memory if it was to any other word.
- **Random programs.** 300 programs of random valid instructions, 400 ticks each (120,000
  ticks), each on a random engine at a random address. Settings, pin inputs and host behaviour
  are random too, including a careless host that writes to a full FIFO and reads from an empty
  one. Bits that an instruction ignores are randomised as well.

The random test keeps functional coverage counters and fails if any item was hit fewer than 50
times: every instruction, every `jmp` condition both taken and not taken, each instruction
that can stall actually stalling, side-set in both directions including on a stalled
instruction, a `wait` escaping, open-drain writes, a flag cleared by the host, the program
counter wrapping back to the start, and the careless host cases.

A failure prints the clock, the registers that differ, the programs and their settings.
`PEMU_SEED` and `PEMU_RANDOM_PROGRAMS` change the seed and the number of programs.

## The whole chip, through its pins

`test/test.py` uses only the chip's ports, so it also runs on the gate-level netlist. A host
bit-bangs the SPI interface on `ui[5..7]` and `uo[7]`, with an SCK that is not aligned to the
chip's clock, and device models sit on the program's pins.

- **Host interface:** the ID and summary bytes at three SCK speeds (the fastest is 5.6 MHz,
  the limit of clk/8 is 6.25 MHz), settings read back for one engine and locked only while that
  engine runs, the run bits and block owners, FIFO limits, clearing one engine's FIFOs and not
  another's, the flags and the summary, a transaction cut short mid-byte, half an instruction
  dropped at the end of a transaction, and program words for a running engine's block being
  ignored.
- **A race:** a byte that the program pushes while the host is part-way through reading an
  empty FIFO must not be lost.
- **Firmware end to end:** each program is loaded over SPI and run. The UART output is decoded
  at 115200 baud, the SPI controller talks to the SPI target in all four modes, the JTAG
  controller reads the IDCODEs of a two-TAP chain and writes and reads one TAP's USER register
  past the other in BYPASS, the WS2812 driver lights two LEDs, the 1-Wire controller reads a
  device's ROM, the PS/2 host sends a command while the keyboard has keys to send, the SWD
  controller connects and writes and reads a debug register, and the I2C controller reads a
  register from the I2C device with clock stretching on every bit. The UART receiver is fed
  bytes on `ui[3]`, the SPI target is driven by an SPI controller, and the I2C target is
  written to and read by the I2C controller firmware running in the emulator. A second
  program is loaded without a reset in between.
- **Several engines:** the UART transmitter on one engine looped back to the receiver on
  another; the I2C controller and target on two engines talking over the chip's own pins with
  pull-ups; and a program loaded and started on one engine while another keeps running. 1-Wire and PS/2 run at a tenth of their clock
  divider, with their bus models counting each clock as 200 ns: the chip as it would run from
  a 5 MHz clock, in a tenth of the simulation time.

## Mutation check

`test/mutation.py` applies one small change at a time to the RTL or a firmware program and
runs the tests. A change the tests do not catch is a gap in the tests. There are 79 firmware
mutants, 18 host-interface mutants and 47 engine and cluster mutants (the engine's 27 from v2,
and 20 for v3: the shared pins, the program memory blocks and their held writes, the start
address and the registers), and all 144 are caught. A mutant that hangs the simulator is stopped after 15
minutes and counts as caught.

It has found four real gaps in the tests, all now closed, and one instruction that did nothing
(in `jtag.s`, now removed; see `docs/isa-notes.md`):

- The I2C device model only stretched the clock before the ACK slot, so a program that ignored
  stretching on data bits passed. The model now stretches after every clock edge.
- The test host never read an empty FIFO or wrote a full one, so a FIFO that mishandled those
  cases passed. The random tests now include a careless host.
- I2C bus timing was only checked while the controller was releasing the clock, so an I2C
  target that set up its ACK too late passed. Timing is now also checked while the target is
  stretching the clock.
- A test wrote a setting while the engine was running and checked that it had not changed,
  but the value it wrote was the value already there. It now writes different values.

Writing the bus models for the protocols added with the instruction set frozen found more:

- The SPI device model accepted MOSI changing on the very edge that samples it, so a
  controller built for the wrong mode passed. Found by running every build against every mode.
- The PS/2 model's lines rose at once. With a rise time, a PS/2 mutant that dropped a wait
  is caught, and a real bug in the program showed up (`docs/isa-notes.md`, PS/2).
- The SWD model took the floating turnaround cycle after its own data for the start of a new
  request. Its time keeping, and the 1-Wire bus's, drifted when stepped in 0.2 us ticks, which
  showed up only end to end.

Moving to four engines found one more:

- The v3 lockstep harness only asked for a FIFO byte when the model said there was one, as the
  real host interface does. So nothing read an empty FIFO any more, and a FIFO whose read
  pointer moved when empty passed, which v2's tests had caught. The careless host now reads an
  empty FIFO again.
- A mutant that turned a register into wiring made a combinational loop, and the simulator
  spun on it for hours. The mutation check now has a timeout, and that mutant was replaced by
  one that simulates.

## The Tiny Tapeout flow

Every push runs the Tiny Tapeout `gds` workflow: synthesis, place and route on IHP CMOS5L at
8x4 tiles with a 20 ns clock, the precheck, and the end-to-end tests on the gate-level netlist.

| | v1 (commit `0f05106`) | v2 (commit `4e9951a`) | v3 (commit `cf63bbd`) |
| --- | --- | --- | --- |
| Engines, program memory | 1, 32 instructions | 1, 64 instructions | 4, 256 instructions |
| Precheck | passed | passed | passed |
| Setup, hold violations | none | none | none (worst setup slack 2.1 ns, slow corner) |
| Slew, capacitance, antenna violations | none | none | 22 slew (slow corner only), 14 capacitance, 1 antenna net: warnings, see below |
| Gate-level end-to-end tests | 12 of 12 passed | 16 of 16 passed | 28 of 28 passed |
| Standard cells after place and route | | 9,898 (1,327 flip-flops) | 46,061 (5,239 flip-flops) |
| Effective utilisation | 6.7% | 11.1% | 60.6% |
| Build time, then precheck | 70 min, 34 min | 69 min, 41 min | 167 min, 57 min |

The protocols added with v2 frozen (commit `a740385`, the same RTL as v2) went through the flow
too: precheck passed and all 24 end-to-end tests passed on the gate-level netlist.

v3 came out at 60.6%, not the 44% that scaling v2 by the Yosys cell count predicted. Flip-flops
grew in proportion (1,327 to 5,239), but buffers grew faster: about 16,400 of the 46,061 cells
are buffers, inserted to drive the program memory's write path and to fix hold times.

v3's slew, capacitance and antenna violations are warnings, and the precheck passed with them.
All of them are in the program memory's write path, which fans out to every word:

- each bit of the instruction being written (the high byte held in `prog_hi`, and the bus
  write data) drives one input of each of the 256 words, through a tree of small buffers; a few
  of those buffers drive more than their limit, and one long branch breaks the antenna rule;
- the word-select decode for one 32-word block drives 32 words.

This path is used only while the host loads a program, and it meets timing, but it would only
get worse as the chip fills. Since that run each block of program memory holds its own copy of
a write for a clock before it goes in (`src/pemu_progmem.v`), so a write bit drives the 32
words of one block, from a register beside them. A read on the clock the held write goes in
returns the held word, so the chip behaves as before, clock for clock; the chip model did not
change, and a new lockstep test covers the one case where the difference could show. This
version has not been through the flow yet.

GitHub marks these runs as failed. That is the `viewer` job only: it publishes a render of
the layout to GitHub Pages, which is off while the repository is private.

Locally:

- `make lint`: Verilator 5.050 with `-Wall` reports nothing. (`-Wno-DECLFILENAME` is needed
  because the template calls the top-level file `project.v`.)
- `make synth`: Yosys maps the chip to about 17,400 generic gates and flip-flops (v2: 4,900),
  with a longest path of 33 gates (v2: 28). Before the held program writes it was 19,400
  and 29. The held write adds one 2-to-1 multiplexer to the fetch path. The rest of the
  difference is how ABC happens to map the same logic: with the held write but without that
  multiplexer, the path comes out at 31. This is a rough guide only: it uses no IHP cells and
  does no placement or routing, and only the flow's timing analysis says what the change
  costs.

## Not covered yet

- No formal properties and no FPGA run.
- The top level synchronises every input, so a program sees its inputs two clocks late. The
  emulator does not model this. The end-to-end tests run with it at each program's own clock
  divider (a tenth of it for 1-Wire and PS/2); a program running at one or two clocks per tick
  has to allow for it.
- Only the PS/2 model gives its lines a rise time. The I2C and 1-Wire models, also open drain,
  rise at once.
- The chip does not stop the host from taking a block of program memory from a running
  engine; `host.Layout` is what keeps programs apart. The chip model raises an error if an
  engine runs from a block it does not own, so the tests would notice, but a host that keeps its
  own books could get it wrong.
- There is no driver for the demo board's RP2350 yet. `sw/pemu/host.py` builds the SPI bytes;
  sending them from MicroPython is not written.
