# Instruction set notes: from v0 to v4

The instruction set is being designed by writing real protocols against the emulator and fixing
what gets in the way. Each round leaves the instruction set alone while the programs are
written, so the gaps show, and then fixes what was found:

- **v0** was a small PIO-like strawman. A UART transmitter, an SPI controller and an I2C
  controller were written for it.
- **v1** answered what those three found. A UART receiver, an SPI target and an I2C target
  were then written for v1.
- **v2** answers what those found. It was then frozen, and six more protocols were written
  against it unchanged, to show what it can do without new hardware (see "v2, frozen" below).
- **v3** spends the area v2 left unused on what those protocols ran short of: it runs the v2
  instructions on four engines that share 256 instructions of program memory and the pins
  (see "v3: four engines" below). A low-speed USB host was then written for v3 unchanged.
- **v4** (`sw/pemu/isa.py`) answers what USB found: a timed wait for a change, the bit it
  found, and a CRC unit (see "v4: what USB asked for" below). It was then frozen, and CAN was
  written against it unchanged (see "v4, frozen: CAN"). The PS/2 host and the 1-Wire
  controller were then rewritten to use the CRC unit (see "v4 in two older programs"), and
  the USB host and 1-Wire controller made more robust (see "Robustness, after the review of v4").
  A low-speed USB device was then written against v4 frozen too, on two engines, with no change
  (see "v4, frozen: a USB device"), and then DALI, a line code no earlier program used (see
  "v4, frozen: DALI"). 10 Mbit/s Ethernet came last. It needed no instruction either, but it did
  need hardware (see "v4, frozen: Ethernet"). Three programs for debugging a bus followed, with
  nothing changed (see "v4, frozen: debugging a bus").

Every feature is used by at least one program. Ideas that no program needed were left out, and
are listed below with the reason.

## v0 to v1: before and after

The same three protocols, tested against the same bus models (`sw/tests/bus_models.py`).

| | v0 | v1 |
| --- | --- | --- |
| `uart_tx.s` instructions | 8 | 8 |
| `spi_controller.s` instructions | 15 | 13 |
| SPI ticks per bit at 50% duty | 8 | 4 |
| SPI top speed at 50 MHz, 50% duty | 6.25 MHz | 12.5 MHz |
| SPI transaction length | fixed in the program | 1-256 bytes, chosen by the host each time |
| `i2c_controller.s` instructions | 32 (all of them) | 25 |
| I2C instructions per data bit | 10 | 4 |
| I2C pins besides SCL and SDA | 1 (a scratch pin) | none |
| I2C clock stretching honoured | data and ACK bits | everywhere, including START and STOP |
| Host bit-reverses every SPI and I2C byte | yes | no |
| I2C fast mode | claimed, not tested | tested at 385 kHz |

## v0 to v1: what changed, and why

### 1. Shift direction is a program setting

*Problem:* v0 shifted LSB first only. SPI and I2C are MSB first, so the host reversed every byte.

*Change:* `.order lsb|msb` sets the direction of both shift registers. Either way, eight bits
shifted in form a byte in the order they arrived.

### 2. Open-drain pins

*Problem:* `out` always drove push-pull. The v0 I2C program sent every bit through a scratch
pin and read it back to choose between `pin low` and `pin float`: 5 instructions and 5 ticks per
bit, plus a pin that had to stay unconnected.

*Change:* `.opendrain PIN ...` marks `uio` pins as open drain. Writing 1 to one of them, from
`out`, `pin high` or a side-set, releases it instead of driving it high.

### 3. Host data can steer the program

*Problem:* the only data-dependent branch was `jmp pin` on one fixed pin. Transaction lengths
and flags from the host could not reach the control flow.

*Changes:*

- `jmp osr, label` shifts one bit out of the OSR and jumps if it is 1. The I2C program reads its
  START and STOP flags this way.
- `mov dst, src` copies between X, Y, ISR and OSR. The SPI program loads its byte count from the
  host with it; the I2C program parks its flags in Y while the OSR carries the data byte.
- `jmp pin PIN, label` names the pin in the instruction, so a program can test any input. The
  `.jmppin` setting is gone.

### 4. Room for longer programs

*Problem:* 32 instructions. The v0 I2C controller used all of them.

*Change:* jump targets are 8 bits, so a program can be up to 256 instructions. How much memory
the chip really has is a hardware decision (see "Still open").

### 5. Side-set

*Problem:* every pin edge cost an instruction. An SPI bit took 5 instructions.

*Change:* `.side PIN` names one pin that any instruction except `jmp` can also drive, with
`side low` or `side high`. An SPI bit is now `out` (clock low), `in` (clock high), `jmp`. In I2C
the same pin is open drain, so `wait 1, SCL side high` releases the clock and waits out any
stretching in one instruction.

### 6. 8-bit shift registers and FIFO: unchanged

*Problem:* an I2C byte is 9 clocks, so each one costs two FIFO bytes in and two out.

*No change.* Wider registers would also widen both FIFOs, which is the most expensive storage in
the engine. The cost is now a choice of host protocol rather than a limit: with `jmp osr` a
program could take a read/write flag and skip the bytes it does not need. That variant has not
been written, so treat it as untested.

### 7. `set` takes 0-127

*Problem:* `set` was limited to 0-31.

*Change:* 7-bit immediate. Larger counts come from the host through `mov`.

## Left out of v1, and why

- **Call and return.** Proposed for v0 because the I2C clock pulse could not be shared. With
  side-set the pulse is 3 instructions, so sharing it would save nothing.
- **`jmp` on TX FIFO empty.** Proposed for SPI framing. A length byte from the host does the job
  without a race between the host filling the FIFO and the engine draining it. (The SPI target
  later showed a real need for it, and v2 has it.)
- **Automatic pull and push.** Would remove the loop `jmp` and take SPI from 4 ticks per bit to
  2. It needs shift counters and thresholds; worth revisiting if a faster protocol needs it.

## What v1 costs

- **Delays are 0-7, not 0-31.** The side-set field took two of the five bits. No program needed
  more: `clkdiv` sets the scale, and the I2C program moved from 0.5 us ticks to 1 us ticks.
- **`jmp` has no delay and no side-set.** Its five bits hold the condition. A loop still spends
  one tick on its `jmp`.
- **One side pin per program.**

## v1 to v2: the receive side

Every v1 program drove its own clock. The next three sample a line or follow someone else's
clock. They were written for v1 first, then v2 was defined and they were rewritten.

| | v1 | v2 |
| --- | --- | --- |
| `uart_rx.s` instructions | 10 | 11 |
| UART framing error | byte dropped silently | byte dropped, flag raised for the host |
| `spi_target.s` instructions | 19 | 20 |
| SPI target: fastest steady clock, in ticks per SCK phase | 11 | 6 |
| ...at one clock per tick and 50 MHz | 2.3 MHz | 4.2 MHz |
| ...if the controller pauses between bytes | 5 ticks, 5 MHz | 3 ticks, 8.3 MHz |
| SPI target with nothing to send | stops answering | sends zeros, raises a flag |
| `i2c_target.s` instructions | 42, receive only | 53, receive and send |
| I2C address check | 8 instructions, up to 16 us of clock stretching | 1 instruction, at once |
| Program memory on the chip | 32 | 64 |

