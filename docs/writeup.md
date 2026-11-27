# A protocol emulator ASIC, and how it was verified

An entry for the [Jane Street protocol emulator ASIC
competition](https://blog.janestreet.com/protocol-emulator-asic-competition/): a reprogrammable
chip for bit-level protocols, for IHP's 130 nm CMOS5L process through Tiny Tapeout, in 8x4
tiles.

## In short

- **The chip** has four small protocol engines. They share 256 instructions of program memory
  and the 24 pins, and a host loads and feeds them over SPI. An engine is something like the
  RP2040's PIO: a few instructions that move single bits between pins and shift registers,
  with exact timing, and FIFOs to the host.
- **It is flexible.** The instruction set was designed by writing protocols against a software
  model and fixing what got in the way. Then it was frozen, and SPI modes 1 to 3, JTAG, WS2812
  LEDs, 1-Wire, PS/2, SWD, four engines at once and a low-speed USB host were written against
  it with no new instruction. USB showed where it was weakest (clock recovery took most of the
  program, and it could not check a CRC), so v4 adds a timed wait for a change and a CRC unit,
  and nothing else. v4 was frozen in turn, and CAN, the one suggested protocol left, needed no
  change either; nor did a low-speed USB device, the other end of USB.
- **What it runs:** sixteen programs, 838 instructions in all. UART both ways; SPI controller
  and target in all four modes; I2C controller (100 and 400 kHz) and target; a JTAG probe; a
  WS2812 driver; a 1-Wire controller with ROM search and the CRC8 checked on the chip; a PS/2
  host; an SWD probe; a low-speed USB host that enumerates a device; a low-speed USB device (a
  keyboard) that a host enumerates, on two engines; and a CAN node, as a transmitter and a
  receiver on two engines. Up to four run at once, as long as they fit in the eight blocks of program memory.
- **What four engines make possible:** every engine reads the pins as the chip drives them, so
  a controller and a target on two engines talk to each other with nothing outside but
  pull-ups, and two CAN transmitters arbitrate while a third engine receives: the chip can test
  itself. The host can load one engine while the others run.
- **How it is verified:** in layers, each checked against something written independently of
  it.
  - Protocol firmware runs against bus models written from the standards.
  - The RTL is compared with a golden model on every clock: on all the firmware, and on
    120,000 ticks of random programs with coverage targets.
  - The chip is tested end to end through its pins, on the RTL and on the gate-level netlist.
  - Three modules are proved formally.
  - A mutation check breaks the design and the firmware 255 ways, and every break is caught.
- **It passes the Tiny Tapeout flow:** GDS and precheck, timing at 50 MHz with 3.5 ns to spare
  at the slow corner, and all 31 end-to-end tests on the gate-level netlist, CAN and the USB
  device among them. It uses 63.8% of the area.

Everything here can be rerun from the repository: `make test`, `make formal`,
`make mutation`. The rest of this document explains how the chip was built, and why.

## Contents

1. The chip
2. The instruction set, and how it was designed
3. Flexibility: protocols it was not designed for
4. The protocols
5. What four engines make possible
6. Verification
7. Getting it through the flow
8. Using it
9. How AI was used
10. Limitations and next steps

## 1. The chip

![Block diagram: pemu_host turns SPI into register accesses for pemu_cluster, which holds the chip registers, eight blocks of program memory, four engines and the shared pins.](images/chip.svg)

- **Engines.** Each engine has two 8-bit scratch registers (X and Y), an input and an output
  shift register (ISR and OSR), a 16-bit CRC register, a TX FIFO from the host and an RX FIFO
  to it, and four sticky flags. Its 16-bit clock divider makes a tick of 1 to 65,536 clocks. Every instruction takes
  one tick plus a delay of 0 to 7 ticks, so timing is exact and set by the program.
- **Program memory.** 256 instructions in eight blocks of 32. The host gives each block to an
  engine, and an engine runs only from its own blocks. One read port per block was the
  cheapest way to let four engines fetch on every clock without ever waiting (section 2.4).
- **Pins.** Outputs are shared. An output is high if any engine drives it high; an open-drain
  pin is low if any engine pulls it low. Every engine reads `uio` pins at the level the chip
  drives, so one engine sees another's output on the next clock.
- **Host interface.** SPI mode 0 on `ui[5..7]` and `uo[7]`. A transaction is a command byte
  (read or write, engine, register) and data bytes, and the chip clocks out a summary byte
  during the command byte: which engines have data, and which have raised a flag. The host can
  halt, load and start one engine without disturbing the others. `docs/info.md` has the
  register map.
- **Clock.** 50 MHz, with timing met. The USB host wants exactly 48 MHz, which the demo
  board's software can be asked for.

The RTL is in `src/`: `pemu_host.v` (SPI to register accesses), `pemu_cluster.v` (memory,
pins, chip registers), `pemu_core.v` (one engine's FIFOs, flags and settings),
`pemu_engine.v` (the engine), `pemu_fifo.v` and `pemu_progmem.v`.

## 2. The instruction set, and how it was designed

### 2.1 The instructions

Eight opcodes, 16 bits each (`sw/pemu/isa.py` is the reference):

| Op | Does |
| --- | --- |
| `jmp` | jump: always; if X or Y is zero; decrement X or Y and jump if it was not zero; if X and Y differ; if the TX FIFO is empty; if a pin is high; if the last `watch` gave up; if the CRC matches its check value; or shift a bit out of the OSR and jump if it is 1 |
| `wait` | stall until a pin reaches a level, optionally giving up and jumping away if a second pin (the escape pin) reaches a level first |
| `watch` | stall until a pin changes, giving up after a set number of ticks (v4) |
| `in` / `out` | shift a pin, or whether the last `watch` gave up, into the ISR, and into the CRC / shift an OSR bit onto a pin |
| `pin` | drive a pin low or high, let it float, or toggle it |
| `set` | load X or Y with 0-127 |
| `misc` | `pull` and `peek` (TX FIFO to OSR, removing the byte or leaving it), `push` (ISR to RX FIFO), `mov` between X, Y, ISR and OSR, `flag` (raise one of four flags for the host), and `crc` (clear the CRC to zeros or ones) |

Every instruction but `jmp` can also drive one "side" pin and add a delay. Programs carry their
settings: clock divider, shift direction, which `uio` pins are open drain, the side pin, the
escape pin and address, the `watch` timeout, and the CRC polynomial and check value.

### 2.2 The method: software first, protocols decide

The instruction set was designed in software before any RTL, by writing real protocols for it
and changing it only where a protocol got stuck:

1. Write the protocol in assembly for the current instruction set.
2. Test it in the emulator against a model of the device or bus at the other end, written from
   the standard and not from the program.
3. Write down what got in the way: an instruction too many, a register short, a limit
   reached.
4. Change the instruction set only for problems that a program hit, then write the next
   protocols against the new version with the instruction set left alone.

Every feature in the instruction set is used by at least one program, and ideas no program
needed were left out with the reason written down. `docs/isa-notes.md` records each round in
full; this is the short version.

### 2.3 Four rounds

| Round | Written for it | What it found | What the next version added |
| --- | --- | --- | --- |
| v0, a PIO-like strawman | UART TX, SPI controller, I2C controller | MSB-first protocols made the host reverse every byte; I2C needed a scratch pin and 10 instructions a bit; no branch on host data; 32 instructions were too few | v1: shift direction, open-drain pins, side-set, `jmp osr`, `mov`, a named pin for `jmp pin`, 8-bit jump targets |
| v1 | UART RX, SPI target, I2C target | a target waits on one pin but must notice a second (CS, or a STOP on SDA); `pull` could only block; no compare; no way to report an error; 32 instructions too few | v2: waits that give up (escape), `jmp empty` and `peek`, `jmp xney`, flags, 64 instructions |
| v2, frozen | SPI modes 1-3, JTAG, WS2812, 1-Wire, PS/2, SWD | nothing stopped a protocol. Program memory ran out first (PS/2 takes 63 of 64), then registers, then small things (no no-op, no XOR) | v3: four engines and 256 instructions, the instructions unchanged |
| v3 | low-speed USB host | it worked, but clock recovery took most of its 145 instructions (a copy of the receive loop for each line state, 18 polls unrolled), and with no XOR it could not check a CRC before the handshake was due | v4: `watch`, a timed wait for a change; `in timeout`; a CRC unit with `jmp crcok` |
| v4, frozen | CAN | nothing stopped it. A node needs more registers than an engine has, so it takes two; a `watch` sees any edge, where CAN resynchronises on one kind | nothing yet |

Each round paid for itself in the programs. From v0 to v1, the SPI controller went from 8
ticks a bit to 4, and the I2C controller from 10 instructions a bit to 4. From v1 to v2, the
SPI target nearly doubled its top speed (2.3 to 4.2 MHz), and the I2C target's address check
went from 8 instructions to 1. From v3 to v4, the USB host went from 145 instructions to 125
(its receiver from 86 to 55), from 16 ticks a bit to 32, and from acknowledging damaged
packets to refusing them.

v4 kept to what USB showed. A `wait` with a timeout was the first idea, but it waits for a
level, so the receiver would still have needed a copy of its loop for each line state.
`watch` waits for a change, so one loop serves both, and `in timeout` turns its outcome
straight into the NRZI bit: a change is a 0, no change a 1. The CRC unit takes its polynomial
as a setting, so it is not a USB feature: it does any CRC of up to 16 bits sent LSB first, and
with the polynomial bit-reversed, one sent MSB first. The tests check it against the standard
check values for USB's CRC16 and CRC5, 1-Wire's CRC8 and CAN's CRC15, and with polynomial 1 it
computes parity. Four programs use it: USB, the CAN receiver, and, rewritten for it, the PS/2
host (parity, which saved 6 instructions) and the 1-Wire controller (the CRC8, checked on the
chip instead of the host).

### 2.4 Spending the area: v3

v2 used about 11% of the area in the Tiny Tapeout flow, and the frozen-v2 protocols said what
was short: program memory first. So v3 spends the area on memory and on more engines, and
leaves the instructions alone; a v2 program runs on any v3 engine unchanged.

The memory is the expensive part, and how many engines can read it decides its cost. In
generic gates (Yosys) with flip-flop storage:

| Program memory | 1 read port | 2 read ports | 4 read ports |
| --- | --- | --- | --- |
| 64 instructions | 2,700 | 4,300 | 7,600 |
| 128 instructions | 6,200 | 9,800 | 17,800 |
| 256 instructions | 12,500 | 20,700 | 36,500 |

A fully shared 256-instruction memory that four engines read at once would not fit. Eight
blocks with one read port each cost the same as one port, and every engine still fetches on
every clock. The price is that a program takes whole blocks, and that two engines cannot share
one copy of a program. Neither has mattered.

Programs are moved by the host, not by the chip. Jump targets stay absolute, and the host adds
the program's start address to them when it places the program (`isa.relocate`); relative
jumps would have put an adder on the chip's longest path. The host keeps track of free blocks
(`host.Layout`), and the chip enforces only what matters for safety: an instruction goes into
a block only while its engine is halted, and an engine's settings change only while it is
halted.

## 3. Flexibility: protocols it was not designed for

This is the main question the competition asks. The answer here is a record of protocols
written against an instruction set that was not changed for them.

| Protocol | Program | Instructions | Change to the instruction set |
| --- | --- | --- | --- |
| SPI modes 1-3, controller and target | the mode 0 programs, built with other `.define`s | 13 and 20 | none |
| JTAG probe | `jtag.s` | 21 | none |
| WS2812 LEDs | `ws2812.s` | 9 | none |
| 1-Wire controller, with ROM search | `onewire.s` | 29 (32 on v4, with the CRC8 on the chip) | none |
| PS/2 host, both ways | `ps2_host.s` | 63 (57 on v4, with parity from the CRC unit) | none |
| SWD probe | `swd.s` | 23 | none |
| Four programs at once | any | | none |
| Low-speed USB host | `usb_host.s` | 145 on v3 (127 on v4) | none; it then showed what v4 should add |
| CAN node, on v4 | `can_tx.s` and `can_rx.s`, on two engines | 64 and 126 | none |
| Low-speed USB device, on v4 | `usb_dev_rx.s` and `usb_dev.s`, on two engines | 64 and 185 | none |

Most of the work is done by the general features: side-set for clocks, open-drain pins, `jmp
osr` to read control bits from the host or test a computed bit, waits that give up, and `jmp
xney`. Some protocols needed a trick, and the tricks show what the instruction set can stretch
to:

- **Parity without XOR (PS/2).** On v2, Y counted the 1 bits down from 1, so bit 0 of Y ended
  up as the odd-parity bit; receiving, the frame was good if it ended up 0. On v4 the CRC unit
  does it, as a CRC of one bit (polynomial x + 1), and the ISR's 8 bits are the only snag: the
  parity bit must go in through it, so X keeps the byte meanwhile.
- **Exact bit timing across a byte boundary (WS2812).** Every bit must be exactly 10 ticks, but
  fetching the next byte takes ticks. The eighth bit is written out after the loop, as the
  program's last instruction, so the pc wraps to `pull` with no jump, and the `pull` and `set`
  fill the eighth bit's low time.
- **The ROM search on a host (1-Wire).** The program does bit-sized touches; the host walks the
  search tree. It found five devices whose ROMs differ only in their lowest and highest bits.
- **A delay from a wait that cannot end (1-Wire on v4).** To fit a CRC command in one block,
  the 514 us reset pulse is a `watch` on the pin the program is holding low: it cannot change,
  so the watch always runs its full timeout, and a counted loop goes. The CRC command answers
  0 or 0x80 with no constant to hand: Y, which the program never sets, gives the 0, and `in`
  from the idle bus the 1.
- **Clock recovery in software (USB).** See below.

### Low-speed USB

USB was the competition's stretch goal, and the hardest test of the instruction set: 1.5
Mbit/s with NRZI coding and bit stuffing, a receiver that must follow the other end's clock,
and a handshake due within 7.5 bit times (5 us) of a data packet. That is less than one
round trip over SPI, so the chip has to answer it alone.

`usb_host.s` does the bit level, the handshake and the CRC check. The host side
(`sw/pemu/usb.py`) builds the packets, works out their CRCs, and runs control transfers.

It was first written on v3, with no new instruction, on one engine (the bus is half duplex).
It took 145 instructions, most of them clock recovery: a copy of the receive loop for each line
state, J and K, polling the other line with one `jmp pin` a tick. With no XOR it could not
check a CRC before acknowledging, so a packet damaged on the wire was acknowledged and lost.
Those two findings became v4 (section 2.3). On v4, at 48 MHz, a bit is 32 ticks:

- **Sending:** `jmp osr` per bit; a 0 toggles both lines, and Y counts 1s down to insert a
  stuffed 0 after six. The SYNC byte is made on the chip by shifting the 1 that D- reads back
  into an empty ISR.
- **Receiving:** one loop, whatever the line state. `watch` waits for D+ to change in a window
  from 10 ticks before each expected bit boundary to 10 after. A change is a 0 and restarts the
  bit timing from the tick that saw it; no change is a 1; `in timeout` shifts in whichever it
  was. Every path between windows is padded to the tick. In the tests it copes with a device
  clock 1.5% off either way and with each transition moved by up to 100 ns (80 ns when the
  device's clock is fast), so the time between transitions can be off by 160 to 200 ns. That
  is more than the 95 ns a low-speed device may be off by, and more than the 152 ns a host must
  take from a device behind a hub.

  ![Timing diagram of D+ over three bits: a watch window of 10 ticks either side of each expected boundary. A change 3 ticks early gives a 0 and restarts the timing; no change gives a 1; a change 3 ticks late gives a 0.](images/usb-receive.svg)
- **The handshake:** a marker bit in the OSR shifts out after two received bytes, the SYNC and
  the PID, and there the CRC starts. At the EOP, `jmp crcok` decides: a data packet with a good
  CRC gets the queued ACK, and anything else, a handshake or a damaged packet, does not, so the
  device sends a damaged packet again. A test shows that.
- **A device unplugged:** the host's pull-downs then hold the bus in SE0, so an EOP never
  ends. The first v4 program waited for it with no limit and would have hung (found in a code
  review, not by a test); it now gives up after 8 bit times and raises a flag, and the device
  model can be unplugged to test that.

The v4 program takes 127 instructions in four blocks; its receiver went from 86 instructions to
55.

### CAN

CAN (classical CAN, ISO 11898-1) was written against v4 frozen, as the test of whether v4 was
any good beyond USB. It needed no change. A node is two programs on two engines, sharing the
bus pin, at 25 ticks a bit (1 Mbit/s at 50 MHz).

- **`can_tx.s`** (64 instructions) sends any frame, standard or extended, data or remote. The
  host builds the frame and its CRC; the program stuffs a bit after every five equal ones,
  reads back each recessive bit it sends to see whether it has lost the arbitration, and
  checks the acknowledgement. While it waits for the bus, a `watch` looks for another node's
  SOF, and it starts with it if one comes.
- **`can_rx.s`** (126 instructions) follows the sender's clock with a `watch` around each
  expected edge, drops the stuff bits, and feeds every bit to the CRC unit, set to CAN's CRC15
  bit-reversed. In the bit after the CRC delimiter, `jmp crcok` decides whether to pull the
  bus low to acknowledge, as CAN requires; it does not acknowledge its own node's frames, which
  the transmitter marks with its side-set pin. It sends an error flag on a stuff, CRC or form
  error. It takes standard data frames and skips extended and remote ones.

Why two engines: doing both at once needs the bit count, the stuff count, the byte count and
the bits each way, more than four registers. Even one direction needs everything: the receiver
counts the bits of a chunk with a marker bit in the OSR, chooses what to do at the end of a
header chunk down a chain of `jmp xdec`, and gets a constant by `peek`-ing a byte the host
leaves in its FIFO.

The bus model, a CAN node written from the standard, found three timing mistakes in the
programs, each of which would have stopped a real network (section 6.7). One of them is the
limit v4 left: a `watch` sees any edge, but CAN resynchronises only on recessive-to-dominant
ones, because during arbitration the other edge comes from whichever transmitter lets go last.
The receiver resynchronises on both, with a wider window to absorb it.

### A USB device

The other end of USB, also on v4 frozen, is harder in one way: the device has to decide its
answer to every packet within the turnaround, 2 to 6.5 bit times. It must ACK a SETUP's or an
OUT's data if its CRC16 is good, and answer an IN to its address with either the packet that
is ready for that endpoint or a NAK, and stay quiet for every other device's packets. It needed
no change, but it needed two engines and the whole of program memory, every one of the 256
instructions but seven.

- **`usb_dev_rx.s`** (64 instructions) is the receiver of `usb_host.s` again, with a window of 8
  ticks either side of each boundary. It gives the host every packet's bytes, checks the CRC16,
  and passes each decoded bit to the other engine on two internal pins: the bit, and a strobe
  that changes once it is there. A third pin is high from the end of the SYNC to the end of
  the EOP, when the bit pin says whether the CRC was good.
- **`usb_dev.s`** (185 instructions) follows those bits and does the protocol. It sorts the PID
  with `jmp osr`, shifts the seven address bits into an empty ISR and compares them with the
  address the host gave it, takes bit 0 of the endpoint number, and checks the token's CRC5
  with its own CRC unit, which the receiver's CRC16 leaves free. Then it answers: an ACK or a
  NAK it makes itself, or a packet the host armed earlier for that endpoint. It gives the host
  one byte per packet, which says what it did and how many bytes the receiver gave for it.

The registers set the shape. Following a token takes a bit count, the ISR, the address and a
place to keep what it found, which is every register, so the address cannot also be the
stuffing count while sending. So the host stuffs the packets it arms, and sends them as bits,
seven to a byte with a marker above, and the engine only times them. A handshake needs no
stuffing; every handshake PID starts with a 0, so the engine sends that 0 and the other seven
bits from a constant small enough for `set`, which keeps the ISR free for the byte it reports.

The test is a USB host modelled from the standard, which checks the device's turnaround (it
answers 3.0 bit times after the host's EOP), its bit timing (to within a tick), stuffing,
CRCs and EOP. The device enumerates, sends keyboard reports, NAKs when it has none, ignores
other addresses and bad CRCs, stalls requests it does not know, and copes with a host clock
0.5% off and each transition moved by up to about 70 ns. The model and the mutation check
found three mistakes, each now fixed (section 6.7).

## 4. The protocols

| Protocol | Role | Settings tested | Tested against |
| --- | --- | --- | --- |
| UART | transmit and receive | 115200 baud (16-bit divider: 300 baud up); receiver takes a sender 4% slow to 2% fast | a line decoder; the receiver against generated lines with glitches and bad stop bits |
| SPI | controller and target | modes 0-3; target up to 4.2 MHz steady at 50 MHz | an SPI device model that checks setup and hold, and each other |
| I2C | controller and target | 100 kHz and 400 kHz (controller), clock stretching, repeated START, reads and writes, the slowest rise times allowed | an I2C memory model that checks bus timing, and each other |
| JTAG | probe | IR and DR scans of any length, daisy chains | TAP models that follow the IEEE 1149.1 state machine |
| WS2812 | driver | 1.2 us bits | an LED model that checks pulse widths |
| 1-Wire | controller | reset, presence, bit and byte I/O, ROM search, CRC8 checked on the chip, a bus up to 8 us to rise | devices on a bus model with a rise time, one with noise |
| PS/2 | host | both directions, parity, flow control | a keyboard model with line rise times |
| SWD | probe | line reset, DPIDR, MEM-AP reads and writes, WAIT, FAULT, parity errors | a debug port model |
| USB 1.1 low speed | host | enumeration, interrupt reports, NAKs, timeouts, bit stuffing both ways, clock and jitter tolerance, CRC checked on the chip, a device unplugged | a device model with its own decoder and CRCs |
| USB 1.1 low speed | device (two engines): a keyboard | enumeration, reports, NAKs, stalls, other devices' packets, bad CRC5 and CRC16, stuffing errors, lost ACKs, keep-alives and resets, a host clock 0.5% off and jitter | a host model that checks the device's turnaround, timing, stuffing, CRCs and EOP |
| CAN 2.0 | node (two engines) | 1 Mbit/s and 125 kbit/s; sends all four kinds of frame, receives standard data frames; arbitration both ways; a clock 1% off; bad CRC, stuff errors, error flags | CAN nodes modelled from the standard, which arbitrate and signal errors, and each other |

Every program runs in the emulator, on the chip model, on the RTL in lockstep with the model,
and through the chip's pins end to end (on the gate-level netlist too).

## 5. What four engines make possible

- **Several protocols at once.** In one test the USB host enumerates a device while UART out and
  back and the LEDs run on the other three engines, with seven of the eight blocks in use.
  In another, UART TX, UART RX, an SPI controller and WS2812 LEDs run on four clock dividers at
  once.
- **The chip tests itself.** Because engines read each other's outputs, the I2C controller and
  target firmware run on two engines and talk over the chip's own SCL and SDA, with only
  pull-ups outside; so do the SPI controller and target, in all four modes. On a fabricated
  chip this checks the firmware with no other hardware.
- **Loading while running.** The host can halt, load and restart one engine while the others
  keep running, and the chip makes sure it cannot write into a running engine's blocks.
- **One program, two speeds.** The same UART program runs on two engines, on two pins, at two
  baud rates.
- **A pipeline of two engines.** The USB device's receiver decodes the bus and hands each bit to
  a second engine on two internal pins, a bit and a strobe, so that the second has all its
  registers for the protocol. A third pin says when a packet starts and ends, and the second
  engine raises it too while it sends, which tells the receiver to leave the bus alone.
- **A protocol on two engines.** A CAN node is a transmitter and a receiver on two engines and
  one pin, the transmitter telling the receiver through its side-set pin which frames are its
  own. With every block of program memory in use, two transmitters and a receiver on one chip
  arbitrate with each other, the lower ID winning each time, with nothing outside but the
  bus's pull-up.

## 6. Verification

### 6.1 The idea: check everything against something written separately

| Layer | Checked against | Where |
| --- | --- | --- |
| Assembler, emulator, chip model | hand-written expectations, one behaviour per test | `sw/tests/test_pemu.py`, `test_chip.py`, `test_host.py` |
| Firmware | bus models written from the standards | `sw/tests/` |
| Firmware on several engines | the same models, and each other | `sw/tests/test_multi.py` |
| RTL: engines, memory, pins, registers | the chip model, at every clock | `test/engine/` |
| The whole chip, through its pins | an SPI host and the same bus models; also on the gate-level netlist | `test/test.py` |
| The FIFO, the program memory, the SPI interface | reference models, proved equal for every input | `formal/run.py` |
| All of the above | deliberately broken RTL and firmware | `test/mutation.py` |

The tests: 479 software tests, 47 lockstep tests, 31 end-to-end tests, three formal proofs, and
255 mutants. All of it uses open-source tools: Python, cocotb, Icarus Verilog, Verilator, Yosys
and Z3.

### 6.2 Bus models

Each protocol has a model of what sits at the other end, written from the standard: an SPI
device, an I2C memory, JTAG TAPs, WS2812 LEDs, a 1-Wire bus with devices, a PS/2 keyboard, an
SWD debug port, a USB device, a USB host, CAN nodes. They work from line levels and time, know nothing about the
firmware, and check the rules as well as the data: setup and hold times, I2C bus timing, LED
pulse widths, USB turnaround gaps, and nobody driving a line the other end drives. Each model
can also misbehave on purpose (stretch the clock, NAK, answer late, send a bad CRC, leave out
bit stuffing, be unplugged), so the error paths are tested too. The open-drain lines (I2C,
1-Wire, PS/2) take time to rise after they are let go, as a pull-up charging a cable does.
A model whose lines rise at once hides any program that reads a line it has just released.

### 6.3 The golden model and lockstep

The chip model (`sw/pemu/chip.py`) is the whole chip as the host sees it, clock by clock: four
engines, the memory blocks, the pins, every register, and the same SPI bytes as the real chip.
It is the golden model. The lockstep tests run it beside the RTL with the same pin inputs and
the same register accesses, and compare everything at every tick: each engine's registers,
FIFO levels and flags, all the pins, the summary byte, and every register value the host
reads.

Besides the firmware, they run 300 random programs, each on a random engine at a random address,
with random settings, pin inputs and host behaviour. That includes a careless host that writes
to full FIFOs and reads from empty ones, and random bits in the fields instructions ignore.
Coverage counters make the run fail unless it has hit every instruction, both outcomes of
every jump condition, every stall, side-sets while stalled, waits that escape, watches that
see a change and watches that give up, and more, at least 50 times each. Their pins change too
often for a `watch` to run to its longest timeout, 256 ticks, so a directed test does that. Another 30 sets of four random programs run on four engines at once, with
coverage of engines fighting over the same pins.

### 6.4 End to end and gate level

`test/test.py` uses only the chip's pins. An SPI host bit-bangs the interface with a clock that
does not line up with the chip's, loads firmware, and talks to device models on the pins. The
same tests run on the gate-level netlist from the Tiny Tapeout flow: 31 of 31 pass, the USB host,
the USB device and the CAN node among them.

### 6.5 Formal proofs

Simulation covers the inputs the tests give. Three modules are proved right for every input
sequence. Each has, at the end of its own source and inside `ifdef FORMAL`, a reference model
written from its description and assertions that the two agree. Yosys and `yosys-smtbmc` with
Z3 prove the assertions from reset up to a bound and by k-induction, so for every clock.

- **The FIFO** is a four-entry queue, kept in the proof as a shift register: same entries in the
  same order, level, full and empty, including writes when full and reads when empty.
- **The program memory** with held writes (section 7) reads exactly like the plain memory it
  replaced. That holds given that the read address does not change between a write and the
  next clock. Without that assumption the proof fails, so the assumption is real, and the
  source explains why the cluster keeps it.
- **The SPI interface** makes each register access when, where and with the data its
  description says. It also puts the right bit on MISO at every rising edge, for any
  transaction, including one cut short by CS or reset.

The host interface proof found that a comment was false. The program memory relied on "no
register accesses during reset", but a reset landing on the last SCK edge of a byte could
still make one, on its first clock. It could only ever have written a program word that was
being reloaded anyway, but the strobes are now gated with the reset and the proof covers it.

### 6.6 Testing the tests

`test/mutation.py` makes one small change at a time to the RTL or a firmware program and runs
the tests; a change that survives is a gap in the tests. There are 176 firmware mutants, 18 in
the host interface and 59 in the engines and cluster, and all 253 are caught. The 13 mutants in
the modules with formal properties are also run against the proofs alone, and all are caught.
Two of those 13 no simulation test can see, which makes 255 in all.

### 6.7 What the verification found

The layers earned their keep. Each of these was found by the process, not by reading code:

| Found by | What |
| --- | --- |
| a bus model with line rise times | a real bug in the PS/2 host: it read back a line it had just released, so the parity was wrong |
| a 1-Wire bus model with a rise time | the 1-Wire controller left 6 us between slots, which a bus slower to rise than 5 us (4.7k and about 1 nF) turns into less than the 1 us high the standard asks for; it now leaves 10, and works up to 8 us |
| a USB device model with jitter | after a decoding error the USB host went back to waiting for commands while the device was still sending, so the next packet collided; it now waits for the end of the packet |
| a USB host model | two mistakes in the USB device: its receiver checked D+ and then D- while idle, so a K arriving between the two looked like an SE0 and it started two bits late; and its second engine reported each packet before answering it, so when that report made the host restart the engines (to take back a packet armed for a transfer the USB host had given up), the restart cut off the ACK being sent |
| a CAN node model | three timing mistakes in the CAN programs: the receiver waited longer for an idle bus than the gap between two frames, so it could miss every frame on a busy bus; it resynchronised on late recessive edges during arbitration, and missed the next edge; and the transmitter could start its SOF a few ticks after another node's, out of step for the whole arbitration |
| a formal proof | the host interface could make a register access on the first clock of a reset |
| mutation | an instruction in `jtag.s` that did nothing |
| mutation | the USB device's receiver took an EOP straight after six 1s, from K, for the stuffed 0 that should come first, and so acknowledged a packet with a stuffing error; the test written to catch the mutant found it |
| mutation | a USB host driver that asked again for ever when the device kept resending a packet, because a repeat did not count as a retry; a mutant that never acknowledged hung the tests instead of failing them |
| mutation | gaps in the tests, each now closed: models too lenient (I2C stretching the clock only before ACKs, SPI accepting MOSI changing on the sampling edge, USB on the host's bit timing, twice), cases never reached (an empty FIFO read, the USB timeout, a `watch` at its longest timeout, a CAN CRC ending in a stuff bit, a dominant SRR bit, a SOF from another node while the CAN transmitter waits), I2C timing unchecked while the target stretched the clock, and a settings test that wrote the value already there |
| end to end | a bus model whose timekeeping drifted when stepped in 0.2 us ticks |
| the Tiny Tapeout flow | the write path to program memory, which fanned out to every word (section 7) |

### 6.8 What is not covered

- No FPGA run. Nothing has run on a demo board yet; the MicroPython driver (section 8) has only
  run against the chip model and a fake board.
- The formal proofs cover three modules, not the engine or the cluster, which are checked
  against the chip model in simulation.
- The chip synchronises its inputs, so a program sees them two clocks late. The emulator does
  not model that; programs at one or two clocks per tick have to allow for it.
- The USB and CAN lines are driven both ways and have jitter but no rise time; the open-drain
  ones (I2C, 1-Wire, PS/2) have a rise time but are otherwise ideal: no ringing, no noise
  except one 1-Wire bit flipped on purpose.

## 7. Getting it through the flow

Every push runs the Tiny Tapeout flow: synthesis, place and route on IHP CMOS5L at 8x4 tiles
with a 20 ns clock, precheck, and the end-to-end tests on the gate-level netlist.

| | v1 | v2 | v3 | v3, held writes | v3 + USB | v4 |
| --- | --- | --- | --- | --- | --- | --- |
| Engines, program memory | 1, 32 | 1, 64 | 4, 256 | 4, 256 | 4, 256 | 4, 256 |
| Precheck | passed | passed | passed | passed | passed | passed |
| Setup and hold violations | none | none | none | none | none | none |
| Worst setup slack, slow corner | | | 2.1 ns | 5.1 ns | 4.7 ns | 3.5 ns |
| Gate-level end-to-end tests | 12/12 | 16/16 | 28/28 | 28/28 | 29/29 | 31/31 |
| Standard cells | | 9,898 | 46,061 | 41,973 | 41,982 | 48,531 |
| Utilisation | 6.7% | 11.1% | 60.6% | 59.4% | 59.4% | 63.8% |

The v4 column is three runs of the same RTL. The first (`4cf8933`) passed the 29 tests there
were then; the second (`b4a6d31`), with CAN and the later firmware, passed 30, and its layout
matched the first in every one of the flow's 195 final metrics; the third (`c31328b`), with
the USB device, passed 31.

![Two column charts. Area used: v1 6.7%, v2 11.1%, v3 60.6%, v3 with held writes 59.4%, v3 with USB 59.4%, v4 63.8%. Worst setup slack: v3 2.1 ns, held writes 5.1 ns, v3 with USB 4.7 ns, v4 3.5 ns.](images/flow-results.svg)

The first v3 run used 60.6% of the area, not the 44% that scaling v2 by its Yosys cell count
predicted: about 16,000 cells were buffers. It also left slew, capacitance and antenna
warnings, and they all traced to one place. Each bit of an instruction being written drove an
input on all 256 words of program memory, across the whole die, through long trees of small
buffers.

The fix was in the RTL. Each 32-word block now keeps its own copy of a write for one clock
before it goes in, so a write bit drives 32 words beside it. A read on the clock the held write
goes in returns the held word, so nothing outside the memory can tell the difference. The
comparison for that read is made a clock early, which keeps it off the fetch path; that is safe
because a block can only be written while the engine that reads it is halted. A lockstep test
covers the one case where the difference could show, and a formal proof covers all of them.
The next run had no antenna violation and 2 slew warnings instead of 22. Setup slack went from
2.1 ns to 5.1 ns, about 4,000 cells were saved, and the build was an hour shorter.

Fourteen capacitance warnings remain, on wires that must cross the die (the program-write
registers going out to the eight blocks, the bus write data going to every engine): small
buffers driving 8 to 17 loads, at most 25% over the limit. Timing is computed with the real
loads and passes, and the precheck accepts the warnings. LibreLane's repair step after global
routing did not clear them, since they appear only after detailed routing.

v4 adds about 65 flip-flops per engine (the CRC register, the `watch` count and the five new
settings). It came out at 16% more cells than v3 with the USB host but only 7% more area,
since most of the new cells are small gates and inverters: 63.8% of the area instead of 59.4%.
Setup slack fell from 4.7 ns to 3.5 ns, because the decision whether an instruction completes
now also compares the `watch` count and the CRC, and that decision drives the pins and the next
fetch. Four nets in that logic have slew warnings; the capacitance warnings are the same kind
as before. About a third of the area is still free.

## 8. Using it

- **Assemble:** `python -m pemu.asm program.s`. A program's `.define`s can be replaced on the
  command line, which is how one source builds all four SPI modes.
- **Run in the emulator or the chip model:** `pemu.emu.Emu` for one engine,
  `pemu.chip.Chip` for the whole chip, with the same SPI bytes as the real one.
- **Drive the real chip:** `sw/pemu/host.py` builds every SPI transaction, and places programs
  in free blocks. `sw/board/pemu_board.py` does the same in MicroPython on the demo board's
  RP2350, and `python -m pemu.image program.s` turns a program into an image for it.
- **Protocol drivers on the host side:** `jtag.py` (IR and DR scans), `onewire.py` (ROM
  search, CRC), `swd.py` (DP and MEM-AP access), `usb.py` (packets, CRCs, control transfers).

## 9. How AI was used

> **To the author:** this section must describe your own use of AI, as the competition asks.
> The draft below describes what the repository and the working sessions show; check every
> statement, change anything that is not how you worked, and add your own account where marked.

The design, the firmware, the models, the tests and the documents in this repository were
written with Claude, Anthropic's AI model, working in Claude Code: it read and wrote files and
ran the tools (Python, Icarus Verilog, Verilator, Yosys, Z3, GitHub's CLI) in the repository.
The author set the direction and made the decisions: what to build next and in what order,
which options to take when Claude laid them out (for example, to spend the spare area on four
engines, to fix the program memory's write fanout in the RTL, to try LibreLane's
post-routing repair and then drop it, to make v4 out of what the USB host found), and every
commit and push.

*[Author: add how you worked with it — how you reviewed its work, where you changed or
overruled it, what you wrote yourself, and roughly how much time you spent.]*

The verification approach was the main safeguard against the AI's mistakes, and it was needed.
Claude's output was treated as unchecked until a test, a model or a proof had checked it, and
the sessions show that rule catching real errors:

- **Wrong expectations in its own tests.** For example, toggle counts, flag sequences and
  program sizes. Each was found by running the test and working out which side was wrong.
- **Timing slips in hand-timed firmware.** In the USB host, two paths were a tick off. Checking
  the program tick by tick against its comments found them, before the tests did. In CAN, the
  bus model found three timing mistakes that would each have stopped a real network
  (section 6.7).
- **Misremembered facts.** Two of four CRC5 values it recalled from a USB white paper were
  wrong. Checking against token bytes from real bus captures, and against a second CRC written
  a different way, settled which were right.
- **A claim in a comment that was not true.** The formal proof of the host interface showed
  that a register access could happen during reset (section 6.5).
- **Tests weaker than they looked.** Mutation testing found that its USB device model was too
  lenient, and that no test pinned down the USB timeout. Both were fixed, and the mutants are
  now caught. On v4 it found the device model too lenient again, a `watch` timeout no test
  reached, and a retry loop in its own USB driver that never gave up. Its I2C and 1-Wire bus
  models let lines rise at once; given a rise time, they showed that its 1-Wire controller left
  too little time between slots for a bus slow to rise.
- **Stale statements.** After v4 its documents and a test comment still said the USB host took
  five blocks of program memory, a v3 figure; it is four. Reading them again found it, and the
  test now checks the real number.
- **Tool surprises.** Yosys turned the first version of the held-write memory into a
  transparent read port, which put the memory read on the fetch path. Synthesis showed this
  through the longest path, and the design was changed to avoid it.

Each document records what was tried and what was found, including things that did not work.
For example, LibreLane's post-routing repair was tried and dropped. A reader can rerun every
claim, and every number here comes from a test run, a proof or a flow report.

## 10. Limitations and next steps

The two biggest limits the programs found, clock recovery taking most of the USB host and no
way to check a CRC, are what v4 answers. What remains:

- **One timeout per program.** Every `watch` in a program waits at most the same number of
  ticks; a longer wait has to loop.
- **A `watch` sees any edge.** CAN resynchronises only on recessive-to-dominant edges; the CAN
  receiver resynchronises on both, and needs a wider window to absorb the late ones. A watch
  for one kind of edge is the first thing a v5 would add.
- **Registers.** A CAN node needs two engines, and its receiver needs a constant from the
  host. Receiving extended and remote frames, rather than skipping them, would need about 30
  more instructions, which do not fit beside the transmitter.
- **No call and return.** The PS/2 host repeats its receive and send loops.

Not done yet:

- CAN error counting, error-passive and bus-off, which the host could do from the flags.
- The USB device arms one packet at a time, so a report waiting on endpoint 1 holds up endpoint
  0 until the USB host polls for it; it has endpoints 0 and 1 only, does not check a token's
  PID check bits, and takes back a stale packet only by restarting its engines.
- An SRAM macro instead of flip-flop program memory.
- A run on the demo board, and a fast SPI for the board driver, which USB will need.

## Where things are

| Path | Contents |
| --- | --- |
| `src/` | RTL; the formal properties sit at the end of three of its files |
| `sw/pemu/` | instruction set, assembler, emulator, chip model, host side, protocol drivers |
| `sw/programs/` | the sixteen programs |
| `sw/tests/` | bus models and the software tests |
| `sw/board/` | the MicroPython driver for the demo board |
| `test/` | end-to-end tests, lockstep tests (`test/engine/`), mutation check |
| `formal/` | the formal proof runner |
| `docs/` | this write-up; `isa-notes.md` (every design decision, round by round), `verification.md` (every test and what it found), `info.md` (the datasheet) |
