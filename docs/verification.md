# Verification

The design is checked in layers. Each layer is tested against something written independently
of it, and a mutation check then tests the tests.

| Layer | Checked against | Where |
| --- | --- | --- |
| Assembler and emulator | Hand-written expectations, one behaviour per test | `sw/tests/test_pemu.py` |
| Chip model: four engines, shared memory and pins, host registers | Hand-written expectations | `sw/tests/test_chip.py`, `test_host.py` |
| Firmware, all 23 programs | Bus models that follow the protocol, not the program | `sw/tests/` |
| Firmware on several engines at once | The same bus models, and each other | `sw/tests/test_multi.py` |
| RTL: the four engines with their memory, pins and registers | The chip model, compared at every tick | `test/engine/` |
| The whole chip, through its pins | An SPI host and the same bus models | `test/test.py` |
| The signals on the chip's pins | sigrok's protocol decoders, written by others | `test/sigrok.py` |
| RTL: the FIFOs, the program memory, the SPI interface | Reference models, proved equal for every input sequence | `formal/run.py` |
| All of the tests | Deliberately broken RTL and firmware | `test/mutation.py` |

Run everything with `make test`, the proofs with `make formal`, the mutation check with
`make mutation`, and the sigrok check with `make sigrok`.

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
  high or touches any other pin. A register read also runs with both lines as slow to rise as
  the specification allows (1 us in standard mode and 0.3 us in fast mode, 30% to 70%), with
  the timing checked at the level that reads high.
- **UART receive:** start edges at every eighth of a tick, bytes back to back with the sender
  2% fast and 2% slow, a framing error, and a glitch too short to be a start bit.
- **SPI target:** in all four modes, the measured fastest clock at every alignment, MISO released while CS is
  high, a transaction cut short mid-byte, and a reply that arrives late.
- **I2C target:** only its own address is acknowledged, writes and reads, a write then a read
  after a repeated START, a STOP followed at once by a START, and a slow host in both
  directions: the clock is stretched and no byte is lost. Bus timing is checked throughout,
  including when the target is the one releasing the clock, and with the slowest rise time
  standard mode allows.

- **JTAG:** IDCODE after a reset, and a reset from any state; the IR captures `...01` and
  updates; a USER register written and read back at lengths from 1 to 65 bits and at 1,100
  bits (more than one bytes command); BYPASS delays by one bit; two TAPs in a chain with
  different IR lengths; and a host that is slow to send. TMS and TDI must be steady on the tick
  before and the tick after every rising edge of TCK.
- **WS2812:** every pulse is judged against the datasheet's windows (a 0 high for 250-550 ns
  and low for 700-1000, a 1 high for 650-950 and low for 300-600), and only 50 us low latches.
  Frames reach every LED in a chain at 25, 50 and 60 MHz; frames shorter and longer than the
  chain; a second frame; and a host pause in the middle of a frame.
- **1-Wire:** the master's pulses are checked against standard-speed timing (a reset of 480-960
  us and 480 us before the next slot; a slot low for 1-15 or 60-120 us, at least 60 us apart,
  with 1 us of recovery). Presence pulses at both ends of the standard's range, on a bus that
  rises at once and on one that takes 8 us, a device that holds a 0 for only the minimum 15 us,
  an empty bus, READ ROM, MATCH ROM with two devices, the scratchpad with its CRC, and a ROM
  search over five devices. The bus takes 2.5 us to rise after it is let go, and a search and a
  read run on a bus that takes 8 us (about 4.7k and 1.4 nF), with the 1 us high between slots
  measured from when the bus has risen. The chip checks the CRC8 of a ROM and of scratchpads of
  random data, good and with one of the 72 bits sent wrong (the device model can flip a bit, as
  noise on the bus would).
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

- **Low-speed USB:** the device model times the host's transitions with its own clock and
  decodes NRZI, bit stuffing and the SYNC itself. It checks the PIDs, and the CRC5 and CRC16
  with its own shift-register CRCs (they agree with the host driver's, written differently,
  on every token and on random data, and with bytes from real bus captures). It also checks
  that each host transition is within 25 ns of its place, the width of the host's EOP, and the
  gaps on the bus: at least 2 bit times before any host packet, data within 16 bit times of
  its token, the handshake within 7.5 bit times of the device's data, and never the host
  driving while the device does. It answers 2 to 7.5 bit times after the host, with its clock
  off and its transitions moved at random, and can NAK, leave out bit stuffing or send a bad
  CRC. Tests: enumeration, keyboard reports with NAKs between them, runs of 1s both ways, a
  device clock 1.5% off either way with each transition moved by up to 75 ns, late and early
  replies, a timeout of 16 to 18 bit times, a stuffing error (the packet is not acknowledged
  and comes again, even one whose CRC looks good up to the error: a search found such a
  packet), a bad CRC (not acknowledged, so it comes again), and a device unplugged during its
  EOP, which leaves the bus in SE0: the chip gives up within 8 bit times and raises flag 3.
- **DALI** (`test_dali.py`): a DALI control gear model (`DaliGear`, from IEC 62386-101 and
  -102) and a controller model (`DaliController`), on a bus any device pulls low. Both decode
  frames with a receiver that follows the standard's receiver table (half bits 333.3 to 500 us,
  double half bits 666.7 to 1000 us, 2.4 ms of idle to end a frame) and hold the other side to
  the transmitter table (366.7 to 466.7 us, 733.3 to 933.3 us). The gear model checks a
  controller's spacing (22 Te between forward frames, 2.4 ms after a backward frame), answers 5.5
  to 10.5 ms after a frame, at any speed and jitter asked for, and does the random address
  search; the controller model checks that an answer starts 5.5 to 10.5 ms after its frame.
  The gear model can leave an edge out of an answer. Tests of the controller: queries and
  levels; answers at both ends of the window; a gear 10% fast and slow with jitter, and at the
  ends of what a receiver must take (half bits of 333 and 500 us); two gear answering at once,
  at the same time (a good frame) and at different times (garbled); an answer with an edge
  missing; a 24-bit frame; and commissioning four gear by the random address search. Tests of
  the gear: answers and levels, timed by the controller model; a controller off speed and
  jittery; 24-bit frames (one whose first 16 bits are a query to this gear), and other gear's
  answers, dropped; a frame 2.4 ms after a collision; a host that answers late, and one that
  answers part way through the window; being commissioned beside two model gear. And the two
  programs on one chip model, sharing a pin with two model gear: the chip's controller gives all
  three short addresses, its own gear among them.