The UART receiver needed nothing new in v1: it tolerates a sender that is 4% slow to 2% fast
with bytes back to back, rejects glitches and drops bytes with a bad stop bit.

### A. A wait can give up

*Problem:* a program could only wait on one pin. An SPI target waits for a clock edge but must
also notice CS rising; an I2C target waits for SCL to fall but must also notice SDA changing
(a STOP or repeated START). Both polled two pins in `jmp pin` loops, which is slow and long.

*Change:* `.escape PIN, label` names one pin and one address. `wait 0, SCK escape high` waits
as before, but if the escape pin is at the level given it jumps to that address instead. The
pin being waited for wins if both happen on the same tick.

### B. Sending without blocking

*Problem:* `pull` can only block. The SPI target had to fetch the next byte before it knew
whether the controller wanted one, could not see CS while blocked, and lost the byte if the
transaction ended there.

*Changes:*

- `jmp empty, label` jumps if the TX FIFO is empty, so a program can carry on without data.
- `peek` loads the next byte like `pull` but leaves it in the FIFO. The SPI target peeks at
  the byte, sends it, and only then removes it with `pull`. A byte that is cut short stays
  queued and is sent again.

### C. Compare

*Problem:* the I2C target checked its address by counting X and Y down together.

*Change:* `jmp xney, label` jumps if X and Y differ.

### D. More program memory

*Problem:* the I2C target did not fit in 32 instructions.

*Change:* the chip holds 64. The complete target, which also answers reads, is 53.

### E. Flags

*Problem:* a program could not tell the host that something went wrong.

*Change:* `flag N` sets one of four sticky flags. The host sees "a flag is set" in the status
byte of every transaction, reads which in `FLAGS`, and clears them there.

### What v2 costs

- The host interface has three more registers (escape pin, escape address, flags), and the
  settings and program are still loaded in one transaction.
- The rough Yosys estimate for the chip went from about 3,100 cells to about 4,900. Most of
  that is the second 32 instructions of memory.

## v2, frozen: protocols it was not designed for

The competition's main question is whether the chip can run protocols it was not designed for.
So v2 is held fixed and each new protocol is written against it as it is, recording what it
needed.

| Protocol | Program | Instructions | Instruction-set changes |
| --- | --- | --- | --- |
| SPI modes 1-3, controller and target | the mode 0 programs, built differently | 13 and 20, as before | none |
| JTAG controller (probe end) | `jtag.s` | 21 | none |
| WS2812 LED driver | `ws2812.s` | 9 | none |
| 1-Wire controller | `onewire.s` | 29 | none |
| PS/2 host, both ways | `ps2_host.s` | 63 | none |
| SWD controller (probe end) | `swd.s` | 23 | none |

### SPI modes 1 to 3

Only the clock levels differ between modes. In the controller they are the side-set levels:
where SCK rests, and which level it moves to as MOSI changes and as MISO is read. In the target
they are the two wait levels. The instructions, the tick counts and the speeds stay as they
were; the target's fastest clock (6 ticks per SCK phase) measures the same in all four modes.

*What it needed:* the assembler, not the chip. A `.define` can now name a level, and the host
can replace the program's `.define`s when it assembles it (`assemble(source, defines)`, or
`python -m pemu.asm -D NAME=VALUE`). One source builds all four modes, and the table at the top
of each program says which values give which mode.

*What it costs:* the mode is fixed when the program is loaded. The RP2040's PIO gets CPOL from
GPIO output inversion, which this chip does not have, and no register is free to carry a mode
at run time: the bit loops use X, Y, the ISR and the OSR. Changing mode means loading the
program again: 35 bytes over the host interface for the controller, 49 for the target.

*What testing it found:*

- A test that runs each controller build against a device in every other mode found a gap in
  the SPI device model. It read MOSI on the same tick as the sampling edge, so a controller
  that changed MOSI on that edge passed against it. The model now needs MOSI steady for a tick
  first, and all 12 wrong pairings are caught.
- A target that polls always reads MOSI a tick or more after an edge. Because of that, the build
  for CPHA 0 also works with a CPHA 1 controller that has the same CPOL, at every speed the
  target supports: it reads MOSI just after the controller has changed it, and changes MISO
  just after the controller has read it. The per-mode build is still the one to use, since it
  follows the standard rather than relying on how late the target reacts. A CPHA 0 controller
  does need the matching build, because the first bit must be on MISO before the first edge,
  and the tests check that.

### JTAG

A probe drives TCK, TMS and TDI and reads TDO; the TAP samples on the rising edge of TCK and
changes TDO on the falling edge. Almost all the work is long shifts with TMS low, plus a few
cycles with TMS chosen bit by bit to move the TAP between states. The program has two commands
for those (`sw/programs/jtag.s`):

- **bytes:** up to 128 bytes shifted with TMS left low, 4 ticks a bit (12.5 MHz TCK at one
  clock per tick). It is the SPI controller's bit loop with the bit order reversed.
- **cycles:** one byte holds up to three (TMS, TDI) pairs and an end marker; each pair is one
  TCK cycle, 6 ticks long. This covers state changes and the last bit of every scan, which
  needs TMS high.

`sw/pemu/jtag.py` turns IR and DR scans into these commands and the replies back into values,
so a test reads like `j.ir_scan(USER, 4); old = j.dr_scan(value, 40)`.

*What made it fit:*

- JTAG shifts LSB first, which `.order lsb` already gives.
- `jmp osr` reads the command's type bit straight from the host byte, as the I2C controller
  reads its START and STOP flags.
- The end marker is found by comparing the OSR with 1 (`jmp xney`, with Y = 1). That
  comparison was added in v2 for the I2C target's address check.

*What it costs:* a cycles command moves the TAP only three cycles per host byte, and always
sends a reply byte, even when no TDO bit in it is wanted. A long scan goes out as bytes, so
this matters only for state changes. Through 4-byte FIFOs and the host SPI link, the host, not
the engine, sets the pace.

*What testing it found:* a mutant that deleted `pin low, TMS` at the start of a bytes command
survived. The instruction did nothing: entering Shift-DR or Shift-IR takes a cycle with TMS low,
so TMS is already low. It was removed.

*Not done:* the TAP end (a JTAG target), TRST, adaptive clocking (RTCK), and a driver for
OpenOCD.

### WS2812

One data line; each bit is a pulse whose width is the bit. A bit is 10 ticks: high for 3, then
the bit itself for 4, then low for 3. So a 0 is 3 high and 7 low, and a 1 is 7 high and 3 low.
At 120 ns a tick (.clkdiv 6 at 50 MHz) that is 360 and 840 ns high in a 1.2 us bit, inside the
datasheet's 150 ns tolerance. At 60 MHz with .clkdiv 7 it still is.

*What made it fit:* every bit must be exactly 10 ticks, the last bit of a byte included, but
fetching the next byte (`pull`, `set x`) takes two ticks and a jump back takes a third. The
eighth bit is written out after the loop and is the last instruction of the program, so the pc
wraps to `pull`, the first, with no jump. The `pull` and `set` there are the eighth bit's
low time.

*What it costs:* the host must keep the FIFO from running dry within a frame. A byte lasts
9.6 us, so the 4-byte FIFO covers 38 us; a longer gap is a reset and the LEDs show a partial
frame.

### 1-Wire

