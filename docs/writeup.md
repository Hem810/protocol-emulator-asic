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
  and nothing else. v4 was frozen in turn, and CAN, a low-speed USB device and DALI needed no
  change either.
- **What it runs:** eighteen programs, 995 instructions in all. UART both ways; SPI controller
  and target in all four modes; I2C controller (100 and 400 kHz) and target; a JTAG probe; a
  WS2812 driver; a 1-Wire controller with ROM search; a PS/2 host; an SWD probe; a low-speed
  USB host that enumerates a device; a low-speed USB device, a keyboard, on two engines; a CAN
  node on two engines; and a DALI lighting controller and control gear, which on two engines
  commission each other. Several run at once, as long as they fit in the eight blocks of
  program memory.
- **What four engines make possible:** every engine reads the pins as the chip drives them, so
  engines can share one protocol (the CAN node, the USB device) or test each other: an I2C
  controller and target talk over the chip's own pins with nothing outside but pull-ups, and
  two CAN transmitters arbitrate while a third engine receives.
- **How it is verified:** in layers, each checked against something written independently of
  it.
  - Protocol firmware runs against bus models written from the standards.
  - The RTL is compared with a golden model on every clock: on all the firmware, and on
    120,000 ticks of random programs with coverage targets.
  - The chip is tested end to end through its pins, on the RTL and on the gate-level netlist.
  - Three modules are proved formally.
  - The tests reach every line and every branch of the RTL.
  - A mutation check breaks the design and the firmware 287 ways, and every break is caught.