- **Low-speed USB device** (`test_usb_dev.py`, two engines on the chip model with
  `pemu.usb_dev` as their host): a USB host model (`LowSpeedHost`) that drives transactions
  and checks the device against the standard. It decodes the device's packets from the times
  of their transitions with its own decoder and CRCs, and checks that the device answers 2 to
  6.5 bit times after the host's EOP, that each transition is where the device's own bit clock
  puts it, the SYNC, stuffing, PID, CRC16 and a whole number of bytes, and an EOP of 1.25 to
  1.5 us; nobody may drive the bus while the other does. It can send a bad CRC5 or CRC16, leave
  out stuffing, and leave the device's data without an ACK. Tests: enumeration as Linux does it
  (a reset, 64 bytes of the device descriptor at address 0, another reset, SET_ADDRESS, the
  descriptors, SET_CONFIGURATION), the HID report descriptor and SET_IDLE, keyboard reports
  with NAKs between them, a report or a descriptor packet the host did not take going again
  with the same toggle, requests it does not know stalled, tokens and data for five other
  addresses ignored, a bad CRC5 to either endpoint and a bad CRC16 left unanswered, stuffing
  errors (one where the EOP comes in place of the stuffed 0 after six 1s, so the CRC up to it
  is good), keep-alives, a bus reset, a control read the host gives up on, a report that holds
  up endpoint 0 until it is polled, gaps of 2 and 7 bit times between the host's packets, and
  a host clock 0.5% off with each transition moved by up to 50 ns. The device answers 3.0 bit
  times after the EOP, and its transitions are within a tick of its clock.