The bus master: one open-drain line, time slots of about 60 us, a 480 us reset. With 2 us ticks
a slot is a chain of instructions with delays: low for 6 us, the bit until 62 us, read at
14 us, then (since a bus model with a rise time, below) 10 us of recovery. The reset and its
480 us recovery are count-down loops. There is no no-op instruction,
so a pause is `mov y, y` with a delay.

*Host protocol:* a reset command, and a touch command that writes 1 to 8 bits and reads the bus
in each slot (writing a 1 and reading are the same slot). Bit-sized touches let the host run
the ROM search: read a bit and its complement from every device at once, then write the
direction to follow. `sw/pemu/onewire.py` does the search, the byte reads and writes, and the
CRC. The search found five devices whose ROMs differ in the lowest and highest bits.

*What it costs:* a ROM search is two host round trips per ROM bit, 128 per device. The bus is
slow (72 us a bit), so the host link is not what limits it. There is no strong pull-up for
devices powered from the bus, and no overdrive speed.

### PS/2

The host end: it reads a keyboard or mouse and sends it commands. The device drives the clock
both ways, and the host can hold the clock low to inhibit it or to ask to send.

*What made it fit:*

- **Parity without XOR.** Y counts the 1 bits down from 1, and bit 0 of Y is then the odd
  parity bit. Sending, `mov osr, y` and `out` put it on the line. Receiving, the received
  parity bit is counted too, and so is the start bit, which must be 0. The frame is good if
  bit 0 of Y ends up 0, which `jmp osr` tests. The start bit is shifted into the ISR along with
  the data and falls off the end, because the loop runs 9 times.
- **Flow control.** After a frame the program holds the clock low while `push` waits for room
  in the FIFO, which tells the device to keep its next byte. A slow host loses nothing.
- **Both directions in one program.** When idle it checks for a byte to send (`jmp empty`),
  then for a start bit.

*What testing it found:* giving the device model's lines a rise time (a pull-up charging the
cable; 5 us by default) found a bug in the program. Sending, it wrote each bit with `out` and
read the line back to count the 1s, but a line it has just released still reads low until it
rises, so the parity was wrong. It now branches on the bit in the OSR and sets the line from
that. For the same reason the program waits for the clock to read high after releasing it.
None of the other bus models has a rise time yet.

*What it costs:* 63 of the 64 instructions. The receive and send loops are nearly the same,
but there is no call and return to share them.

### SWD

The probe end of ARM's Serial Wire Debug: SWCLK, and SWDIO in both directions. The program has
two commands, drive n bits and read n bits, each with a 7-bit count, so that requests (8 bits),
turnarounds (1), acknowledges (3) and data with parity (33) are all made of them.
`sw/pemu/swd.py` builds transfers from them: the request and acknowledge first, and the data
phase only once the target has answered OK, retrying on WAIT. It also does the JTAG-to-SWD
switch, the line reset, and reads and writes through a MEM-AP. The tests read DPIDR, power up
the debug domain, write and read memory, follow posted AP reads and address auto-increment,
retry on WAIT, and report FAULT and a parity error.

*What it costs:* two host round trips per transfer, and parity is worked out by the host, not
the chip.

### What this says about v2

Eight protocols, or protocol variants, ran with no change to the chip. The features doing the
work are the general ones: side-set for clocks, open-drain pins, `jmp osr` for control bits
from the host and for testing a computed bit, waits that give up, and `jmp xney`.

The pressure points, in the order they bit:

1. **Program memory.** The PS/2 host takes 63 of 64 instructions. With a call and return, or
   more memory, it would not be close.
2. **Registers.** Every bit loop uses all four, so a run-time SPI mode or a second count has
   nowhere to live. Long waits are chains of delays rather than loops for the same reason.
3. **Small things that cost instructions:** no no-op (`mov y, y` stands in), no XOR (parity by
   counting), delays of at most 7 ticks, and side-set levels fixed in the instruction (so SPI
   CPOL is a build option).

None stopped a protocol. All of them point at where the spare area should go.

## v3: four engines

v2 used about 12% of the chip's area, and the protocols written against it ran out of program
memory first (the PS/2 host takes 63 of 64 instructions). v3 spends the area on memory and on
more engines, and leaves the instructions alone: a v2 program runs on any v3 engine unchanged.

| | v2 | v3 |
| --- | --- | --- |
| Engines | 1 | 4, each with its own registers, FIFOs, flags and settings |
| Program memory | 64 instructions | 256, in eight blocks of 32 that the host gives to engines |
| Where a program sits | from address 0 | anywhere; the pc starts at `START` and wraps back to it |
| Pins | one engine's | shared by all four |
| Host registers | 13 | 11 per engine, 6 for the chip; the command byte names the engine |
| Instructions | | unchanged |
| Size (Yosys, generic gates) | 4,900 cells | 19,400 cells |

### Why blocks, and not one shared memory

Program memory is flip-flops, and a read port on flip-flop memory is a multiplexer over every
word. Four engines that can each read any of 256 instructions need four such ports. Yosys
estimates, in generic gates:

| Instructions | 1 read port | 2 read ports | 4 read ports |
| --- | --- | --- | --- |
| 64 | 2,700 | 4,300 | 7,600 |
| 128 | 6,200 | 9,800 | 17,800 |
| 256 | 12,500 | 20,700 | 36,500 |

Four ports on 256 instructions would cost more than the whole 8x4 budget of about 32,000 cells.
Eight blocks of 32, each with one read port used by the engine that owns it, cost about the same
as a single port on 256 instructions. Any engine can still have any number of whole blocks: four
engines of up to 64 instructions, one of 256, or anything between.

The price is that two engines cannot run the same copy of a program, and that a program takes
whole blocks. Neither has mattered: the largest program is the USB host at 145 instructions
(five blocks), all twelve programs together are 420, and running one program twice only needs a
second copy (one test runs the UART transmitter on two engines at two speeds).

Time-sharing one read port between the engines would have been cheaper again, but then each
engine could run at most every fourth clock, and the SPI target runs at one clock per tick.

### Placing a program

Jump targets stay absolute. The host moves a program when it places it (`isa.relocate`), adding
the program's address to every jump target and to the escape address. Jumps relative to the
start would have needed an adder between the pc and the next fetch, the chip's longest path.

`host.Layout` gives each engine's program a run of free blocks. The chip does not check that a
block is free: the host keeps that bookkeeping. What the chip does check is that an instruction
only goes into a block whose engine is halted, and that an engine's settings only change while
it is halted. That is what lets the host load one engine while the others keep running, without
being able to corrupt them.

### Shared pins

No register says which engine owns which pin. Outputs are combined: an output is high if any
engine drives it high, a `uio` pin is driven if any engine drives it, and an open-drain pin is
low if any engine pulls it low. So programs keep to their own pins (a define moves them), and
two engines on one open-drain line behave like two devices on one bus.

Every engine reads the pins as the chip drives them, not through the input synchroniser, so one
engine sees another's output on the next clock. That turned out to be the most useful part of
v3 for testing: the I2C controller and target firmware run on two engines and talk over the
chip's own SCL and SDA, with nothing outside but pull-ups, and so do the SPI controller and
target in all four modes. The firmware checks itself on real silicon with no other hardware.

### What four engines needed from the instruction set: nothing yet