- **It passes the Tiny Tapeout flow:** precheck, timing at 50 MHz with 2.9 ns of setup slack at
  the slow corner, and all 33 end-to-end tests on the gate-level netlist. It uses 63.2% of the
  area. [The layout opens in a 3D viewer](https://hem810.github.io/protocol-emulator-asic/).

Everything here can be rerun from the repository: `make test`, `make coverage`, `make formal`,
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
  to it, and four sticky flags. Its 16-bit clock divider makes a tick of 1 to 65,536 clocks.
  Every instruction takes one tick plus a delay of 0 to 7 ticks, so timing is exact and set by
  the program.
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
- **Clock.** 50 MHz, with timing met. USB wants exactly 48 MHz, which the demo board's
  software can be asked for.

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
| v4, frozen | CAN node, USB device, DALI | nothing stopped them. Each needs two engines, having more state than one engine's four registers hold; a `watch` sees any edge, where CAN resynchronises on one kind | nothing yet |

Each round paid for itself in the programs. From v0 to v1 the SPI controller went from 8 ticks
a bit to 4, and the I2C controller from 10 instructions a bit to 4. From v1 to v2 the SPI
target's top speed went from 2.3 to 4.2 MHz, and the I2C target's address check from 8
instructions to 1. From v3 to v4 the USB host went from 145 instructions to 127 (its receiver
from 86 to 55), and from acknowledging damaged packets to refusing them.

v4 kept to what USB showed. A `wait` with a timeout would still have needed a receive loop
for each line state, since it waits for a level; `watch` waits for a change, so one loop serves
both, and `in timeout` turns its outcome straight into the NRZI bit. The CRC unit takes its
polynomial as a setting, so it is not a USB feature: it does any CRC of up to 16 bits, either
bit order, and parity. Six programs use it.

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

A shared 256-instruction memory that four engines read at once would not fit. Eight blocks
with one read port each cost the same as one port, and every engine still fetches on every
clock; the price, which has not mattered, is that a program takes whole blocks. The host
places programs and adds their start address to their jump targets, which keeps an adder off
the chip's longest path.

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
| DALI controller and control gear, on v4 | `dali.s` and `dali_gear.s` | 80 and 77 | none |

Most of the work is done by the general features: side-set for clocks, open-drain pins, `jmp
osr` to read control bits from the host or test a computed bit, waits that give up, and `jmp
xney`. Some protocols needed a trick, and the tricks show how far the instruction set
stretches:

- **Parity without XOR (PS/2).** On v2, Y counted the 1 bits down from 1, so bit 0 of Y ended
  up as the odd-parity bit. On v4 the CRC unit does it, as a CRC of one bit.
- **Exact bit timing across a byte boundary (WS2812).** Every bit must be exactly 10 ticks, but
  fetching the next byte takes ticks. The eighth bit is written out as the program's last
  instruction, so the pc wraps to `pull` with no jump, and the fetch fills the bit's low time.
- **The ROM search on a host (1-Wire).** The program does bit-sized touches; the host walks the
  search tree. It finds five devices whose ROMs differ only in their lowest and highest bits.
- **A delay from a wait that cannot end (1-Wire on v4).** The 514 us reset pulse is a `watch`
  on the pin the program is holding low: it cannot change, so the watch always runs its full
  timeout. That replaced a counted loop, and made room for a CRC command in one block.

### Low-speed USB

USB was the competition's stretch goal, and the hardest test of the instruction set: 1.5
Mbit/s with NRZI coding and bit stuffing, a receiver that must follow the other end's clock,
and a handshake due within 7.5 bit times (5 us) of a data packet, less than one round trip over
SPI. `usb_host.s` does the bit level, the handshake and the CRC check; `sw/pemu/usb.py` builds
the packets and runs control transfers. On v3, clock recovery took most of its 145
instructions, and with no XOR it acknowledged damaged packets; those two findings became v4.
On v4, at 48 MHz, a bit is 32 ticks:

- **Receiving:** one loop, whatever the line state. `watch` waits for D+ to change in a window
  from 10 ticks before each expected bit boundary to 10 after. A change is a 0 and restarts the
  bit timing from the tick that saw it; no change is a 1; `in timeout` shifts in whichever it
  was. Every path between windows is padded to the tick. In the tests it copes with a device
  clock 1.5% off and each transition up to 100 ns out (80 ns when the device's clock is fast),
  more than the 95 ns a low-speed device may be off by.

  ![Timing diagram of D+ over three bits: a watch window of 10 ticks either side of each expected boundary. A change 3 ticks early gives a 0 and restarts the timing; no change gives a 1; a change 3 ticks late gives a 0.](images/usb-receive.svg)
- **Sending:** `jmp osr` per bit; a 0 toggles both lines, and Y counts 1s to stuff a 0 after
  six.
- **The handshake:** at the EOP, `jmp crcok` decides whether the queued ACK goes, so a damaged
  packet is not acknowledged and the device sends it again. A device unplugged leaves the bus
  in SE0; the program gives up on the EOP after 8 bit times and raises a flag.

### CAN

CAN (classical CAN, ISO 11898-1) was written against v4 frozen, to test whether v4 was any good
beyond USB. It needed no change. A node is two programs on two engines sharing the bus pin, at
25 ticks a bit (1 Mbit/s at 50 MHz).

- **`can_tx.s`** (64 instructions) sends any frame from bits the host prepares: it stuffs,
  reads back each recessive bit to see whether it has lost the arbitration, checks the
  acknowledgement, and starts with another node's SOF if one comes while it waits.
- **`can_rx.s`** (126 instructions) follows the sender's clock with a `watch` around each
  expected edge, drops the stuff bits, checks the CRC15 with the CRC unit, acknowledges good
  frames (not its own node's, which the transmitter marks on its side-set pin), and sends an
  error flag on a stuff, CRC or form error. It skips extended and remote frames.

Both directions at once need more than four registers, hence two engines. The CAN node model
found three timing mistakes (section 6.8), one of them the limit v4 left: a `watch` sees any
edge, but CAN resynchronises only on recessive-to-dominant ones. The receiver uses both, with a
wider window.

### A USB device

The other end of USB, also written against v4 frozen, is harder in one way: the device must
decide its answer to every packet within the turnaround, 2 to 6.5 bit times after the host's
EOP. It ACKs a SETUP's or an OUT's data if its CRC16 is good; it answers an IN to its address
with the packet ready for that endpoint, or a NAK; and it says nothing to another device's
packets, or to a token with a bad CRC5. It needed no change, but it takes two engines and all
eight blocks of program memory.

![Block diagram and timeline: engine 0 runs usb_dev_rx.s, which decodes the bus, checks the CRC16 and passes each bit to engine 1 on the pins PKT, STB and DBIT; engine 1 runs usb_dev.s, which checks the PID, address, endpoint and CRC5 and answers three bit times after the EOP, raising PKT while it sends.](images/usb-device.svg)

- **`usb_dev_rx.s`** (64 instructions) is the `usb_host.s` receiver again. It gives the host
  each packet's bytes, checks the CRC16, and passes each bit to the other engine on internal
  pins: the bit, a strobe, and a pin that is high for the length of a packet.
- **`usb_dev.s`** (185 instructions) follows those bits. It sorts the PID with `jmp osr`,
  compares the seven address bits with its address, takes bit 0 of the endpoint, and checks
  the CRC5 with its own CRC unit. Then it answers, 3.0 bit times after the EOP: an ACK or a
  NAK it makes itself, or a packet the host armed for that endpoint. Its one byte per packet to
  the host says what it did and how many bytes the receiver gave.

The registers set the shape. Following a token takes all four: a bit count, the address, the
bits and the PID. So the address cannot also be the stuffing count while sending: the host
stuffs the packets it arms, and the engine only times them. Every handshake PID
starts with a 0, so the engine sends that 0, then the other seven bits from a constant small
enough for `set`.

Against a USB host model written from the standard, the device enumerates, sends keyboard
reports, ignores other addresses and bad CRCs, and copes with a host clock 0.5% off and
transitions up to about 70 ns out (the standard allows 25 ns). The model and the mutation
check found three mistakes (section 6.8).

### Adding a protocol: DALI, start to finish

The protocols above show what the instruction set can do; this shows what adding one involves.
DALI, the lighting bus of IEC 62386, came last, and was picked because it uses a line code
nothing else here does: Manchester, with an edge in the middle of every bit. It was written
against v4 frozen, like CAN and the USB device, as a controller and as control gear.

1. **The standard's numbers.** What matters to a chip fits on a page: a half bit (Te) of 416.7
   us; a transmitter's half bits 366.7 to 466.7 us, while a receiver must take 333.3 to 500
   us; 2.4 ms of idle ends a frame; an answer starts 5.5 to 10.5 ms after the frame it answers.
   IEC 62386-101 is not free, so these come from vendor notes that quote its tables
   (`docs/isa-notes.md` says which). What none of them say, how long a controller waits for an
   answer and what a garbled one means, became choices made in the open: the chip reports none,
   a byte, or garbled, and the host decides.
2. **A model of the other end, before the program.** `DaliGear` decodes frames by the
   receiver's table, holds the controller to the transmitter's, answers the commands of IEC
   62386-102 anywhere in the window, at any speed and jitter, and takes part in the random
   address search. `DaliController` does the same from the other side. The two were tried on
   each other first: the controller model gave three gear models short addresses.
3. **Fitting it to an engine.** A tick of 26 us makes a half bit 16 ticks. Sending is a `jmp
   osr` per bit. Receiving anchors on the middle edges: after one at tick d, the receiver table
   puts the next 25.6 to 38.4 ticks later and any edge between bits at most 19.2 later, so one
   `watch` from d+21 to d+39 sees only the next middle edge, and the level after it is the bit.
   No instruction was missing: the controller is 80 instructions, the gear 77.
4. **What got in the way.** Three mistakes, each found by a test: a `watch` takes its pin's
   level on its first tick, so a start bit falling then was missed, and at the slowest speed a
   receiver must take, its middle edge too (the controller now polls for the start bit); a
   two-tick gap between watches lost answers that came at random times; and the gear waited 3
   ms after a collision before listening again, when a controller may send after 2.4 ms. The
   mutation check then found two gaps in the tests, now closed.
5. **Every layer.** In the emulator, the controller against gear models and the gear against a
   controller model; on the chip model, both programs on two engines sharing a pin with two
   model gear, where the chip's controller gives all three short addresses, its own gear among
   them; both in lockstep with the RTL; both end to end through the pins; and 29 mutants, all
   caught.

It was written and tested in one working session (section 9), and the instruction set was not
touched.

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
| DALI (IEC 62386) | controller and control gear | 16- and 24-bit forward frames, backward frames anywhere in the 5.5 to 10.5 ms window, half bits from 333 to 500 us and jitter, two gear answering at once, broken frames, the random address search, the chip commissioning its own gear | control gear and controller models that decode by the standard's receiver table and check the transmitter's |
| CAN 2.0 | node (two engines) | 1 Mbit/s and 125 kbit/s; sends all four kinds of frame, receives standard data frames; arbitration both ways; a clock 1% off; bad CRC, stuff errors, error flags | CAN nodes modelled from the standard, which arbitrate and signal errors, and each other |

Every program runs in the emulator, on the chip model, on the RTL in lockstep with the model,
and through the chip's pins end to end (on the gate-level netlist too).

## 5. What four engines make possible

- **Several protocols at once.** In one test the USB host enumerates a device while UART out and
  back and the LEDs run on the other three engines; in another, UART TX, UART RX, an SPI
  controller and WS2812 LEDs run on four clock dividers at once. The same UART program also
  runs on two engines, on two pins, at two baud rates.
- **One protocol on two engines.** A CAN node is a transmitter and a receiver sharing one pin,
  the transmitter marking its own frames for the receiver on its side-set pin. The USB device
  is a pipeline: the receiver hands each decoded bit to a second engine on two pins, and the
  second engine raises the receiver's packet pin while it sends (outputs are OR-ed), which
  tells the receiver to leave the bus alone.
- **The chip tests itself.** The I2C controller and target run on two engines and talk over the
  chip's own SCL and SDA, with only pull-ups outside; so do the SPI controller and target, in
  all four modes. With every block in use, two CAN transmitters and a receiver arbitrate on
  one pin, the lower ID winning each time. And the DALI controller commissions the DALI gear on
  the next engine, by the random address search. On a fabricated chip this checks the firmware with
  no other hardware.
- **Loading while running.** The host can halt, load and restart one engine while the others
  keep running, and the chip makes sure it cannot write into a running engine's blocks.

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
| How much of the RTL the tests reach | Verilator's line, branch, condition and toggle counts | `test/coverage.py` |
| All of the above | deliberately broken RTL and firmware | `test/mutation.py` |

The tests: 506 software tests, 52 lockstep tests, 33 end-to-end tests, three formal proofs, and
287 mutants. The RTL tests pass on two simulators, Icarus Verilog and Verilator. All of it uses
open-source tools: Python, cocotb, Icarus Verilog, Verilator, Yosys and Z3.

### 6.2 Bus models

Each protocol has a model of what sits at the other end, written from the standard: an SPI
device, an I2C memory, JTAG TAPs, WS2812 LEDs, a 1-Wire bus with devices, a PS/2 keyboard, an
SWD debug port, a USB device, a USB host, CAN nodes, DALI control gear and controllers. They work from line levels and time, know
nothing about the firmware, and check the rules as well as the data: setup and hold times, bus
timing, turnaround gaps, and nobody driving a line the other end drives. Each can misbehave on
purpose (NAK, answer late, send a bad CRC, leave out bit stuffing, be unplugged), so the error
paths are tested too, and open-drain lines take time to rise, as a pull-up charging a cable
does.

### 6.3 The golden model and lockstep

The chip model (`sw/pemu/chip.py`) is the whole chip as the host sees it, clock by clock: four
engines, the memory blocks, the pins, every register, and the same SPI bytes as the real chip.
It is the golden model. The lockstep tests run it beside the RTL with the same pin inputs and
register accesses, and compare at every tick each engine's registers, FIFO levels and flags,
all the pins, the summary byte, and every register value the host reads.

Besides the firmware, they run 300 random programs, each on a random engine at a random
address, with random settings, pin inputs and host behaviour, including a careless host that
writes to full FIFOs and reads from empty ones. Coverage counters make the run fail unless it
has hit every instruction, both outcomes of every jump condition, every stall, side-sets while
stalled, waits that escape, and watches that see a change and that give up, at least 50 times
each. Another 30 sets of four random programs run on four engines at once, fighting over the
same pins. Directed tests reach what the random ones cannot: a `watch` at its longest timeout,
the largest clock divider.

### 6.4 End to end and gate level

`test/test.py` uses only the chip's pins. An SPI host bit-bangs the interface with a clock that
does not line up with the chip's, loads firmware, and talks to device models on the pins. The
same tests run on the gate-level netlist from the Tiny Tapeout flow: in the last run 33 of 33
passed, the USB host, the USB device, the CAN node and DALI among them.

### 6.5 Formal proofs

Three modules are proved right for every input sequence, not only the ones the tests give.
Each has, at the end of its source and inside `ifdef FORMAL`, a reference model written from
its description and assertions that the two agree. Yosys and `yosys-smtbmc` with Z3 prove them
from reset up to a bound and by k-induction, so for every clock.

- **The FIFO** behaves as a four-entry queue, including writes when full and reads when empty.
- **The program memory** with held writes (section 7) reads exactly like the plain memory it
  replaced, given a read address that holds still for a clock after a write, which the
  cluster guarantees; without that assumption the proof fails.
- **The SPI interface** makes each register access when, where and with the data its
  description says, and puts the right bit on MISO at every edge, for any transaction,
  including one cut short by CS or reset. Its proof found that a reset landing on the last SCK
  edge of a byte could still make an access, which a comment said could not happen.

### 6.6 Coverage

`make coverage` runs the lockstep and end-to-end tests again under Verilator with coverage on,
and joins what the two reach by position in the design. A point counts if either suite reaches
it, and the four engines' copies count as one.

| RTL | Lines | Branches | Condition terms | Toggles |
| --- | --- | --- | --- | --- |
| reached by the tests | 101 of 101 | 114 of 114 | 239 of 241 | 3,197 of 3,200 |

The five points missed cannot be reached: Tiny Tapeout's enable input, which the design
ignores; the cluster's `uo[7]`, which MISO replaces; and three terms of the sinks that tell the
linter a signal is unused on purpose, constant by design. The script names them, and fails if
anything else is missed.

The first measurement found two gaps, now closed. No end-to-end test used fifteen of the top
level's pin bits (four inputs, four `uio` inputs, five outputs and two `uio` outputs), or
raised a flag on engines 2 and 3. The lockstep tests use every pin, but on the cluster, below
the top level's wiring and input synchronisers, and three mutants that swap two pins in that
wiring survived every end-to-end test. A test that drives every pin both ways now catches
them. And no test had used a clock divider above a few thousand, so its top five bits had never
counted; a lockstep test now runs one at 65,536.

### 6.7 Testing the tests

`test/mutation.py` makes one small change at a time to the RTL or a firmware program and runs
the tests; a change that survives is a gap in the tests. There are 205 firmware mutants, 21 in
the host interface and the top level, and 59 in the engines and cluster, and all 285 are
caught. The 13 mutants in the modules with formal properties are also run against the proofs
alone, and all are caught; two of them no simulation test can see, which makes 287 in all.

### 6.8 What the verification found

Each of these was found by the process, not by reading code:

| Found by | What |
| --- | --- |
| a bus model with line rise times | a real bug in the PS/2 host: it read back a line it had just released, so the parity was wrong |
| a 1-Wire bus model with a rise time | the 1-Wire controller left 6 us between slots, which a bus slower to rise than 5 us turns into less than the 1 us high the standard asks for; it now leaves 10, and works up to 8 us |
| a USB device model with jitter | the USB host, after a decoding error, sent its next packet while the device was still sending |
| a USB host model | in the USB device, an idle loop that could start decoding two bits late, and a report pushed before the answer it described, so a restart it prompted could cut off an ACK |
| DALI gear models | the DALI controller could miss a start bit that fell on a watch's first tick, or between two watches, and so lose the whole answer |
| the chip commissioning its own gear | the DALI gear waited longer after a collision than a controller may before its next frame, and missed that frame |
| a CAN node model | three timing mistakes, each of which would have stopped a real network: an idle wait longer than the gap between frames, resynchronising on late edges during arbitration, and a SOF a few ticks behind another node's |
| a formal proof | the host interface could make a register access on the first clock of a reset |
| coverage | no end-to-end test used fifteen of the top level's pin bits, so two pins swapped in its wiring went unnoticed (section 6.6) |
| mutation | an instruction in `jtag.s` that did nothing |
| mutation | the USB device's receiver took an EOP straight after six 1s for the stuffed 0 that should come first, so it acknowledged a packet with a stuffing error; the test written to catch the mutant found it |
| mutation | a USB host driver that asked again for ever when the device kept resending a packet |
| mutation | seventeen gaps in the tests, each now closed: bus models too lenient, cases no test reached, a test that wrote the value already there (`docs/verification.md` lists them) |
| the Tiny Tapeout flow | the write path to program memory, which fanned out to every word (section 7) |

### 6.9 What is not covered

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

| | v1 | v2 | v3 | v3, held writes | v3 + USB | v4 | v4, new tools |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Engines, program memory | 1, 32 | 1, 64 | 4, 256 | 4, 256 | 4, 256 | 4, 256 | 4, 256 |
| Precheck | passed | passed | passed | passed | passed | passed | passed |
| Setup and hold violations | none | none | none | none | none | none | none |
| Worst setup slack, slow corner | | | 2.1 ns | 5.1 ns | 4.7 ns | 3.5 ns | 2.9 ns |
| Gate-level end-to-end tests | 12/12 | 16/16 | 28/28 | 28/28 | 29/29 | 31/31 | 33/33 |
| Standard cells | | 9,898 | 46,061 | 41,973 | 41,982 | 48,531 | 45,397 |
| Utilisation | 6.7% | 11.1% | 60.6% | 59.4% | 59.4% | 63.8% | 63.2% |

The two v4 columns are the same RTL. The first is three runs (`4cf8933`, `b4a6d31`, `c31328b`),
which passed the 29, 30 and 31 tests there were at the time and gave the same layout: every
final metric of the flow matched. Before the fourth (`881536c`, with DALI and the test of every
pin) Tiny Tapeout moved its flow to LibreLane 3.1.0, with a newer Yosys and process kit, so the
same Verilog came out as a different layout: 6% fewer cells and 0.6 ns less setup slack. The
worst hold slack, at the fast corner, fell from 0.10 ns to 0.003 ns. That still passes, and it
is what remains after the flow has taken off 0.25 ns of clock uncertainty and a 5% derating, but
another change of tools could use it up. So the margin the flow aims for when it repairs hold has
been raised from 0.1 ns to 0.2 ns, which has not been through the flow yet.

![Two column charts. Area used: v1 6.7%, v2 11.1%, v3 60.6%, v3 with held writes 59.4%, v3 with USB 59.4%, v4 63.8%, v4 with new tools 63.2%. Worst setup slack: v3 2.1 ns, held writes 5.1 ns, v3 with USB 4.7 ns, v4 3.5 ns, v4 with new tools 2.9 ns.](images/flow-results.svg)

The first v3 run used 60.6% of the area, not the 44% that scaling v2 predicted: about 16,000
cells were buffers, and its slew, capacitance and antenna warnings all traced to one place.
Each bit of an instruction being written drove all 256 words of program memory, across the die.
The fix was in the RTL: each 32-word block keeps its own copy of a write for one clock before
it goes in, so a write bit drives only the 32 words beside it, and a read on that clock returns
the held word, so nothing outside can tell. A formal proof shows it reads like the plain
memory. The next run had no antenna violation, 2 slew warnings instead of 22, 5.1 ns of slack
instead of 2.1, and about 4,000 fewer cells.

Capacitance warnings remain (20 on the first v4 layout, at most 29% over the limit, and 8 on the
latest) on wires that must cross the die; timing is computed with the real loads and passes, and the precheck accepts them. v4's
CRC unit, `watch` count and settings, about 65 flip-flops an engine, took 7% more area and cut
the slack from 4.7 ns to 3.5 ns, since whether an instruction completes now depends on them.
About a third of the area is still free.

## 8. Using it

- **Assemble:** `python -m pemu.asm program.s`. A program's `.define`s can be replaced on the
  command line, which is how one source builds all four SPI modes.
- **Run in the emulator or the chip model:** `pemu.emu.Emu` for one engine,
  `pemu.chip.Chip` for the whole chip, with the same SPI bytes as the real one.
- **Drive the real chip:** `sw/pemu/host.py` builds every SPI transaction, and places programs
  in free blocks. `sw/board/pemu_board.py` does the same in MicroPython on the demo board's
  RP2350, and `python -m pemu.image program.s` turns a program into an image for it.
- **Protocol drivers on the host side:** `jtag.py` (IR and DR scans), `onewire.py` (ROM
  search, CRC), `swd.py` (DP and MEM-AP access), `usb.py` (the USB host's packets, CRCs and
  control transfers), `usb_dev.py` (the USB device's requests and reports), `can.py` (frames),
  `dali.py` (DALI commands, the random address search, and control gear's answers).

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
  bus model found three timing mistakes that would each have stopped a real network; in the
  USB device the host model found two, and in DALI the gear models and the chip commissioning
  its own gear found three (section 6.8).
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
  too little time between slots for a bus slow to rise. Coverage showed that no end-to-end test
  used fifteen of the top level's pin bits, so a swap of two pins there would have gone
  unnoticed.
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
- **A `watch` sees any edge.** CAN resynchronises only on recessive-to-dominant edges, so the
  CAN receiver needs a wider window to absorb the late ones. A watch for one kind of edge is the
  first thing a v5 would add.
- **Registers.** The CAN node and the USB device each need two engines. Receiving extended and
  remote CAN frames, rather than skipping them, would need about 30 more instructions, which do
  not fit beside the transmitter.
- **No call and return.** The PS/2 host repeats its receive and send loops.

Not done yet:

- CAN error counting, error-passive and bus-off, which the host could do from the flags.
- The USB device arms one packet at a time, so a report waiting on endpoint 1 holds up endpoint
  0 until the USB host polls for it. It has endpoints 0 and 1 only, does not check a token's
  PID check bits, and takes back a packet armed for an abandoned transfer only by restarting
  its engines.
- DALI with several controllers: the controller does not watch for a collision while it sends,
  and DALI-2's priorities are not done.
- An SRAM macro instead of flip-flop program memory.
- A run on the demo board, and a fast SPI for the board driver, which USB will need.

## Where things are

| Path | Contents |
| --- | --- |
| `src/` | RTL; the formal properties sit at the end of three of its files |
| `sw/pemu/` | instruction set, assembler, emulator, chip model, host side, protocol drivers |
| `sw/programs/` | the eighteen programs |
| `sw/tests/` | bus models and the software tests |
| `sw/board/` | the MicroPython driver for the demo board |
| `test/` | end-to-end tests, lockstep tests (`test/engine/`), the coverage and mutation checks |
| `formal/` | the formal proof runner |
| `docs/` | this write-up and its figures (`figures.py` draws them); `isa-notes.md` (every design decision, round by round), `verification.md` (every test and what it found), `info.md` (the datasheet) |