- **10 Mbit/s Ethernet** (`test_eth.py`, two engines on the chip model at 40 MHz, with the host
  streaming over the wide link at 17 clocks a byte): a talker that puts frames and link pulses on
  the line at times that are not tied to the chip's clock, with its own clock error and jitter,
  and a listener that holds what the chip sends to the standard: 50 or 100 ns between edges, an
  edge in the middle of every bit, an end mark of at least 250 ns, 9.6 us between frames, the
  preamble and the FCS, and link pulses of 100 ns, 8 to 24 ms apart.
  - Sending: 64, 65, 333 and 1,518 bytes; frames back to back, 9.6 to 12 us apart; waiting for
    another station to finish; another station's carrier starting at each tick of the wait, long,
    short, or as short as a link pulse; a collision at six points in a frame (it stops 32 bits
    after it notices, and sends again after a restart); a host too slow, whose frame is cut short.
  - Receiving: the same sizes; four frames 9.6 us apart from a clock 200 ppm off either way, with
    each edge moved by up to 13.5 ns, at four phases; frames after link pulses, and with either
    idle level; a frame with one bit wrong at three places, flagged; a host too slow, whose frame
    is flagged and the next one good.
  - Two chips, each sending to the other.

  The limits come from the [UNH-IOL 10BASE-T test
  suite](https://www.iol.unh.edu/sites/default/files/testsuites/ethernet/CL14_MAU/MAU_Test_Suite_v5.2.pdf)
  (received edges 13.5 ns out, link pulses every 16 ms give or take 8, frames 9.6 us apart) and the
  [CS8900A's datasheet](https://www.manualsdir.com/manuals/466525/cirrus-logic-cs8900a.html?page=118) (the
  same 13.5 ns, link pulses of 60 to 200 ns, 250 ns of end mark). The clock tolerance of 100 ppm is
  the one the competition's FAQ gives. The jam of 32 bits is quoted from memory of the standard.

  Measured beyond the tests, on random frames of 64 to 1,518 bytes at random phases and clock
  errors up to 200 ppm: with each edge moved at random by up to 5, 10, 12 or 13.5 ns, 300 of 300
  arrived at each; at 15 ns, 214 of 300. With every edge off by the full amount, early or late at
  random, 120 of 120 at 12 ns, 27 at 12.5 ns and 1 at 13.5 ns. No damaged frame was passed as good.

- **Bus debugging** (`sw/tests/test_debug.py`):
  - The recorder is compared with an onlooker written from the I2C rules, `I2cMonitor`. The two
    see buses drawn step by step at the shortest times of fast mode and fast mode plus (0.26 us
    high, 0.5 us low), with data that changes as early and as late as is allowed: random transfers
    with repeated STARTs, empty ones, and bytes cut short after every number of bits. It also joins a
    bus in the middle of a transfer, and may never drive a pin. The onlooker and the drawing were
    first tried on each other, on 3,000 random buses.
  - The injector works on a live bus between the controller firmware and a device: every bit of two
    bytes forced low at 100 kHz and at 385 kHz with slow edges, a bit that is low already, a byte
    the device sends, an ACK for a device that is not there, and the clock held at four places for
    10 to 102 us, with every other clock unchanged. It leaves other addresses, the other direction
    and later transfers alone, and gives up when the transfer ends first. The bus timing is checked
    throughout, and in every transfer the recorder and the onlooker must agree.
  - The timer: 720 random levels from 6 to 1,500 ticks are each right to 1 tick, or to 5 beside a
    rollover of its counter, and errors do not add up. From a line of text at 9,600 baud to 1
    Mbaud, the host finds the bit time to 0.5%, loads the UART receiver at that speed, and reads
    the next text.

  Measured beyond the tests: the recorder followed all of 60 random buses at 1.9 MHz (0.32 us low,
  0.2 us high), and lost some at 2.3 MHz.

## Firmware on several engines

`sw/tests/test_multi.py` runs the firmware in the chip model (`sw/pemu/chip.py`), several
programs at a time, each loaded through the same host code that drives the real chip:

- **Four protocols side by side:** UART transmit and receive, the SPI controller with its
  device model, and WS2812 LEDs, on four engines with four clock dividers. The UART transmitter
  is looped back into the receiver, and the LED and SPI models check their timing as before.
- **One program on two engines:** the UART transmitter on two pins at two speeds.
- **USB beside three other protocols:** the USB host, in four blocks, enumerates a device with
  a clock 1% fast and jittery transitions while UART out and back and the LEDs run on the other
  three engines, with seven of the eight blocks of program memory in use.
- **Debugging a bus:** the I2C controller, target, recorder and fault injector on four engines, in
  seven blocks, with only pull-ups outside; and the demo (`sw/demo.py`), which loads one of the four
  engines again, twice, while the other three keep the bus going.
- **The chip talking to itself:** the I2C controller and target on two engines, sharing SCL and
  SDA with only pull-ups, with the I2C bus timing checked; and the SPI controller and target on
  two engines in all four modes.

## RTL against the chip model

The chip model is the golden model. `test/engine/test_engine.py` runs programs in the model and
in `src/pemu_cluster.v` (four engines, the program memory, the pins and the host's registers) at
the same time, with the same pin inputs and the same register accesses, one per clock at most,
as the SPI interface makes them. At every tick these must be identical: each running engine's
`pc`, `x`, `y`, `isr`, `osr`, CRC and delay counter, its FIFO levels and flags, `uo_out`,
`uio_out`, `uio_oe`, the summary byte, the wide link's handshake and every register of the
Manchester decoder. Every register the host reads is also compared, before the clock edge that
takes it.

Each program is loaded the way the host loads it: block owners, then the instructions, then the
settings, then a start. A single program goes on a different engine and at a different address
in each test, and the blocks it does not use are given to random engines, which must make no
difference.

Six kinds of run:

- **The firmware.** Each of the fourteen programs that run alone, with its bus model attached, at its own clock
  divider and at a second one (one clock per tick for all but the SPI target, which needs
  three); the two SPI programs in all four modes. The I2C target is fed what it saw when the
  I2C controller firmware talked to it in the emulator. The USB device's two programs run
  together, with `pemu.usb_dev` as their host and the USB host model on the bus: enumeration,
  with the restart of both engines that a new address takes, a NAK and a report.
- **Several engines at once:** the I2C controller and target on one chip; UART out and back,
  an SPI controller and WS2812 LEDs on four engines; and 30 sets of four random programs on
  four engines at once, sharing pins and fed by one host, compared at every clock. These must
  have had two engines driving one `uo` pin, two driving one `uio` pin, and one `uio` pin
  driven high and low at once, at least 50 times each. In half of the random sets the programs
  read what the Manchester decoder makes of a random line, and a quarter of the random programs
  use CRC-32.
- **An engine started just after a write.** Program memory holds each write for a clock before
  it goes in (see the Tiny Tapeout flow below). An engine started on the clock after a word of
  its program is written must run its first word: the new one if that write was to the first
  word, read from the held write, and the one in memory if it was to any other word.
- **Random programs.** 300 programs of random valid instructions, 400 ticks each (120,000
  ticks), each on a random engine at a random address. Settings, pin inputs and host behaviour
  are random too, including a careless host that writes to a full FIFO and reads from an empty
  one. Bits that an instruction ignores are randomised as well.
- **DALI:** the controller against two model gear, one 10% fast answering at 10.4 ms and one
  10% slow at 5.6 ms, and the gear against a controller model and another gear, each at one and
  three clocks per tick.
- **Ethernet:** the decoder alone on frames with edges moved by up to 0, 13.5 and 40 ns (the last
  loses its place often, which takes it through its rarest paths); and both programs, receiving a
  good and a damaged frame, waiting, sending, and jamming on a collision.
- **Directed tests for what random programs do not reach:** WATCHes of 256, 255 and 1 ticks,
  and the largest clock divider, 65,536 clocks a tick, then back to one, so that every bit of
  the divider's counter and of its setting goes both ways (coverage found that no test had
  used a divider above a few thousand).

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

- **DALI:** the controller on engine 0 and the gear on engine 1, on one pin with a model gear,
  at ten times DALI's speed: the controller queries and sets the chip's own gear, and both gear
  answer a broadcast at once.
- **Bus debugging:** the I2C controller, target, recorder and fault injector on one chip. A bit
  is forced low and an ACK is faked, and the host reads the recorder's log as it comes. In a second
  test the timer measures a serial line, and the receiver loaded in its place reads the next text.
- **Every pin both ways:** a program reads `ui[0..7]` and `uio[0..7]` and drives `uo[0..6]`
  and `uio[0..7]` while the host walks a 1 and a 0 across each, then lets the `uio` pins go;
  and a flag from engines 1, 2 and 3 shows in the summary byte. Coverage found that the other
  tests left fifteen of the top level's pin bits unused, so a swap of two pins in its wiring
  (three mutants, below) went unnoticed.

- **The wide link:** at three SCK speeds, one of them the limit of clk/8: registers read and
  written in a row, the handshake while an RX FIFO empties and a TX FIFO fills, a transaction cut
  short after half a byte, and a change of width that only counts from the next transaction.
- **Ethernet,** with the chip at 40 MHz and SCK at 5 MHz: three frames in, 9.6 us apart, from a
  clock 200 ppm off with 13.5 ns of jitter, the middle one damaged; two frames out; a collision, and
  the frame again after a restart. Once with short frames only, and once with frames of 1,518 bytes
  among them.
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
  controller connects and writes and reads a debug register, the I2C controller reads a
  register from the I2C device with clock stretching on every bit, and the USB host resets a
  device, reads its device descriptor and gives it an address. The USB device, on two engines
  with `pemu.usb_dev` as the chip's host, is enumerated by the USB host model and sends a
  keyboard report. The UART receiver is fed
  bytes on `ui[3]`, the SPI target is driven by an SPI controller, and the I2C target is
  written to and read by the I2C controller firmware running in the emulator. A second
  program is loaded without a reset in between.
- **Several engines:** the UART transmitter on one engine looped back to the receiver on
  another; the I2C controller and target on two engines talking over the chip's own pins with
  pull-ups; and a program loaded and started on one engine while another keeps running. 1-Wire and PS/2 run at a tenth of their clock
  divider, with their bus models counting each clock as 200 ns: the chip as it would run from
  a 5 MHz clock, in a tenth of the simulation time. USB runs the other way, at a fifth of its
  speed (a bit is 3.2 us), so that the test's SPI host, which polls the status register
  between transfers, keeps the 4-byte FIFOs moving.

## The signals, read by sigrok

The bus models and the firmware were written for the same project, so both could rest on the same
wrong idea of a protocol. sigrok's protocol decoders were written by other people. `make sigrok`
(`test/sigrok.py`) runs the end-to-end tests on the RTL with the chip's pins recorded, gives the
lines of each bus to `sigrok-cli`, and compares every line it reports, its warnings and errors
included, with what the test sent and received. With sigrok-cli 0.7.2 and libsigrokdecode 0.5.3
it agrees on all 20 recordings:

| Bus | What sigrok reads |
| --- | --- |
| UART, transmit and receive | the bytes, with no framing warning |
| SPI controller in modes 0-3, SPI target | the bytes both ways, for each time CS is low |
| I2C controller, target, and both on one chip | START, the address, every byte with its ACK or NACK, the repeated START, STOP |
| I2C with faults injected | the bit forced low, and the ACK from a device that is not there: the same as the chip's own recorder |
| JTAG | the TAP's states, both IDCODEs, the IR scan, the USER register written and read back |
| SWD | the line resets, the switch from JTAG, DPIDR, CTRL/STAT written and read, each with OK |
| WS2812 | both colours, and the reset |
| 1-Wire | the reset, the presence pulse, READ ROM and the ROM |
| PS/2 | the keyboard's three bytes and the host's command, all with good parity |
| CAN | a standard frame each way and an extended one: identifier, length, data, ACK, end of frame |
| USB host | the bus reset, GET_DESCRIPTOR and SET_ADDRESS packet by packet, good CRCs |
| USB device | the enumeration, SET_CONFIGURATION and a keyboard report, good CRCs |
| DALI | commands by name, the level, two answers; the third, from two gear at once, is unreadable, as it should be |

Ethernet is the one protocol it does not cover: sigrok has no decoder for 10BASE-T. Its frames'
FCS is computed by Python's `zlib`.

Three things to know about it:

- To keep the simulation short, the tests run USB at 1/4.8 of its speed, and 1-Wire, PS/2 and
  DALI ten times too fast. sigrok is told a sample rate that puts them back at the protocol's own.
- sigrok's PS/2 decoder reports a frame of 11 clocks at the 12th falling edge, and so loses the
  start of a frame that follows. The script gives it the frames in pieces, with a clock after each.
- It reads the data and does not judge timing margins; the bus models do that.

The check was tried on spoiled recordings: on each kind of bus, one edge near the middle was held
back by about a bit or half a clock. It noticed every one but an SPI CS edge moved while the
clock was still idle, which changes no data; nine edges inside the SPI transfer were all noticed.

## Formal checks

Simulation shows that the RTL is right for the inputs the tests give it. `formal/run.py`
proves three modules right for every input sequence. Each module's properties sit in an
`ifdef FORMAL` block at the end of its own source, which synthesis, lint and simulation never
see: a reference model written from the module's description, and assertions that the module
and the model agree. Yosys turns each module into SMT-LIB, and `yosys-smtbmc` with Z3 proves
the assertions twice over: on every clock from reset up to a bound, and by induction (if they
hold for k clocks in a row, they hold on the next, from any state). Together that is every
clock, for ever. Each runs in a few seconds; CI runs them on every push.

| Check | Reference model | Proved |
| --- | --- | --- |
| `pemu_fifo.v` | A queue of up to four entries, kept as a shift register | The same entries in the same order, and the same level, full, empty and oldest entry, whatever is written, read and cleared, including writes when full and reads when empty |
| `pemu_progmem.v` (one block, 32 words) | The memory as it was before writes were held: it writes at once | Reads the same, clock for clock |
| `pemu_host.v` | An SPI decoder that counts rising SCK edges from CS falling | When each register access happens and to which register, what is written, when a FIFO byte is taken, and what MISO shows on every rising edge, for any transaction and any CS or reset in the middle of one; and the same on the wide link, with its three extra lanes and its handshake |

The assumptions are what the rest of the chip promises, and each is stated where it is made:
the SPI host uses mode 0 (SCK low when CS falls); and the program memory's read address does
not change from a write to the next clock, and nothing writes it during reset. Without the
address assumption the memory proof fails, which shows that the held writes really depend on
it. The cluster keeps it by construction (`src/pemu_progmem.v` says why), and the host
interface proof covers the reset half.

That last part found something. The comment in the memory said the host interface makes no
register accesses in reset, but its write and read strobes were combinational, so a reset
arriving on the last SCK edge of a byte could still make one access on its first clock. Only
a program memory word could have been written that way, and a program loaded across a reset
is lost anyway, but the claim was not true. The strobes are now gated with the reset, and the
proof shows it.

The proofs catch every mutant in these three modules on their own (20, `make mutation` runs
them as the `formal` group), including two that no simulation test can see: a register access
on the first clock of a reset, and a FIFO that ignores CLEAR (the end-to-end tests clear FIFOs
through `pemu_core.v`, whose own mutant is caught).

## Coverage

`make coverage` (`test/coverage.py`) runs the end-to-end and lockstep tests again under
Verilator with coverage on; they pass under it as under Icarus, so the RTL tests have two
simulators. Verilator counts lines (statements), branches (each arm of an `if` or `case`),
condition terms, and toggles (each bit of each signal going 0 to 1 and 1 to 0). The two
suites put the RTL under different testbenches, so the script joins their points by position
in the design (file, line, signal, and the hierarchy from the cluster or the chip's top down),
and a point counts if either suite reached it. Generate loops are folded: the four engines'
points are one set.

| File | Lines | Branches | Condition terms | Toggles |
| --- | --- | --- | --- | --- |
| `pemu_cluster.v` | 21 of 21 | 16 of 16 | 38 of 38 | 1,162 of 1,162 |
| `pemu_core.v` | 34 of 34 | 8 of 8 | 20 of 20 | 476 of 476 |
| `pemu_engine.v` | 40 of 40 | 70 of 70 | 127 of 127 | 1,170 of 1,190 |
| `pemu_fifo.v` | 1 of 1 | 6 of 6 | 9 of 9 | 134 of 134 |
| `pemu_host.v` | 6 of 6 | 22 of 22 | 54 of 54 | 178 of 178 |
| `pemu_manchester.v` | 2 of 2 | 20 of 20 | 35 of 35 | 116 of 116 |
| `pemu_progmem.v` | 2 of 2 | 8 of 8 | 7 of 7 | 136 of 136 |
| `project.v` | 3 of 3 | | 5 of 6 | 253 of 256 |
| all | 109 of 109 | 150 of 150 | 295 of 296 | 3,625 of 3,648 |

The 24 points missed cannot be reached, and the script names them and fails on any other:
twenty toggles of the ten bits that are 0 in the fixed upper halves of CRC-32's polynomial and
check value; Tiny Tapeout's `ena`, which the design ignores and the tests hold high; the
cluster's `uo[7]`, which MISO replaces and no program may drive; and a term of the `_unused` sink
that tells the linter a signal is unused on purpose, constant by design.

The first measurement found two gaps, both now closed:

- No end-to-end test used fifteen of the top level's pin bits (`ui[0..2]` and `ui[4]` in,
  `uio[4..7]` in, `uo[1..3]` and `uo[5..6]` out, `uio[6..7]` out), or raised a flag on engines 2
  and 3. The lockstep tests use every pin, but on the cluster, below the top level's wiring and
  input synchronisers. Three mutants that swap two pins in that wiring passed the other
  end-to-end tests (checked with the new test left out); the new test catches all three.
- No test had used a clock divider above a few thousand, so the counter's top five bits and
  three bits of the setting never changed. The directed lockstep test above runs one at 65,536.

## Mutation check

`test/mutation.py` applies one small change at a time to the RTL or a firmware program and runs
the tests. A change the tests do not catch is a gap in the tests. There are 257 firmware mutants
(39 of them in the USB device, 32 in the bus debugging programs, 29 in DALI, 27 in CAN, 21 in
the USB host, 20 in Ethernet, 13 in PS/2 and 13 in 1-Wire), 32 host-interface mutants (11 of
them in the wide link and the decoder's input, and 3 that swap two pins in the top level's
wiring) and 82 engine and cluster mutants (the engine's 27 from v2; 20 for v3: the shared pins,
the program memory blocks and their held writes, the start address and the registers; 12 for v4:
WATCH, `in timeout`, the CRC unit and its settings; and 23 for Ethernet: the decoder and
CRC-32), and all 371 are caught. The 20 mutants in the modules with formal properties, two of
them only there, are also run against the proofs alone, and all are caught.
A mutant that hangs the simulator, or the software tests, is stopped after 15 minutes and
counts as caught. The whole check was last run after Ethernet was added, on the RTL and firmware of
`310284d`: every mutant was caught, one of them (a USB host that waits for ever) by that limit.
The 32 in the bus debugging programs came later. They changed neither the RTL nor any earlier
program, so only they were run, against the tests that load those programs.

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
- The 1-Wire model's bus rose at once too. With a rise time, the controller's 6 us between
  slots turned out to leave less than the 1 us high the standard asks for once the bus takes
  more than 5 us to rise. The program now leaves 10 us, Maxim's recommended recovery, and works
  up to 8 us, where its read at 14 us becomes the limit. The rise time also lengthened the
  presence pulse the master sees, and a mutant that looked for it 10 us late got past; the
  presence tests now also run on a bus that rises at once. The I2C models gained a rise time at
  the same time and found nothing: both I2C programs wait for SCL to read high before timing
  its high phase.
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

Low-speed USB found two:

- The USB device model allowed the host's transitions to be 0.15 bit out, as loose as it has to
  be for a device. So a host whose first bit of each byte was a tick short passed. The standard
  allows a host 25 ns, and the model now checks that.
- Every test device answered within 6.5 bit times, so a host that gave up after 7 passed. A test
  now measures the timeout (16 to 18 bit times), and a device answers at 7.5.

Instruction set v4 found three more:

- At 32 ticks a bit, the v4 host's tick is 21 ns, inside the 25 ns, and the same mutant, the
  first bit of each byte a tick short, passed again. The standard also limits the error over two
  transitions in a row (paired transitions), and a bit a tick short breaks that limit. The model
  now checks it too.
- With a CRC the chip checks, a host that never acknowledges anything hung the tests instead of
  failing them: the device sent the same packet for ever and the USB driver (`sw/pemu/usb.py`)
  asked again for ever, as it did not count a repeated packet as a retry. It does now, and the
  mutation check also stops the software tests after 15 minutes.
- Nothing let a WATCH run to its longest timeout, 256 ticks (the register holds 0): the random
  programs' pins change too often. A lockstep test now runs watches of 256, 255 and 1 ticks.

One v4 mutant survived because it changed nothing: a WATCH that took its pin's level on every
tick instead of only the first. Any change ends a watch, so until then the level is the one it
started with. It was replaced by one that does change the behaviour.

CAN, written against v4 frozen, found three gaps in its own tests, all closed:

- No frame whose CRC ends in five equal bits, so no test of the stuff bit after a CRC, sending
  or receiving. Random frames end that way only now and then, and these had not; two frames
  chosen to end that way are now sent both ways.
- No extended frame with a dominant SRR bit, which the standard has receivers accept. The bus
  model can now send one, and the receiver must skip it like any other extended frame.
- Nothing started a SOF while the transmitter was waiting to start its own, so it was never
  tested that it joins one. A node whose clock is 2.5% fast now finishes the intermission first,
  as the standard expects such a node to, and the transmitter must start with it and win.

Before those, the CAN bus model found three timing mistakes in the programs themselves
(`docs/isa-notes.md`, "v4, frozen: CAN"): an idle wait longer than the gap between frames, the
receiver resynchronising on late recessive edges during arbitration, and the transmitter
starting a few ticks after another node's SOF.

The USB device, also on v4 frozen, found three gaps in its own tests and one in its program:

- No token with a bad CRC5 went to endpoint 1, so a device that ignored the CRC5 there passed.
- Nothing checked that another device's SETUP left the chip's host alone; a test now checks
  that no control transfer starts from one.
- No stuffing error came where the CRC was still good. Writing the test for that found the bug:
  the receiver took an EOP straight after six 1s, from K, for the stuffed 0 that belongs before
  it (both make D+ fall), so it acknowledged the packet. It now checks for SE0 there.
- One mutant, which watched for the SYNC's bits 4 ticks late, survived because the receiver's
  window is 8 ticks either side and copes; it was replaced by one that changes the behaviour.

The bus debugging programs found four gaps, all closed. Two were in tests that joined a busy bus:
one looked only at the end of the log, and in the other no data looked like the address. The timer was
never started on a line that was already low. And a recorder running at a third of its speed
passed, because the test counted the program's ticks and not nanoseconds.

Ethernet found one gap in its tests, now closed: three mutants that each dropped one of the
transmitter's checks for a quiet line survived. The checks overlap, so a missing one only shows
when a carrier shorter than the wait starts or ends on particular ticks. A test now starts one at
every tick of the wait. Before that, its station model had found two faults in the first decoder
(`docs/isa-notes.md`, "v4, frozen: Ethernet").

DALI found two gaps in its tests, both closed: no backward frame with an edge missing, so a
controller that carried on without a bit's middle edge passed; and no 24-bit frame whose third
byte starts with a 1, the one case where gear that stopped at 16 bits would have taken a frame
as its own. Its models had found three mistakes in the programs before that (`docs/isa-notes.md`,
"v4, frozen: DALI").

Before those, the USB host model found two mistakes (`docs/isa-notes.md`, "v4, frozen: a USB
device"): an idle loop that checked D+ and then D-, so a K arriving between the two looked like
an SE0, and reports pushed before the answer they described, so that a restart prompted by one
could cut off an ACK.

## The Tiny Tapeout flow

Every push runs the Tiny Tapeout `gds` workflow: synthesis, place and route on IHP CMOS5L at
8x4 tiles with a 20 ns clock, the precheck, and the end-to-end tests on the gate-level netlist.

| | v1 (`0f05106`) | v2 (`4e9951a`) | v3 (`cf63bbd`) | v3, held writes (`2e534bd`) | v4 (`4cf8933`) | v4, new tools (`881536c`) | v4, hold margin 0.2 ns (`8df7ac1`) | v4 and Ethernet (`c2b158d`) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Engines, program memory | 1, 32 instructions | 1, 64 instructions | 4, 256 instructions | 4, 256 instructions | 4, 256 instructions | 4, 256 instructions | 4, 256 instructions | 4, 256 instructions |
| Precheck | passed | passed | passed | passed | passed | passed | passed | passed |
| Setup, hold violations | none | none | none | none | none | none | none | none |
| Worst setup slack, slow corner | | | 2.1 ns | 5.1 ns | 3.5 ns | 2.9 ns | 2.7 ns | 2.5 ns |
| Slew, capacitance, antenna warnings | none | none | 22, 14, 1 net | 2, 14, none | 9, 20, none | 10, 8, none | 11, 9, none | 31, 13, none |
| Gate-level end-to-end tests | 12 of 12 passed | 16 of 16 passed | 28 of 28 passed | 28 of 28 passed | 29 of 29 passed | 33 of 33 passed | 33 of 33 passed | 38 of 38 passed |
| Standard cells after place and route | | 9,898 (1,327 flip-flops) | 46,061 (5,239 flip-flops) | 41,973 (5,423 flip-flops) | 48,531 (5,691 flip-flops) | 45,397 (5,691 flip-flops) | 48,897 (5,691 flip-flops) | 52,583 (5,784 flip-flops) |
| Effective utilisation | 6.7% | 11.1% | 60.6% | 59.4% | 63.8% | 63.2% | 67.9% | 70.9% |
| Build time, then precheck | 70 min, 34 min | 69 min, 41 min | 167 min, 57 min | 105 min, 64 min | 219 min, 57 min | 114 min, 49 min | 153 min, 60 min | 128 min, 51 min |

The protocols added with v2 frozen (commit `a740385`, the same RTL as v2) went through the flow
too: precheck passed and all 24 end-to-end tests passed on the gate-level netlist.

v3 came out at 60.6%, not the 44% that scaling v2 by the Yosys cell count predicted. Flip-flops
grew in proportion (1,327 to 5,239), but buffers grew faster: about 16,400 of the 46,061 cells
are buffers, inserted to drive the program memory's write path and to fix hold times.

The slew, capacitance and antenna counts are warnings; the precheck passes with them. In the
first v3 run (`cf63bbd`) all of them were in the program memory's write path, which fanned out
to every word:

- each bit of the instruction being written (the high byte held in `prog_hi`, and the bus
  write data) drove one input of each of the 256 words, through a tree of small buffers; a few
  of those buffers drove more than their limit, and one long branch broke the antenna rule;
- the word-select decode for one 32-word block drove 32 words.

So each block of program memory now holds its own copy of a write for a clock before it goes
in (`src/pemu_progmem.v`, commit `2e534bd`), and a write bit drives the 32 words of one block
from a register beside them. A read on the clock the held write goes in returns the held word,
so the chip behaves as before, clock for clock; the chip model did not change, and a lockstep
test covers the one case where the difference could show. In the flow this removed the
antenna violation and 20 of the 22 slew warnings, saved about 4,000 cells, and the setup slack
at the slow corner went from 2.1 ns to 5.1 ns, although the change put a multiplexer on the
fetch path. The build was an hour shorter.

The 14 capacitance warnings that are left are a different kind. None is a large fanout: each
is a small buffer driving 8 to 17 loads on a wire that crosses the die. They carry the shared
program-write registers (`prog_hi` and `prog_addr`, out to the eight blocks) and the bus write
data (out to every engine's registers), signals that have to reach all over the chip whatever
the RTL does. The worst is 25% over the 0.3 pF limit. The flow sizes buffers for slew and
capacitance once, before routing, from estimated wire lengths, and the step that does it again
with the routed wires (`RUN_POST_GRT_DESIGN_REPAIR` in LibreLane) is off in the Tiny Tapeout
configuration. Timing is computed with the real loads and passes, and so do the gate-level
tests. `src/config.json` turned that step on for the next run (commit `c52ac3b`, which also
added the USB host). It ran, inserted about 1,570 buffers for fanout and re-routed, but the
same 14 buffers were over the limit afterwards, by the same amounts, and the final netlist had
only 9 more cells: the overloads only show with the detailed-route wire lengths, after that
step. The build took 144 minutes instead of 105. Everything else held: precheck passed, no
setup or hold violations (4.7 ns of setup slack at the slow corner), 3 slew warnings, no
antenna violations, 41,982 cells at 59.4%, and all 29 end-to-end tests passed on the
gate-level netlist, the USB host among them (10 minutes of the gate-level run). The setting
was taken out again after that run.

Instruction set v4 (`4cf8933`) passed as well: precheck, no setup or hold violations, and all 29
end-to-end tests on the gate-level netlist. The next run (`b4a6d31`), with the same RTL and the
CAN, 1-Wire CRC and unplugged-USB tests added, passed all 30 on the gate-level netlist, and its
layout matched in all 195 of the flow's final metrics. The USB test took 15 minutes of the
46-minute gate-level run, and CAN 8. The run after (`c31328b`), still the same RTL, added the
USB device and passed all 31; that test took 17 minutes of the hour the gate-level run took. Its
layout is the same too. v4 against v3 with the USB host (`c52ac3b`), both on the older tools:

- 48,531 cells instead of 41,982 (16% more), but only 7% more area (770,563 um2 of cells
  instead of 717,579), so utilisation went from 59.4% to 63.8%. Most of the new cells are
  small: logic gates went from 19,125 to 23,757 and inverters from 289 to 1,146, and there are
  268 more flip-flops (the CRC registers, the `watch` counts and the new settings). In Yosys's
  generic gates the chip went from 17,378 cells to 18,824, 8% more.
- Setup slack at the slow corner went from 4.7 ns to 3.5 ns. The logic that decides whether an
  instruction completes now also compares the `watch` count with its timeout and the CRC with
  its check value, and that decision drives the pins and the next fetch address.
- The 9 slew warnings are 4 nets in that logic, the worst 32% over the limit. The 20
  capacitance warnings (18 at the slow corner) are the same kind as before: buffers on the
  held write registers of program memory block 0 and on the bus write data, the worst 29% over
  its limit. Timing is computed with the real loads and passes.
- Like the earlier runs, it also reports fanout warnings (416, against 383 for `c52ac3b`), and
  382 of them are clock-tree leaf buffers driving 9 to 20 flip-flops against a guideline of 8.
  The precheck accepts all of these.
- The build took 219 minutes, against 144 for `c52ac3b` and 105 for `2e534bd`.

The CI test job ran the formal proofs for the first time with this push, with Ubuntu's Yosys,
and all three passed.

The run on `881536c` added DALI and the test of every pin and passed all 33 on the gate-level
netlist; DALI took 16 minutes of the 55. The RTL had not changed since `4cf8933`, but the layout
did, because the tools had. The workflow follows Tiny Tapeout's `ttihp27a` tag, and between the
two runs that went from LibreLane 3.1.0.dev4 to 3.1.0 (the last step the day before this run),
from Yosys 0.69 to 0.72, and to a newer IHP process kit (`e73adb40` instead of `89d42ee6`).
Against the earlier v4 layout:

- 45,397 cells instead of 48,531, with the same 5,691 flip-flops, and 763,919 um2 of cells
  instead of 770,563: 63.2% utilisation.
- Setup slack at the slow corner went from 3.5 ns to 2.9 ns.
- Hold slack at the fast corner went from 0.103 ns to 0.003 ns. There is no violation, and the
  figure already has 0.25 ns of clock uncertainty and a 5% derating taken off, but almost
  nothing is left beyond them. The clock tree is more skewed than before (0.59 ns against
  0.42 ns at that corner).
- 10 slew warnings instead of 9, 8 capacitance warnings instead of 20, and 21 fanout warnings
  instead of 416.

Because of the hold figure, `PL_RESIZER_HOLD_SLACK_MARGIN` in `src/config.json` has been raised
from the Tiny Tapeout default of 0.1 ns to 0.2 ns; it is the only setting there that differs from
the default. The flow repairs hold once, right after building the clock tree and before routing,
and stops when its estimate reaches that margin. In this run it stopped at 0.100 ns, after
inserting 6,478 delay cells (16% more cell area), and by the end of routing nearly all of that
was gone.

The run on `8df7ac1` tested the new setting and nothing else: same RTL, same tools and process
kit, the same synthesis result, and no other difference in the resolved configuration.

- Hold slack at the fast corner went from 0.003 ns to 0.157 ns (typical corner 0.19 ns to
  0.40 ns, slow corner 0.53 ns to 0.82 ns). The repair inserted 9,913 delay cells instead of
  6,478 and reached its 0.200 ns.
- That is 48,897 cells instead of 45,397, and 820,365 um2 instead of 763,919: 67.9% utilisation
  instead of 63.2%. Setup slack at the slow corner went from 2.9 ns to 2.7 ns.
- 11 slew, 9 capacitance and 27 fanout warnings, against 10, 8 and 21. No antenna violations.
- Precheck passed, and all 33 end-to-end tests passed on the gate-level netlist. The gate-level
  run took 105 minutes instead of 55: every test, short or long, ran at about half the speed,
  which points to a slower CI machine rather than to the netlist.

The run on `c2b158d` was the first with Ethernet's additions:

- 52,583 cells instead of 48,897, and 856,433 um2 instead of 820,365: 70.9% utilisation instead of
  67.9%. `make synth` had suggested one point rather than three. Of the 36,000 um2, logic is 15,600,
  timing repair 10,800, other buffers 6,100 and flip-flops 4,600.
- Setup slack at the slow corner went from 2.7 ns to 2.5 ns, and hold slack at the fast corner from
  0.157 ns to 0.203 ns.
- 31 slew, 13 capacitance and 25 fanout warnings, against 11, 9 and 27. No antenna violations.
- Precheck passed, and all 38 end-to-end tests passed on the gate-level netlist, in 63 minutes. The
  two Ethernet tests took 6 of them.
- The flip-flop on the falling edge brought in the first paths of half a clock. They are not the
  limit: at the fast corner, where they set the worst figures, 6.2 ns is left from the pin and 9.6 ns
  between flip-flops.
- How far apart the two samples of `ui[3]` really are decides how well the decoder works, and
  neither the timing report nor the gate-level run (which has no delays) shows it. In the netlist the
  two flip-flops share one input buffer, and each is five buffers deep in the clock tree, with one
  inverter more for the falling edge. That leaves the skew of the tree, at most 0.6 ns, and
  whatever the board's clock is off from an even duty cycle. On the chip model, with random jitter
  up to 13.5 ns and the falling-edge sample moved by 0, 0.6 or 1.25 ns either way (1.25 ns is a duty
  cycle of 45% or 55%), 4,499 of 4,500 frames arrived; the one lost was at 1.25 ns. Moved by 4.17
  ns, a duty cycle of a third or two thirds, 1,198 of 1,200 did. The demo board's own software makes
  40 MHz by halving an 80 MHz clock, which gives an even one.

The run on `881536c` was also the first with every job green. The `viewer` job, which publishes
the layout to GitHub Pages, had failed on all the runs before it because Pages was off while the
repository was private. The latest layout is at <https://hem810.github.io/protocol-emulator-asic/>.

Locally:

- `make lint`: Verilator 5.050 with `-Wall` reports nothing. (`-Wno-DECLFILENAME` is needed
  because the template calls the top-level file `project.v`.)
- `make synth`: Yosys maps the chip to about 19,000 generic gates and flip-flops (v2: 4,900),
  with a longest path of 30 to 33 gates depending on the run (v2: 28). Ethernet's additions took
  it from 18,824 to 19,075, of which 93 are flip-flops, and the path from 30 to 32. With a made-up
  130 nm library, whose delays let the mapper choose by time, the path was 6.2 ns before and 6.0 ns
  after, and it is the same one: out of program memory, through an engine and back. Before the held program
  writes it was 19,400 and 29. The held write adds one 2-to-1 multiplexer to the fetch path.
  The rest of the difference is how ABC happens to map the same logic: with the held write but
  without that multiplexer, the path came out at 31. This is a rough guide only: it uses no IHP cells and
  does no placement or routing, and only the flow's timing analysis says what the change
  costs.

## Not covered yet

- Ethernet has only met models: no line driver, receiver, transformer or cable, and no real station.
  The jitter is random; real jitter depends on the data.
- The I2C recorder and fault injector have not met a real bus. They have no filter for glitches,
  and the recorder takes SDA moving a clock before SCL falls for a START or STOP.
- No FPGA run. Formal properties cover the FIFOs, the program memory and the SPI interface,
  not the engine or the cluster: those are checked against the chip model in simulation.
- The top level synchronises every input, so a program sees its inputs two clocks late. The
  emulator does not model this. The end-to-end tests run with it at each program's own clock
  divider (a tenth of it for 1-Wire and PS/2); a program running at one or two clocks per tick
  has to allow for it.
- The open-drain lines (I2C, 1-Wire, PS/2) rise with a fixed delay, not an RC curve, and
  have no ringing or noise. USB and CAN have jitter but no rise time.
- The chip does not stop the host from taking a block of program memory from a running
  engine; `host.Layout` is what keeps programs apart. The chip model raises an error if an
  engine runs from a block it does not own, so the tests would notice, but a host that keeps its
  own books could get it wrong.
- The demo board driver (`sw/board/pemu_board.py`) has only run on a PC: against the chip
  model, and its SPI bits against a fake board. Its fast SPI path, which writes the RP2350's
  GPIO registers, has not run at all, and the USB host will likely need a faster, PIO-based SPI.