| Test (`sw/tests/test_multi.py`) | Engines | What it shows |
| --- | --- | --- |
| Four protocols side by side | UART TX, UART RX, SPI controller, WS2812 | four clock dividers, four FIFOs and shared pins at once; UART TX is looped back to UART RX |
| One program on two engines | UART TX twice | the same source on two pins at two speeds |
| I2C controller and target on one chip | 2 | engines sharing open-drain lines |
| SPI controller and target on one chip, all modes | 2 | one engine's clock is another engine's input |

None of them needed an instruction-set change. What v3 does not have, because no program has
needed it yet: a way for one engine to hand bytes to another without the host (FIFO chaining,
for a bridge such as UART to SPI), and a way to wait for another engine other than through a
pin. Low-speed USB was to be the test of that, with a receiver and a transmitter sharing two
lines; it turned out not to need either (below).

### What v3 costs

About 19,400 generic cells against v2's 4,900, most of it the program memory. v2 came out at
11.1% of the 8x4 area in the Tiny Tapeout flow; at the same ratio v3 would be about 44%. It came
out at 60.6% (46,061 cells, 5,239 of them flip-flops), because the flow added far more buffers,
mostly to carry the program memory's write data to all 256 words. The longest path grew from
28 to 29 gates: the block an engine fetches from is chosen by a two-bit owner, and the
instruction it gets is chosen by the block of its pc. It passed the precheck, met timing at
50 MHz with 2.1 ns to spare at the slow corner, and passed all 28 end-to-end tests on the
gate-level netlist. The write path's fanout left a few slew, capacitance and antenna warnings
(`docs/verification.md`). Since then each block holds its own copy of a write for a clock, so
a write bit drives 32 words instead of 256 (below, under the RTL). In the flow that cleared
the antenna violation and most of the slew warnings, and brought v3 to 59.4% (41,973 cells),
with 5.1 ns of setup slack at the slow corner.

## v3: low-speed USB

`usb_host.s` is a low-speed USB host (1.5 Mbit/s). With the host side in `sw/pemu/usb.py` it
resets a device, enumerates it (descriptors, SET_ADDRESS, SET_CONFIGURATION) and reads
reports from an interrupt endpoint, against a device model that checks the bus timing
(`docs/verification.md`). It needed no instruction-set change. It runs at 48 MHz, 16 ticks a
bit, and takes 145 instructions: five of the eight blocks.

*How the work is split.* A device that sends a data packet waits at most 7.5 bit times (5 us)
for the handshake, less than one round trip over SPI. So the chip does the bit level and the
handshake: the SYNC, NRZI, bit stuffing and the EOP both ways, clock recovery, the timeout,
and the ACK. The host builds the packets, works out and checks the CRCs, and runs the
transfers. The firmware answers with the handshake the host queued only if the reply was a data
packet, which it tells from the length: a handshake is two bytes with the SYNC. A byte in the
OSR marks that, and needs no register of its own.

*One engine.* USB never sends and receives at once, so one engine does both, and the engine to
engine features v3 left out were not needed after all.

*Clock recovery in software.* Receiving, the program is in one of two copies of its loop,
for the line at J and at K. Each watches the other line for a change in a window of nine
ticks around each expected bit boundary, a `jmp pin` a tick. A change is a 0 and restarts the
bit timing from the tick that saw it; no change is a 1. Every path between windows is padded
to the tick. In the tests it copes with a device clock 1.5% off either way and each transition
moved by up to 80 ns, so up to 160 ns from one to the next: more than the 95 ns a low-speed
device may be off by, and more than the 152 ns a host must accept from a device behind a hub.
The device model's jitter sweep found a real bug on the way: after a decoding error the program
went back to its command loop while the device was still sending, and the host's next packet
collided with it. It now waits for the EOP.

*What it cost.* 145 instructions, about half of them the receiver: 18 polls, the loop twice
(once for J, once for K), and padding. This is the first program whose size, not its speed or
its registers, is what the instruction set makes it pay. Two things would cut it a lot, for USB
and for any other protocol that carries its own clock (Manchester, DALI, CAN): a wait that gives
up after a number of ticks, and a jump on a change of a pin since the last tick, which would
make one copy of the loop serve both line states.

*What it could not do.* The chip acknowledges a data packet without checking its CRC, because
it cannot work one out: there is no XOR. The host checks the CRC afterwards, but by then the
device has its ACK, so a packet damaged on the wire is lost rather than sent again. A test
shows that. A CRC step (a bit into a CRC register, with the polynomial as a setting) would fix
it, and would also give 1-Wire its CRC8.

## v4: what USB asked for

The USB host on v3 left two findings: most of its 145 instructions were clock recovery, and it
could not check a CRC before acknowledging a packet. v4 adds three things for them, and nothing
else; every v3 program runs on v4 unchanged.

| | USB host on v3 | USB host on v4 |
| --- | --- | --- |
| Instructions | 145 (five blocks) | 125 (four blocks; 127 with the EOP wait bounded, below) |
| ...of which the receiver | 86 | 55 |
| Receive loop | two copies (line at J, line at K), 9 polls each | one loop for both |
| Ticks a bit | 16 | 32 (at no cost in instructions) |
| Jitter on each transition it decodes through (device clock 1.5% slow / exact / 1.5% fast) | 80 / 80 / 90 ns | 100 / 100 / 80 ns |
| A data packet with a bad CRC | acknowledged, so lost | not acknowledged, so the device sends it again |

### A. `watch PIN`: a timed wait for a change

*Problem:* the v3 receiver watched for an edge with a `jmp pin` on every tick of a nine-tick
window, unrolled, and needed a copy of the loop for each line state, because a poll tests for
a level.

*Change:* `watch PIN` (the free opcode 7) waits for the pin to differ from the level it had on
the watch's first tick, and gives up on its `TIMEOUT`-th tick (a program setting, 1-256).
`jmp timeout` says which happened. It waits for a change, not a level, so the same
instruction serves J and K. A WAIT with a timeout was the first idea; it would still have
needed a copy of the loop per level, and its own timer per WAIT, so a separate instruction
with one per-engine count won.

*How the timeout is spent:* the watch starts 10 ticks before the next expected bit boundary
and gives up 10 ticks after it, so the window is 21 ticks. What a watch cannot see is a change
that came before it started, so the work between watches has to fit before the window opens;
at 32 ticks a bit it does with room to spare, and since a watch costs one instruction however
long it waits, finer ticks cost nothing.

### B. `in timeout`: the bit the watch found

*Problem:* with one loop for both line states the program no longer knows which line is low,
so it cannot `in` a pin to shift a 0 or a 1 (v3 shifted D- or D+, whichever it knew to be at
the right level).

*Change:* `in timeout` shifts in the timed-out bit: 1 if the last watch gave up (no change: a
1 in NRZI), 0 if it saw a change (a 0). NRZI decoding is then `watch` and `in timeout`.

### C. A CRC unit

*Problem:* there is no XOR, so no CRC on the chip; the host could check one only after the
handshake was due.

*Change:* every bit `in` shifts also goes into a 16-bit CRC register: `crc = (crc >> 1) ^ (poly
if the bit differs from crc bit 0)`. That is the LSB-first form, with the polynomial a setting
(reflected and right-aligned), so it does any CRC up to 16 bits: USB's CRC16 (`0xA001`) and
CRC5 (`0x14`), 1-Wire's CRC8 (`0x8C`), and CAN's MSB-first CRC15 with its polynomial
bit-reversed (`0x4CD1`). `crc zero` and `crc ones` clear it (`ones` only as wide as the
polynomial), and `jmp crcok` compares it with a check value, the second setting: after a USB
packet and its CRC have gone in from all ones, a good packet leaves `0xB001`.

The USB host clears the CRC to all ones once the PID is in, found with a marker bit in the
OSR as before, and at the EOP `jmp crcok` decides whether to answer. A handshake from the
device leaves the CRC untouched, so it fails the check too, and the old byte-count test for
"was it data" is gone.

### What v4 costs

- Five more settings per engine (polynomial, check value, timeout), which fill registers 11 to
  15, so loading a program writes 13 setting bytes instead of 8.
- Per engine: the CRC register, the timed-out bit and the watch's level and tick count, about
  65 flip-flops with the settings. Yosys puts the chip at 18,824 generic cells, against 17,378
  for v3 (8% more).
- Through the Tiny Tapeout flow (`4cf8933`): 48,531 cells and 63.8% utilisation, against
  41,982 and 59.4% for v3 with the USB host, and 3.5 ns of setup slack at the slow corner
  instead of 4.7 ns, because the decision whether an instruction completes now includes the
  `watch` and CRC comparisons. Precheck and all 29 gate-level end-to-end tests passed.
  The run on `b4a6d31`, with the same RTL, gave an identical layout and passed all 30, CAN
  among them, and the run on `c31328b` passed all 31, the USB device among them. The run on
  `881536c`, with DALI, passed all 33 on a layout from newer tools (`verification.md` compares
  the two).

## v4, frozen: CAN

v4 came from what one protocol, USB, asked for, so the question is whether it is any good for
the next one. v4 was held fixed and CAN (classical CAN, ISO 11898-1) written against it: the
one protocol the competition suggests that had not been attempted. It needed no change.

| Program | Instructions | Does |
| --- | --- | --- |
| `can_tx.s` | 64 (two blocks) | sends any frame, standard or extended, data or remote: bit stuffing, arbitration, the ACK check |
| `can_rx.s` | 126 (four blocks) | receives standard data frames: clock recovery, destuffing, the CRC check, the acknowledgement, error flags; skips extended and remote frames |

A node is both, on two engines sharing the bus pin, at 25 ticks a bit (1 Mbit/s at 50 MHz).
The host builds a frame and its CRC for the transmitter, and puts the receiver's pieces back
together (`sw/pemu/can.py`). The tests run them against a CAN node modelled from the standard,
with its own encoder and CRC, which resynchronises only on recessive-to-dominant edges, as the
standard says.

### What the v4 features did

- **`watch`, three ways.** The receiver follows the other node's clock with it, as the USB
  host does: a window of 4 ticks either side of each expected edge. The transmitter uses it
  to wait for half a bit for another node's SOF before starting its own, and joins one if it
  comes; the standard needs this, because a node with a fast clock finishes the intermission
  first. And `watch` on a pin that does not change, TXING, is a 13-tick delay in one
  instruction.
- **The CRC unit, with another polynomial.** CAN's CRC15 is sent MSB first; with the
  polynomial bit-reversed (`.crc 0x4CD1, 0`) the unit takes it as it comes, and a good frame
  leaves 0. The receiver decides the acknowledgement with `jmp crcok`, in the bit after the
  CRC delimiter, which is what CAN requires. The tests check the unit against CRC15's
  catalogue check value.

### What got in the way

1. **Registers, again.** One engine doing both directions would need the bit count, the stuff
   count, the byte count, the bits coming in and the bits going out at once. So a node takes
   two engines. On the receive side all four registers are busy in the data, so the program
   counts the bits of a chunk with a 1 in the OSR that comes out with the chunk's last bit,
   chooses what to do at the end of a header chunk down a chain of `jmp xdec` on X, and gets a
   constant (0x01, the marker for an 8-bit chunk) by `peek`-ing a byte the host leaves in its
   FIFO. A host-supplied constant through PEEK is a trick worth keeping.
2. **A watch sees any edge.** CAN resynchronises only on recessive-to-dominant edges, because
   the bus goes recessive only when the last transmitter lets go: during arbitration that edge
   comes late, from whichever node is late. The receiver resynchronises on both, and the tests
   showed it: two transmitters a few ticks apart moved it late, and the next dominant edge fell
   outside a 3-tick window. It has 4 now. A watch for one kind of edge (a change to a given
   level) would do it properly; it is the first thing a v5 would add for CAN.
3. **One timeout per program.** The receiver's is its window (9 ticks); the transmitter's is
   its delay and its join window (13). Neither needed a second, but a program that wanted
   both a short window and a long wait could not have them.
4. **Program memory.** 190 instructions for a node, three quarters of the chip. Receiving
   extended and remote frames, rather than skipping them, would need about 30 more and does
   not fit beside the transmitter; the transmitter already sends them.

Left to the host, or out: error counting, error-passive and bus-off (the flags tell the host
of each error, so it can count); the transmitter's own error flags after a bit error or a
missing acknowledgement; and it reports a frame sent at its ACK slot, before the EOF.

### What the tests found in the programs

The bus model found three timing mistakes, each of which would have stopped a real network:

- The receiver waited 11 bit times of recessive bus before taking a SOF, as the standard
  says, but measured from its polls that is longer than the gap between two frames, so on a
  busy bus it could miss every one. It waits 9.6 bit times: no frame is recessive that long
  inside.
- The resynchronisation on late recessive edges, above.
- The transmitter started its SOF up to 4 ticks after another node's when that came between
  two of its polls, so the arbitration ran out of step. Its last look at the bus is now the
  tick before it starts, and it joins a SOF it sees with the watch.

Mutation found three gaps in the tests, all closed: no frame whose CRC ends in five equal bits
(so a stuff bit follows it), no extended frame with a dominant SRR bit (which receivers must
take), and nothing that started a SOF while the transmitter was waiting to.

## v4 in two older programs: PS/2 parity and the 1-Wire CRC8

The CRC unit came in for USB, with its polynomial a setting. Two v2 programs had worked
around the lack of it, and were rewritten to use it, with no change to v4.

| | on v2 | on v4 |
| --- | --- | --- |
| `ps2_host.s` | 63 instructions; parity by counting 1s down in Y | 57; parity from the CRC unit, both ways |
| `onewire.s` | 29; the host checks every CRC8 | 32 (one block); the chip checks it, and answers good or bad |

**PS/2.** Parity is a CRC of one bit, with the polynomial x + 1 (`.crc 1, 0`). Started from
1 (`crc ones`), the register holds the odd-parity bit of the bits so far. Receiving, the
parity bit goes in after the data and a right frame leaves 0, which `jmp crcok` tests at the
stop bit. The ISR holds only 8 bits, and the parity bit has to go in through it, so X keeps
the byte meanwhile (`mov x, isr`, `in`, `mov isr, x`). Sending, each bit is read back into the
CRC once the device's clock has risen, by when the line has too (the rise-time bug under
PS/2 above came from reading it at once), and `jmp crcok` picks the parity bit to send.

**1-Wire.** `.crc 0x8C, 0` is the 1-Wire CRC8, and every bit read goes into it. A new command,
`crc`, answers 0 if the bits read since the last `crc` end in their CRC (a ROM code, or a
scratchpad and its CRC byte), 0x80 if not, and starts the CRC again; the host sends one
before and one after the bytes (`OneWire.read(n, crc=True)`). The answer is built from what
is at hand: Y, which the program never sets, gives the 0, and `in` from the idle bus the 1.
To fit the command in one block, two things changed:

- The reset pulse is a `watch` on the pin the program is holding low, which cannot change, so
  it always runs its full timeout of 256 ticks (514 us). That replaces a counted loop.
- The reset is now the last thing in the program, so its recovery loop wraps round to the
  start with no jump, and the opening `pin high`, which did nothing (a program starts with
  its open-drain pins released), is gone.

The touch command's bit count moved up a bit, to make room for the new command
(`(n - 1) << 2`). The ROM search still checks its CRC on the host: the bits it writes go
into the CRC as well as the ones it reads.

## Robustness, after the review of v4

Three fixes from reading the programs again and from giving the bus models more physics. None
touches the instruction set.

*USB: a device unplugged.* At the end of a packet `usb_host.s` waited for the J after the EOP
with `wait 1, DM`, which has no limit. Unplugging a device leaves both lines to the host's
pull-downs, an SE0 that never ends, so the program would hang there. It now counts: 128 tries of
two ticks, 8 bit times, and then flag 3, no handshake, and back to waiting for commands. The
host driver raises an error on flag 3. The device model can be unplugged during the EOP of its
next packet; with the old program the test never finishes. A `watch` was the first idea, but
it takes its pin's level on its first tick, so a J that came in the two ticks between two
watches would be missed; a counted `jmp pin` loop has no gap. The bit-stuffing error path now
waits for the SE0 and then falls into the same bounded wait. It used to go straight back to
idle with no handshake; now it passes `jmp crcok` on the way, so it clears the CRC first
(`crc zero`), or a damaged packet whose CRC happened to look good up to the error would be
acknowledged. To give a mutant without the `crc zero` something to fail on, a search over
random payloads sent without stuffing found such a packet (6 bytes; about one payload in 65,000
qualifies), and a test sends it. 125 instructions to 127, still four blocks.

One wait is still unbounded: after a stuffing error the program waits for an SE0, so a bus
that stopped in J or K mid-packet would hold it. That needs a device that stops sending without
an EOP.

*1-Wire: a bus slow to rise.* The bus model's line rose at once. With a rise time, the
controller's recovery of 6 us after a slot fails once the bus takes more than 5 us to reach
high (4.7k and about 1 nF of cable and devices): the next slot starts before the bus has been
high for the 1 us the standard asks. One delay field more gives 10 us, Maxim's recommended
recovery, and a slot of 72 us. It now works up to 8 us of rise, where the read at 14 us of a 1
released at 6 us becomes the limit. A test runs a ROM search and a read on such a bus. The rise
time also lengthens a presence pulse as the master sees it, which let a mutant that looked for
presence 10 us late get past the tests; the presence tests now run on a bus that rises at once
too, where the shortest pulse ends soonest.

*I2C: the same rise time, nothing found.* Both I2C programs, given lines as slow as the
specification allows and slower (up to 8 us in standard mode), pass with the bus timing checked
at the level that reads high. Each high phase starts with `wait 1, SCL`, the wait that also
handles clock stretching, so a slow rise stretches the clock instead of shortening it.

## v4, frozen: a USB device

The other end of low-speed USB, written against v4 unchanged: a keyboard that a USB host
enumerates and polls. The host side is `sw/pemu/usb_dev.py`; the test is a USB host modelled
from the standard (`LowSpeedHost` in `sw/tests/bus_models.py`).

What makes it hard is the turnaround. A device answers within 6.5 bit times of the host's EOP
(7.5 with a captive cable), and it has to decide what to answer first: an ACK for a SETUP's or
an OUT's data if the CRC16 is good, and for an IN to its address either the packet ready for
that endpoint or a NAK. Anything for another address, or with a bad CRC5, gets nothing; behind a
hub, other low-speed devices' packets reach it too. 4 us is less than an SPI round trip, so all
of that is on the chip, and the chip's host only arms packets ahead of time.

| Program | Instructions | Does |
| --- | --- | --- |
| `usb_dev_rx.s` | 64 (two blocks) | decodes every packet (the `usb_host.s` receiver, with a window of 8 ticks either side), checks its CRC16, gives the chip's host its bytes, and passes each bit to `usb_dev.s` |
| `usb_dev.s` | 185 (six blocks) | follows the bits: sorts the PID, checks the address and the CRC5, picks endpoint 0 or 1, and answers with an ACK, a NAK or the armed packet; one byte per packet to the chip's host |

Together they fill program memory, all eight blocks.

*Why two engines.* One engine cannot hold it. Receiving takes the bit count (X), the 1s count
for stuffing (Y), the ISR and the OSR's marker, as in `usb_host.s`. Checking a token's address
needs the address to compare with as well, in X or Y, since `jmp xney` is the only compare. So
the receiver decodes, and the other engine follows its bits on two internal pins: DBIT, the bit,
and STB, which changes once it is there. It needs no NRZI or stuffing state of its own, and has
X for its bit count, Y for the address, the ISR for the bits and the OSR for sorting the PID.
A third pin, PKT, is high from the end of the SYNC to the end of the EOP, and as it falls DBIT
says whether the CRC16 was good. These are uio pins, because an engine can read uio pins but
not uo pins; three of them are outputs of the receiver, and one, EXPECT, is the other engine's
side pin, a bit of state it keeps from a SETUP or OUT to the data after it. This is the
"engine to engine" item from the open list below, done with pins and no new hardware: OR-ed
outputs let the second engine raise PKT while it sends, which tells the receiver to leave the
bus alone.

*What the registers decided.*

- The address stays in Y, so the transmitter cannot count 1s for stuffing. The chip's host
  stuffs the packets it arms and gives them as bits, seven to a byte with a 1 above the last
  (the `jmp osr` loop stops when only that 1 is left), and a 0 byte to end. The engine only
  times them: 32 ticks a bit, a 0 toggling both lines.
- Handshakes are made on the chip, and have no stuffing. Every handshake PID starts with a 0
  bit, so the engine sends a 0 and then seven bits from a constant small enough for `set`
  (0x69 for an ACK, 0x2D for a NAK). That keeps the ISR free.
- The ISR holds the byte the engine reports for each packet, while it answers. It reports after
  answering: when the report came first, the chip's host could restart the engines on reading
  it (to take back a packet armed for a control transfer the USB host had given up on) while the
  ACK was still going out.
- The receiver gives every packet's bytes but cannot mark where one ends. The other engine's
  report says how: 0 to 3 for a token (what it did with it), and for anything else 127 less the
  number of bits after the PID, which it counts with `jmp xdec`.
- The CRC5 needs no work of its own: the second engine's CRC unit is free, set to CRC5, and a
  good token's 16 bits leave 0x06 in it.
- The address is the 7 bits shifted into an emptied ISR, so the host gives it shifted left once.

*What the tests found.* The USB host model found two mistakes. The receiver checked D+ and then
D- while idle, so a K arriving between the two checks looked like an SE0, and it started two
bits late; it now checks D+ again in the SE0 loop. And the report-before-answer one above. The
mutation check then found that the receiver took an EOP straight after six 1s, from K, for the
stuffed 0 that should come first (D+ falls either way), so it acknowledged a packet with a
stuffing error; it now checks for SE0 on that path. Making room for that check in a full
two-block receiver took four instructions from elsewhere: delays moved onto instructions it
already had, and a bus reset during an EOP left to the idle loop, which finds resets anyway.

*Limits.* One packet is armed at a time, so a report waiting for the next poll of endpoint 1
holds up endpoint 0 (it gets NAKs) until then. Only bit 0 of the endpoint number is looked at,
and the PID's check bits only for data and handshakes, by the chip's host. A packet armed for a
control transfer the USB host gives up on can only be taken back by restarting both engines,
and the chip's host must keep up with the FIFOs, as for the USB host. Receiving copes with a
host clock 0.5% off and each transition up to about 70 ns out (the standard allows 25 ns).

## v4, frozen: DALI

DALI (IEC 62386, the lighting bus) was chosen as a test of a kind the other protocols had not
been: Manchester coding, where every bit has an edge in its middle and the receiver must tell
those edges from the ones between bits. Written against v4 unchanged, as a controller
(`dali.s`) and as control gear (`dali_gear.s`); the host sides are `pemu.dali.Controller`
(commands, and giving gear short addresses by the random address search) and `pemu.dali.Gear`.

| Program | Instructions | Does |
| --- | --- | --- |
| `dali.s` | 80 (three blocks) | sends 16- and 24-bit forward frames; listens 12.4 ms for a backward frame and reports none, a byte, or a garbled one; keeps forward frames 13.5 ms apart |
| `dali_gear.s` | 77 (three blocks) | receives 16-bit forward frames for its host, drops anything else, and sends the answer its host gives 5.5 to 9.5 ms after the frame |

*The numbers, and where they come from.* IEC 62386-101 itself is not free. The bit timing is
from its edition 2 tables 16, 18 and 19 as Renesas's application note R01AN4653 quotes them: a
transmitter's half bit is 366.7 to 466.7 us and its double half bit 733.3 to 933.3 us; a
receiver must take 333.3 to 500 us and 666.7 to 1000 us, and 2.4 ms of idle bus as the end of a
frame. The encoding (a 1 is low then high, MSB first, a start bit of 1) and the 5.5 to 10.5 ms
reply window are from Microchip's TB3200 and Beckhoff's EL6821 pages; 22 Te between forward
frames and 2.4 ms after a backward frame from Microchip's AN1465 and TB3200; the command codes
from Microchip, Beckhoff and a CTU thesis, which agree. Two things none of the readable sources
say: how long a controller waits before deciding nothing answered, and what to do with a garbled
backward frame. So the chip waits 12.4 ms (the latest an answer may start, 10.5 ms, and some
margin), reports a garbled frame apart from a good one and from none, and leaves the meaning to
the host: the address search counts a garbled answer to COMPARE as a yes, since several gear
answer at once.

*Fitting it to an engine.* At 50 MHz, `.clkdiv 1302` makes a tick 26.04 us and a half bit 16
ticks. Sending is a `jmp osr` per bit and two levels of 16 ticks. Receiving anchors on the
middle edges: after one seen at tick d, the next comes 25.6 to 38.4 ticks later by the receiver
table, and any edge between bits 12.8 to 19.2 ticks later, so one `watch` from d+21 to d+39
sees the next middle edge and nothing else, and the level after it is the bit. The same 19-tick
timeout serves the gear's wait for the bus to settle, three watches long; there is one timeout
per program.

*What got in the way, and what the tests found.* Each of these was a real mistake, found by a
test:

- The controller first looked for the start of a backward frame with a chain of watches. A
  watch takes the pin's level on its first tick, so a start bit that fell on that tick was
  missed, and at the slowest speed a receiver must take (half bits of 500 us) its middle edge
  came after the watch gave up too. The gear model, answering at the slowest speed, found it;
  the controller now looks every 4 ticks instead, which has no blind spot. An earlier version of
  the same loop had a two-tick gap between its watches, which the gear model's random reply
  times found.
- The gear, after a frame it could not use (another gear's answer colliding with its own),
  waited for 3 ms of quiet before listening again. A controller may send its next frame 2.4 ms
  after a backward frame, so the gear missed it: found when the chip's controller commissioned
  the chip's own gear and two model gear, and then pinned down by a test that sends at exactly
  2.4 ms. It now waits two watches, 1 to 1.5 ms, which is still as long as the longest gap
  inside a frame.
- The mutation check found two gaps in the tests: no backward frame with an edge missing (the
  gear model can now leave one out), and no 24-bit frame whose third byte starts with a 1, the
  case where the gear could take the first 16 bits as a frame of its own.

*Limits.* The controller does not watch for a collision while it sends, so it is for a bus with
one controller; DALI-2's priorities for several controllers are not done. The gear's host must
answer within about 9 ms of each frame. Both take three blocks; together with anything else they
fit in the eight, but not beside the USB device.

## v4, frozen: Ethernet

10BASE-T was first judged not to fit, for four reasons: a frame of 1,518 bytes would have to be
stored on the chip, the host link is slower than the line, a program cannot follow another
station's clock at two and a half clocks a half bit, and the CRC has 32 bits. The first is not a
reason: if the link is fast enough, the host can stream the frame, and the chip stores four bytes
of it. The other three each became an addition to the hardware, two around the engines and one in
their CRC unit, and v4's instructions stayed as they were.

| Program | Instructions | Does |
| --- | --- | --- |
| `eth_tx.s` | 56 (two blocks) | link pulses; waits for 9.7 us of quiet; sends the frame and the end mark; on a collision jams for 32 bits, tells the host and drops the rest |
| `eth_rx.s` | 34 (two blocks) | finds the two 1s that end the preamble, passes on each byte, and flags the frame good or bad by its FCS |

*The clock.* At 40 MHz a bit is exactly four clocks. A byte is 32, and the transmitter's loop fits
in them with the collision check, the check for the last byte and the `pull`. A byte is unrolled,
two instructions a bit: `out` the inverted bit, then `pin toggle`.

*The wide link* (`LINK`, register 22). SPI at clk/8 needs 64 clocks a byte, twice what there is.
Four data bits per SCK take 16. A `STATUS` read before each byte would cost more than the byte, so
`uo[3]` says whether the byte about to be read is real, or whether there is room for the next one.
In a trial on the emulator the old link ran dry after 7 bytes, and would have needed a FIFO of 37.

*The decoder* (`DECODE`, register 23; `src/pemu_manchester.v`). An edge in the middle of each bit
carries the bit; between two equal bits there is another that must be ignored, half a bit earlier.
So everything rests on knowing when the last middle was. Sampling on both clock edges gives eight
samples a bit. How the clock is corrected at each middle edge decides how much jitter it takes.
These are frames of 200 bytes received, of 48, in a model of the decoder alone, with each edge
moved at random by up to the figure given and a clock 200 ppm off either way:

| Correction | 6 ns | 8 ns | 10 ns | 12 ns | 13.5 ns |
| --- | --- | --- | --- | --- | --- |
| start afresh at each edge | 48 | 12 | 0 | 0 | 0 |
| half of the error | 48 | 46 | 24 | 3 | 0 |
| a quarter | 48 | 48 | 48 | 48 | 46 |
| an eighth, and the threshold half a sample later | 48 | 48 | 48 | 48 | 48 |

The first was how the decoder began, and the station model's jitter showed that it was not enough.
The last is what it does now, keeping time in eighths of a sample. The same model showed that two
bits can be found two clocks apart, whose strobes ran together into one; a strobe that comes too
soon now waits a clock.

Programs see the decoder as three pins in place of `ui[0..2]`: the bit, a strobe and the carrier.
So `wait high, STROBE escape low` with the carrier as the escape pin is the whole of the receive
loop, and v2's escape, made for an SPI target's CS, ends the frame.

*CRC-32* (`PINCFG` bit 5). The CRC register is 32 bits wide now, but its polynomial and check value
are not settings, which would have been 32 more flip-flops an engine. The comparison with the check
value is made when the CRC changes and kept in a flip-flop, so its 32 bits stay off the fetch path.

*What it costs.* Three points of the area (67.9% to 70.9%), and 93 flip-flops: 72 in the four CRC units, 15 in the decoder, 3 to sample its line and
3 in the link and its settings. Seven pins while the link is wide, and a clock that rules out USB.

*Limits.* Half duplex. The decoder is for four clocks a bit and nothing else: a setting for the
length of a bit was tried and taken out, since nothing used it. With every edge off by
the full 13.5 ns the receiver loses frames; it holds to 12 ns. The end of a carrier is seen 1.5
bits after its last middle edge, and the transmitter's wait counts from there.

## v4, frozen: debugging a bus

Every program so far takes part in a protocol. These three watch or disturb one, which asks for
something else: to follow a bus that will not wait, and to act on one exact clock of it.

| Program | Instructions | Does |
| --- | --- | --- |
| `i2c_spy.s` | 43 (two blocks) | writes down START, STOP, every byte with its ACK, and where a byte was cut short |
| `i2c_fault.s` | 42 (two blocks) | waits for an address, lets a number of clocks pass, and holds SDA or SCL low for one |
| `edges.s` | 23 (one block) | times each level of an unknown line |

*The recorder* must tell a STOP or START from data at any clock, so each wait for SCL to fall has
SDA as its escape: `wait 0, SCL escape low` while SDA is high, `escape high` while it is low. That
is v2's escape again, with one level for each wait. The log puts what an event is before its
data, so the host never has to guess, and the most that can come at once, an ACK, a byte, a STOP and
a START, is four bytes, which the FIFO holds. It cannot stretch the clock to wait for its host, so a
full FIFO is the sign that something may have been lost.

*The injector* keeps the address it waits for in the TX FIFO, not in a register: `peek` reads it
again after each transfer that is not the one, and `pull` drops it when it is. The clocks are counted
in X. A stretch is `watch` on the line the program itself holds, as in the 1-Wire reset pulse.

*The timer* counts X down from 127 in a loop of two instructions, and pushes it when the level
changes or when X has gone round. A byte per level is enough for the host to work out the speed.
The first version was off by a different amount for each way into a loop. The delays on two
instructions make the ways equally long, so that one formula holds and the errors do not add up.

*A mistake the tests found:* the injector held the clock for one turn more than it was told,
because `jmp xdec` came only at the end of the loop.

*Limits.* An open-drain line can only be pulled low, so a 0 cannot be made a 1, nor an ACK a NACK.
A fault can hit the address's ACK or the 28 bytes after it. One transfer is matched by its address
only.

## Still open

- About 29% of the 8x4 area is left. Latches instead of flip-flops for program memory would
  roughly halve the storage, if more room is needed.
- 13 capacitance and 31 slew warnings are left. In an earlier run with 20 for capacitance, those
  were on long wires that carry the program-write registers and the bus write data across the die,
  about 29% over the limit at worst (`docs/verification.md`). The flow's post-routing repair step,
  off in the Tiny Tapeout configuration, was tried and did not clear them: they only show after
  detailed routing, so it was taken out again. They stay as warnings.
- Engine to engine: FIFO chaining and waiting on another engine. The USB device did with
  pins what FIFO chaining would do (above); nothing has needed more.
- No call and return, and no XOR beyond the CRC unit. The `misc` sub-opcodes 6-15 are free.
  The PS/2 host still repeats its receive and send loops.
- A watch for one kind of edge, for CAN's resynchronisation (above), and a way to receive
  extended frames in the space CAN leaves.

## Settled while writing the RTL

- **`clkdiv` is 16 bits** (1-65536 clocks per tick), which reaches 300 baud at 50 MHz.
- **The program length is a setting.** The pc wraps after the last instruction, so the engine
  needs that address. In v3 it wraps to the program's start (`START`) rather than to 0.
- **The program memory has a synchronous read**, like an SRAM macro. The engine fetches the
  next instruction as the current one completes, so a macro can replace the flip-flops later.
- **Each block of program memory holds a write for a clock** before it goes in, so each bit
  of a write drives one block's 32 words rather than all 256. The first v3 run of the flow
  spread every write bit across the die and broke slew, capacitance and antenna limits on the
  way. A read on the clock the held write goes in returns the held word, so nothing outside the
  memory can tell. The check for that read is made a clock early, when the write arrives,
  to keep it off the fetch path. That is safe because a block can only be written while its
  engine is halted, so the engine's read address cannot change in between.
- **Pin inputs are synchronised outside the engine.** The engine matches the emulator exactly;
  the top level adds two clocks of input delay that the emulator does not model.
- **The host interface is an SPI target** on `ui[5..7]` and `uo[7]` (`src/pemu_host.v`, described
  in `docs/info.md`). Output 7 is therefore not available to programs, and the assembler
  rejects it.
- **The flags live beside the FIFOs**, not in the engine. A flag that the program sets on the
  same clock the host clears it stays set.
- **In v3 the registers live with what they control.** The SPI interface (`pemu_host.v`) only
  turns bytes into register accesses; each engine's settings, FIFOs and flags are in its core
  (`pemu_core.v`), and the run bits, block owners and program address are in the cluster
  (`pemu_cluster.v`). So the lockstep tests drive the same registers the host does, without SPI.

## Things the RTL must match

`test/engine` checks all of these by running the RTL in lockstep with the chip model.

- Within a tick, pins are read before anything is written. `in SDA side low` samples the level
  from before the clock falls.
- A side-set takes effect on the first tick of its instruction, even if the instruction stalls.
- Reading a `uio` pin that any engine is driving returns the driven level, not the pad.
- `jmp xdec` and `jmp ydec` decrement even when the jump is not taken, so the register reads
  `0xFF` after a loop.
- A `wait` whose pin is at its level completes, even if the escape pin is at its level too.
  A `wait` that escapes skips its delay.
- Within a clock every engine reads the pins as they were before it, so an engine sees what
  another drives on the next clock, never the same one.
- A halted engine is held in reset: its pc sits at `START` and its outputs are released. It
  runs its first instruction on the clock after the host starts it, ticking on the last clock
  of each tick from then on.
- A register access lands on a clock edge, decided from the state before it: a write to a TX
  FIFO that is full before the edge is dropped, even if the program takes a byte on that edge,
  and a read takes the byte that was there before the edge.
