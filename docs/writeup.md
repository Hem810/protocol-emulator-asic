# A protocol emulator ASIC, and how it was verified

An entry for the [Jane Street protocol emulator ASIC
competition](https://blog.janestreet.com/protocol-emulator-asic-competition/): a reprogrammable
chip for bit-level protocols, for IHP's 130 nm CMOS5L process through Tiny Tapeout, in 8x4
tiles.

## In short

- **The chip** is four small protocol engines that share 256 instructions of program memory and
  24 pins. A host loads and feeds them over SPI. An engine is in the spirit of the RP2040's PIO:
  a short program moves single bits between pins and shift registers with exact timing. What is
  different is that it can also finish a protocol's urgent work, following the other end's
  clock, checking the CRC and answering, without a processor beside it (section 1.1).
- **It is flexible.** The instruction set was designed by writing protocols against a software
  model, then frozen, and seven more protocols and modes were written with no new instruction.
  The hardest, a USB host, showed where it was weakest, so v4 added a timed wait for a change
  and a CRC unit, and nothing else. v4 was frozen in turn, and CAN, a USB device, DALI and
  Ethernet were written with no new instruction.
- **It runs twelve protocols**, in twenty programs and 1,085 instructions: UART, SPI in all four
  modes, I2C, JTAG, SWD, WS2812, 1-Wire, PS/2, CAN, DALI, and both of the competition's stretch
  goals: low-speed USB, as host and as device, and 10 Mbit/s Ethernet. Several run at once.
- **Ethernet was the one that needed hardware.** Its bits last four clocks, so the chip gained a
  small line decoder, a wider host link and CRC-32, for 3 points of the area (section 3).
- **Engines work together.** Each reads the pins as the others drive them, so two can share one
  protocol (the CAN node, the USB device) or test each other over the chip's own pins.
- **One chip can run a bus, record it and break it.** On its four engines sit an I2C controller,
  a device, a recorder that never touches the bus, and a fault injector that spoils one chosen
  bit. `make demo` shows it on the chip model (section 5).
- **It is verified in layers, each against something written independently of it:** bus models
  written from the standards, a golden model compared with the RTL on every clock, end-to-end
  tests on the RTL and the gate-level netlist, and three formal proofs. The tests reach every
  line and branch, and tests and proofs together catch all 373 faults put in on purpose.
  sigrok, an open-source logic analyser whose decoders were written by other people, reads the
  right data off the chip's pins for the eleven protocols it has a decoder for.
- **It passes the Tiny Tapeout flow:** precheck, timing at 50 MHz with 2.5 ns of setup slack at
  the slow corner, and all 38 end-to-end tests on the gate-level netlist, Ethernet's among them,
  in 70.9% of the area.
  [The layout opens in a 3D viewer](https://hem810.github.io/protocol-emulator-asic/).

Everything here can be rerun from the repository: `make demo`, `make test`, `make coverage`, `make formal`,
`make mutation`, `make sigrok`. Two longer documents hold the detail: `docs/isa-notes.md` on the
design, and `docs/verification.md` on the testing.

## Contents

1. The chip, and what is different from PIO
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

![Block diagram: pemu_host turns SPI into register accesses for pemu_cluster, which holds the chip registers, eight blocks of program memory, four engines, a line decoder and the shared pins.](images/chip.svg)

- **Engines.** Each has two 8-bit scratch registers (X and Y), an input and an output shift
  register (ISR and OSR), a CRC register, a four-byte FIFO each way to the host, and four
  sticky flags. A 16-bit clock divider makes a tick of 1 to 65,536 clocks. Every instruction
  takes one tick plus a delay of 0 to 7, so the program sets the timing exactly.
- **Program memory.** 256 instructions in eight blocks of 32. The host gives each block to an
  engine, and an engine runs only from its own blocks.
- **Pins.** An output is high if any engine drives it high; an open-drain pin is low if any
  engine pulls it low. Every engine reads the `uio` pins at the level the chip drives, so one
  engine sees another's output on the next clock.
- **Line decoder.** For lines too fast to follow with a program, a Manchester decoder can listen
  to `ui[3]`; programs then read its bit, strobe and carrier in place of `ui[0..2]`.
- **Host interface.** SPI mode 0. During the command byte the chip clocks out a summary: which
  engines have data, and which have raised a flag. The host can halt, load and start one engine
  while the others run, and can widen the link to four bits a clock. `docs/info.md` has the
  register map.

### 1.1 What is different from the RP2040's PIO

PIO is the obvious starting point, and v0 was a small copy of it. It is excellent at moving
bits, but it leans on the processor beside it whenever a protocol needs a decision within a few
bit times. [can2040](https://github.com/KevinOConnor/can2040), a CAN controller for the RP2040,
uses all four state machines of a PIO block, and leaves the bit stuffing and the CRC to an ARM
core, up to a quarter of it on a busy 1 Mbit/s bus.
[Pico-PIO-USB](https://github.com/sekigon-gonnoc/Pico-PIO-USB) computes its CRCs on the
processor too.

This chip has no processor beside it, only a host at the end of an SPI link, too far away to
answer in time. So those decisions moved into the engines:

| | One PIO block (RP2040) | This chip |
| --- | --- | --- |
| Engines and program memory | 4, sharing 32 instructions | 4, with 256 instructions between them |
| Waiting for a pin | for a level, with no time limit | for a level, giving up if a second pin moves first; or for a change, giving up after a set time (`watch`) |
| CRC | none (the RP2040's DMA has CRC-32 and CRC-16-CCITT, on the data it moves) | any CRC up to 16 bits, or CRC-32, fed by the bits as they are shifted |
| Branches on | X, Y, a pin, whether the OSR has bits left | X, Y, a pin, the next data bit, an empty FIFO, a `watch` that gave up, the CRC |
| Two engines driving one pin | the highest-numbered wins | the levels combine as wired logic, and every engine reads the result |

The gain shows in USB and CAN. The chip recovers the clock, checks the CRC and acknowledges a
packet, or refuses a damaged one, with the host doing nothing until later. The USB device
answers three bit times after a packet ends.

PIO keeps real advantages: 32-bit registers and FIFOs where these are 8-bit, several pins moved
at once, a fractional clock divider, automatic push and pull, DMA, and a 133 MHz clock. The
PIO facts are from chapter 3 and section 2.5.5.2 of the
[RP2040 datasheet](https://datasheets.raspberrypi.com/rp2040/rp2040-datasheet.pdf).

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
settings: clock divider, shift direction, open-drain pins, side pin, escape pin and address,
`watch` timeout, and the CRC polynomial and check value.

### 2.2 The method: software first, protocols decide

The instruction set was designed in software before any RTL. Each round wrote real protocols in
assembly, tested them in an emulator against a model of the other end, written from the standard
and not from the program, and noted what got in the way. The instruction set changed only for
problems that a program had hit, and the next protocols were written with it left alone. Every
feature is used by at least one program.

| Round | Written for it | What it found | What the next version added |
| --- | --- | --- | --- |
| v0, a PIO-like strawman | UART TX, SPI controller, I2C controller | the host had to reverse every byte sent MSB first; I2C took 10 instructions a bit; no branch on host data; 32 instructions were too few | v1: shift direction, open-drain pins, side-set, `jmp osr`, `mov`, 8-bit jump targets |
| v1 | UART RX, SPI target, I2C target | a target waits on one pin but must notice a second (CS, or a STOP); no compare; no way to report an error | v2: waits that give up (escape), `jmp empty`, `peek`, `jmp xney`, flags, 64 instructions |
| v2, frozen | SPI modes 1-3, JTAG, WS2812, 1-Wire, PS/2, SWD | nothing stopped a protocol; program memory ran out first (PS/2 takes 63 of 64) | v3: four engines and 256 instructions, the instructions unchanged |
| v3 | low-speed USB host | clock recovery took most of its 145 instructions, and it could not check a CRC before the handshake was due | v4: `watch`, `in timeout`, a CRC unit with `jmp crcok` |
| v4, frozen | CAN node, USB device, DALI | nothing stopped them; CAN and the USB device need two engines, having more state than four registers hold | nothing |
| v4, frozen | 10 Mbit/s Ethernet | a bit of four clocks is too short for a program to follow another station's clock, SPI is too slow to stream a frame, and its CRC has 32 bits | no instruction; a line decoder and a wider host link around the engines, and CRC-32 in their CRC unit |

Each round paid for itself. From v0 to v1 the I2C controller went from 10 instructions a bit to
4. From v1 to v2 the SPI target's top speed went from 2.3 to 4.2 MHz. From v3 to v4 the USB
host's receiver went from 86 instructions to 55, and from acknowledging damaged packets to
refusing them.

v4 added only what USB showed, in a general form. `watch` waits for a change, not a level, so
one receive loop serves both line states. The CRC unit takes its polynomial as a setting, so it
does any CRC of up to 16 bits in either bit order, and parity too. Seven programs use it.

### 2.3 Spending the area: v3

v2 used 11% of the area, and the protocols said what was short: program memory. The memory is
flip-flops, and its cost depends on how many engines can read it at once: 256 instructions take
about 12,500 generic gates (Yosys) with one read port, and 36,500 with four. A shared memory for
four engines would not fit. Eight blocks with one read port each cost the same as one port, and
every engine still fetches on every clock. The price, which has not mattered, is that a program
takes whole blocks.

## 3. Flexibility: protocols it was not designed for

This is the main question the competition asks. The answer is a record of protocols written
against an instruction set that was not changed for them.

| Protocol | Program | Instructions | Change to the instruction set |
| --- | --- | --- | --- |
| SPI modes 1-3, controller and target | the mode 0 programs, built with other `.define`s | 13 and 20 | none |
| JTAG probe | `jtag.s` | 21 | none |
| WS2812 LEDs | `ws2812.s` | 9 | none |
| 1-Wire controller, with ROM search | `onewire.s` | 32 (29 on v2) | none |
| PS/2 host, both ways | `ps2_host.s` | 57 (63 on v2) | none |
| SWD probe | `swd.s` | 23 | none |
| Low-speed USB host | `usb_host.s` | 127 (145 on v3) | none; it then showed what v4 should add |
| CAN node, on v4 | `can_tx.s` and `can_rx.s`, on two engines | 64 and 126 | none |
| Low-speed USB device, on v4 | `usb_dev_rx.s` and `usb_dev.s`, on two engines | 64 and 185 | none |
| DALI controller and control gear, on v4 | `dali.s` and `dali_gear.s` | 80 and 77 | none |
| 10 Mbit/s Ethernet station, on v4 | `eth_tx.s` and `eth_rx.s`, on two engines | 56 and 34 | none, but three additions to the hardware |
| I2C recorder, I2C fault injector, pulse timer, on v4 | `i2c_spy.s`, `i2c_fault.s`, `edges.s` (section 5) | 43, 42 and 23 | none |

Most of the work is done by general features: side-set for clocks, open-drain pins, `jmp osr` to
read control bits from the host, and waits that give up. Some protocols needed a trick:

- **Exact timing across a byte boundary (WS2812).** Every bit must be exactly 10 ticks, but
  fetching the next byte takes ticks. The eighth bit is the program's last instruction, so the
  pc wraps to `pull` with no jump, and the fetch fills the bit's low time.
- **A delay from a wait that cannot end (1-Wire).** The 514 us reset pulse is a `watch` on the
  pin the program is holding low. It cannot change, so the watch runs its full timeout.
- **Parity without XOR (PS/2 on v2).** Y counted the 1 bits down from 1, so its bit 0 ended up
  as the parity. On v4 the CRC unit does it, as a CRC of one bit.

### Low-speed USB, as a host

This was the hardest test: 1.5 Mbit/s with NRZI coding and bit stuffing, a receiver that must
follow the other end's clock, and a handshake due within 7.5 bit times (5 us), less than one
round trip over SPI. `usb_host.s` does the bit level, the handshake and the CRC check;
`sw/pemu/usb.py` builds the packets and runs control transfers. At 48 MHz a bit is 32 ticks.

To receive, `watch` waits for D+ to change in a window from 10 ticks before each expected bit
boundary to 10 after. A change is a 0 and restarts the bit timing from the tick that saw it; no
change is a 1; `in timeout` shifts in whichever it was. In the tests it copes with a device
clock 1.5% off and each transition up to 100 ns out (80 ns when the device's clock is fast).

![Timing diagram of D+ over three bits: a watch window of 10 ticks either side of each expected boundary. A change 3 ticks early gives a 0 and restarts the timing; no change gives a 1; a change 3 ticks late gives a 0.](images/usb-receive.svg)

At the end of the packet `jmp crcok` decides whether the queued ACK goes, so a damaged packet is
not acknowledged and the device sends it again. If the device is unplugged mid-packet, the
program gives up and raises a flag.

### CAN

A node is two programs on two engines sharing the bus pin, at 25 ticks a bit (1 Mbit/s at 50
MHz). `can_tx.s` stuffs and sends any frame, reads back each recessive bit to see whether it has
lost the arbitration, and checks the acknowledgement. `can_rx.s` follows the sender's clock with
a `watch` around each expected edge, drops the stuff bits, checks the CRC15, acknowledges good
frames and sends an error flag on bad ones. It skips extended and remote frames.

### Low-speed USB, as a device

This end is harder in one way: the device must decide its answer to every packet 2 to 6.5 bit
times after it ends. It acknowledges good data, answers a poll of its address with the packet
ready for that endpoint or a NAK, and says nothing to another device's packets or to a bad CRC.
It takes two engines and all eight blocks of program memory.

![Block diagram and timeline: engine 0 runs usb_dev_rx.s, which decodes the bus, checks the CRC16 and passes each bit to engine 1 on the pins PKT, STB and DBIT; engine 1 runs usb_dev.s, which checks the PID, address, endpoint and CRC5 and answers three bit times after the EOP, raising PKT while it sends.](images/usb-device.svg)

`usb_dev_rx.s` is the USB host's receiver again, passing each bit to the other engine on
internal pins. `usb_dev.s` follows those bits, checks the address and the CRC5 with its own CRC
unit, and answers. Against a USB host model written from the standard, the device enumerates,
sends keyboard reports, and copes with a host clock 0.5% off and transitions up to about 70 ns
out (the standard allows 25 ns).

### Adding a protocol: DALI, start to finish

DALI, the lighting bus of IEC 62386, came last, and was picked because it uses a line code
nothing else here does: Manchester, with an edge in the middle of every bit.

1. **The standard's numbers.** A half bit is 416.7 us, and a receiver must take 333.3 to 500 us;
   an answer starts 5.5 to 10.5 ms after the frame it answers. IEC 62386-101 is not free, so
   these come from vendor notes that quote its tables (`docs/isa-notes.md` says which).
2. **A model of the other end, before the program.** Models of control gear and of a controller,
   which decode by the receiver's table and hold the other side to the transmitter's, were first
   tried on each other.
3. **Fitting it to an engine.** At 16 ticks a half bit, one `watch` from 21 to 39 ticks after a
   middle edge sees only the next middle edge, and the level after it is the bit. No instruction
   was missing: the controller is 80 instructions, the gear 77.
4. **What got in the way.** Three timing mistakes, each found by a test (section 6.8), and two
   gaps in the tests, found by the mutation check.
5. **Every layer.** Both programs run in the emulator, in lockstep with the RTL and end to end
   through the pins. On the chip model, the controller also gives short addresses to the gear on
   the next engine and to two model gear beside it. 29 mutants were added, all caught.

It was written and tested in one working session (section 9), and the instruction set was not
touched.

### 10 Mbit/s Ethernet, and where programs stop

This is the competition's other stretch goal, and it is past what a program here can do alone. At
40 MHz a bit of 10BASE-T lasts four clocks, and a frame of 1,518 bytes is far too big for four-byte
FIFOs, so the host has to stream it. Three things were missing for that, and each went in as
something any program can use, not as an Ethernet block:

- **A line decoder.** To send, a program toggles a pin every two clocks. To receive, it would have
  to follow another station's clock as well. The decoder samples the line on both clock edges, eight
  times a bit, takes the edge in the middle of each bit, and corrects its own clock by an eighth of
  each edge's error.
- **A wide link.** Four bits per SCK, and a handshake that says whether each byte is real or
  has room. A byte takes 16 clocks and lasts 32 on the line, so four-byte FIFOs are enough.
- **CRC-32**, as a mode of the CRC unit.

The programs do the rest. `eth_tx.s` waits for 9.7 us of quiet, sends the frame and its end mark,
watches for another station while it sends, jams if there is one, and keeps the link alive with a
pulse every 15 ms. `eth_rx.s` finds the start of a frame, passes on its bytes and checks its CRC.
The host adds the preamble and the CRC to a frame it sends, since the CRC unit only sees bits
shifted in, and backs off after a collision.

Frames of 64 to 1,518 bytes go both ways, with only the standard's 9.6 us between them. The
standard has a receiver take edges up to 13.5 ns out of place ([UNH-IOL's test
suite](https://www.iol.unh.edu/sites/default/files/testsuites/ethernet/CL14_MAU/MAU_Test_Suite_v5.2.pdf),
test 14.2.2). With each edge moved at random by up to that much, and the clocks up to 200 ppm
apart, all of 300 frames arrived. If every edge is off by the full amount, early or late at
random, it holds to 12 ns.

All of it adds 93 flip-flops to 5,691, and takes the layout from 67.9% of the area to 70.9%. A count
of generic gates had suggested one point, not three.

## 4. The protocols

| Protocol | Role | Settings tested | Tested against |
| --- | --- | --- | --- |
| UART | transmit and receive | 115200 baud (300 baud up); a sender 4% slow to 2% fast | a line decoder; generated lines with glitches and bad stop bits |
| SPI | controller and target | modes 0-3; target up to 4.2 MHz at 50 MHz | a device model that checks setup and hold, and each other |
| I2C | controller and target | 100 and 400 kHz (controller), clock stretching, repeated START, the slowest rise times allowed | a memory model that checks bus timing, and each other |
| JTAG | probe | IR and DR scans of any length, daisy chains | TAP models of the IEEE 1149.1 state machine |
| WS2812 | driver | 1.2 us bits | an LED model that checks pulse widths |
| 1-Wire | controller | ROM search, CRC8 checked on the chip, a bus up to 8 us to rise | devices on a bus with a rise time, one with noise |
| PS/2 | host | both directions, parity, flow control | a keyboard model with line rise times |
| SWD | probe | line reset, DPIDR, MEM-AP reads and writes, WAIT, FAULT, parity errors | a debug port model |
| USB 1.1 low speed | host | enumeration, reports, NAKs, timeouts, clock and jitter tolerance, a device unplugged | a device model with its own decoder and CRCs |
| USB 1.1 low speed | device (two engines): a keyboard | enumeration, reports, NAKs, stalls, bad CRCs, stuffing errors, lost ACKs, resets, jitter | a host model that checks turnaround, timing, stuffing and CRCs |
| DALI (IEC 62386) | controller and control gear | 16- and 24-bit frames, answers across the reply window, half bits from 333 to 500 us, colliding answers, the random address search | gear and controller models that decode by the standard's tables |
| Ethernet, 10BASE-T | half-duplex station (two engines) | 64 to 1,518 bytes, collisions, back-to-back frames, damaged frames, link pulses, jitter, clocks 200 ppm apart, a slow host | a station model that checks every pulse, gap and FCS it hears; two chips talking |
| CAN 2.0 | node (two engines) | 1 Mbit/s and 125 kbit/s; sends all four kinds of frame, receives standard data frames; arbitration, a clock 1% off, bad CRCs, stuff errors | CAN nodes that arbitrate and signal errors, and each other |

Every program runs on the chip model, on the RTL in lockstep with the model, and end to end
through the chip's pins, on the gate-level netlist too.

## 5. What four engines make possible

- **Several protocols at once.** In one test the USB host enumerates a device while UART out and
  back and the LEDs run on the other three engines; in another, UART TX, UART RX, an SPI
  controller and WS2812 LEDs run on four clock dividers.
- **One protocol on two engines.** A CAN node is a transmitter and a receiver sharing one pin.
  The USB device is a pipeline: the receiver hands each decoded bit to a second engine on
  internal pins, and that engine raises the receiver's packet pin while it answers, which tells
  the receiver to leave the bus alone. An Ethernet station is a sender and a receiver.
- **The chip tests itself.** The I2C controller and target talk over the chip's own pins, with
  only pull-ups outside; so do the SPI controller and target, and the DALI controller and gear.
  With every block in use, two CAN transmitters and a receiver arbitrate on one pin, the lower
  ID winning each time. On a fabricated chip this checks the firmware with no other hardware.
- **Loading while running.** The host can halt, load and restart one engine while the others
  keep running, and the chip refuses a write into a running engine's blocks.

### Debugging a bus from inside

Three programs, written with v4 frozen, make the chip a tool for debugging buses:

- **`i2c_spy.s` records.** It writes down every START, STOP, byte and ACK on an I2C bus, and
  where a byte was cut short, and never drives a pin. It is tested at the specification's
  shortest times up to 1 MHz.
- **`i2c_fault.s` injects a fault.** It waits for an address, counts clocks, and spoils exactly
  one. It holds SDA low, so a 1 becomes a 0 or a missing ACK appears, or it holds SCL low.
- **`edges.s` times an unknown line.** The host works out the speed from the lengths, and loads
  the program that reads it.

They run beside the bus's own controller and device, in seven of the eight blocks, with nothing
outside but pull-ups. This is part of what `make demo` prints, on the chip model:

```
The same write, with bit 4 of its second data byte held low
  recorder     S 50w+ 20+ ef+ 55+ P
  controller   every byte acknowledged
  device       received 20 ef 55
  injector     done

A write to 33, which is not there
  recorder     S 33w- 01- P
  controller   saw a NACK

The same, with the ACK it is waiting for
  recorder     S 33w+ 01- P
```

The first case is the kind of fault that is hard to find. The byte sent was `ff`, every byte was
acknowledged, and the device has `ef`: I2C has no check on its data. The recorder shows what was on
the wires. The demo then loads the injector's engine twice more, while the other three
keep the bus going: `edges.s` finds that a serial line runs at 57,600 baud, and `uart_rx.s` reads it.

The recorder is checked against an onlooker written from the I2C rules, and sigrok reads the same
bytes off the pins. The limits: a line can be pulled low but not forced high, the host must take
two bytes of log for each byte on the bus, and none of this has met a real bus.

## 6. Verification

### 6.1 The idea: check everything against something written separately

| Layer | Checked against | Where |
| --- | --- | --- |
| Assembler, emulator, chip model | hand-written expectations, one behaviour per test | `sw/tests/` |
| Firmware, on one engine and on several | bus models written from the standards, and each other | `sw/tests/` |
| RTL: engines, memory, pins, registers | the chip model, at every clock | `test/engine/` |
| The whole chip, through its pins | an SPI host and the same bus models; also on the gate-level netlist | `test/test.py` |
| The signals on the chip's pins | sigrok's protocol decoders | `test/sigrok.py` |
| The FIFO, the program memory, the SPI interface | reference models, proved equal for every input | `formal/run.py` |
| How much of the RTL the tests reach | Verilator's line, branch, condition and toggle counts | `test/coverage.py` |
| All of the tests | deliberately broken RTL and firmware | `test/mutation.py` |

There are 587 software tests, 59 lockstep tests, 40 end-to-end tests, 20 sigrok checks, three
formal proofs and 373 mutants. The RTL tests pass on two simulators, Icarus Verilog and
Verilator. All of it uses open-source tools.

### 6.2 Bus models, and a second opinion

Each protocol has a model of what sits at the other end, written from the standard. The models
work from line levels and time, know nothing about the firmware, and check the rules as well as
the data: setup and hold, bus timing, turnaround gaps, and nobody driving a line the other end
drives. Each can misbehave on purpose (answer late, send a bad CRC, be unplugged), and
open-drain lines take time to rise, as a pull-up charging a cable does.

But the models and the firmware were written for the same project, so both could share one
misreading of a standard. [sigrok](https://sigrok.org) is a check on that: an open-source logic
analyser, with protocol decoders written by other people for use on real hardware. `make sigrok`
records the chip's pins during the end-to-end tests, hands each bus to sigrok, and compares all
it reports, errors included, with what the test sent. It agrees on all 20 recordings, which
cover every protocol but Ethernet, for which it has no decoder. For example, it names the USB
device's packets down to the keyboard report, reads the CAN frames with their acknowledgements,
and calls the DALI commands "Query Ballast" and "Query Level". It checks what the signals say,
not their timing margins, which stay the bus models' job.

### 6.3 The golden model and lockstep

The chip model (`sw/pemu/chip.py`) is the whole chip as the host sees it, clock by clock. The
lockstep tests run it beside the RTL with the same pin inputs and register accesses, and compare
at every tick each engine's registers, FIFO levels and flags, all the pins, and every value the
host reads.

Besides the firmware, they run 300 random programs with random settings, pin inputs and host
behaviour, including a careless host that writes to full FIFOs and reads from empty ones.
Another 30 sets of four random programs run on four engines at once, fighting over the same
pins. The run fails unless it has hit every instruction, both outcomes of every jump condition,
every stall, and every way a `wait` or `watch` can end, at least 50 times each.

### 6.4 End to end and gate level

`test/test.py` uses only the chip's pins. An SPI host, with a clock that does not line up with
the chip's, loads firmware and talks to device models on the pins. The same tests run on the
gate-level netlist from the Tiny Tapeout flow: in the last run 38 of 38 passed. (The two for bus
debugging, which is firmware only, were written after it.)

### 6.5 Formal proofs

Three modules are proved right for every input sequence, by k-induction with Yosys and Z3. Each
has, inside `ifdef FORMAL`, a reference model written from its description and assertions that
the two agree.

- **The FIFO** behaves as a four-entry queue, including writes when full and reads when empty.
- **The program memory** with held writes (section 7) reads exactly like the plain memory it
  replaced, given a read address that holds still for a clock after a write, which the cluster
  guarantees.
- **The SPI interface** makes each register access when, where and with the data its description
  says, for any transaction, on the narrow link and the wide one, including one cut short by CS or
  reset. Its proof found that a
  reset landing on the last SCK edge of a byte could still make an access, which a comment said
  could not happen.

### 6.6 Coverage

`make coverage` runs the lockstep and end-to-end tests under Verilator and joins what they reach.

| RTL | Lines | Branches | Condition terms | Toggles |
| --- | --- | --- | --- | --- |
| reached by the tests | 109 of 109 | 150 of 150 | 295 of 296 | 3,625 of 3,648 |

The 24 points missed cannot be reached (20 are toggles of bits that are always 0 in CRC-32's
constants); the script names them, says why, and fails if anything else is missed. The first
measurement found two gaps, now closed. No end-to-end test used fifteen of the top level's pin
bits, so three mutants that swap two pins there survived all of them. And no test had used a
clock divider above a few thousand, so its top bits never counted.

### 6.7 Testing the tests

`test/mutation.py` makes one small change at a time to the RTL or a firmware program and runs
the tests; a change that survives is a gap in the tests. There are 257 firmware mutants, 32 in
the host interface and the top level, and 82 in the engines and cluster, and all 371 are
caught. The 20 mutants in the modules with formal properties are also run against the proofs
alone, and all are caught; two of them no simulation test can see, which makes 373 in all.

### 6.8 What the verification found

Each of these was found by the process, not by reading code:

| Found by | What |
| --- | --- |
| bus models with a rise time | the PS/2 host read back a line it had just released, so its parity was wrong; the 1-Wire controller left too little time between slots for a bus slow to rise |
| a USB device model with jitter | the USB host, after a decoding error, sent its next packet while the device was still sending |
| a USB host model | in the USB device, an idle loop that could start decoding two bits late, and a report pushed before the answer it described, so a restart it prompted could cut off an ACK |
| a CAN node model | three timing mistakes, each of which would have stopped a real network: an idle wait longer than the gap between frames, resynchronising on late edges during arbitration, and a SOF a few ticks behind another node's |
| DALI gear models, and the chip commissioning its own gear | the controller could miss a start bit on a watch's first tick, or between two watches; the gear waited longer after a collision than a controller may before its next frame |
| an Ethernet station model with jitter | the first line decoder set its clock afresh at every edge, and lost frames with edges 8 ns out of place; and two bits close together came out as one strobe |
| a formal proof | the host interface could make a register access on the first clock of a reset |
| mutation | the USB device's receiver took an EOP straight after six 1s for the stuffed 0 that should come first, so it acknowledged a packet with a stuffing error |
| mutation | an instruction in `jtag.s` that did nothing, a USB driver that could ask again for ever, and twenty-two gaps in the tests, each now closed (`docs/verification.md` lists them) |
| the Tiny Tapeout flow | the write path to program memory, which fanned out to every word (section 7) |

### 6.9 What is not covered

- No FPGA run, and nothing has run on a demo board: the MicroPython driver (section 8) has only
  run against the chip model and a fake board.
- The formal proofs cover three modules, not the engine or the cluster, which are checked
  against the chip model in simulation.
- The chip synchronises its inputs, so a program sees them two clocks late. The emulator does
  not model that; programs at one or two clocks per tick have to allow for it.
- The bus models have rise times or jitter but are otherwise ideal: no ringing, and no noise but
  one 1-Wire bit flipped on purpose.
- Ethernet has met only models: no line driver, transformer or cable, and no real station. The I2C
  recorder and fault injector have met only clean edges; they have no filter for glitches.

## 7. Getting it through the flow

Every push runs the Tiny Tapeout flow: synthesis, place and route at 8x4 tiles with a 20 ns
clock, precheck, and the end-to-end tests on the gate-level netlist. Every version below passed
all of it, with no setup or hold violation.

| | v1 | v2 | v3 | v3, held writes | v3 + USB | v4 | v4, hold margin | v4 + Ethernet |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Engines, program memory | 1, 32 | 1, 64 | 4, 256 | 4, 256 | 4, 256 | 4, 256 | 4, 256 | 4, 256 |
| Worst setup slack, slow corner | | | 2.1 ns | 5.1 ns | 4.7 ns | 3.5 ns | 2.7 ns | 2.5 ns |
| Gate-level end-to-end tests | 12/12 | 16/16 | 28/28 | 28/28 | 29/29 | 31/31 | 33/33 | 38/38 |
| Standard cells | | 9,898 | 46,061 | 41,973 | 41,982 | 48,531 | 48,897 | 52,583 |
| Utilisation | 6.7% | 11.1% | 60.6% | 59.4% | 59.4% | 63.8% | 67.9% | 70.9% |

![Two column charts. Area used: v1 6.7%, v2 11.1%, v3 60.6%, v3 with held writes 59.4%, v3 with USB 59.4%, v4 63.8%, v4 with the hold margin 67.9%, v4 with Ethernet 70.9%. Worst setup slack: v3 2.1 ns, held writes 5.1 ns, v3 with USB 4.7 ns, v4 3.5 ns, v4 with the hold margin 2.7 ns, v4 with Ethernet 2.5 ns.](images/flow-results.svg)

**Held writes.** The first v3 run used 60.6% of the area, not the 44% that scaling v2 predicted.
About 16,000 cells were buffers, and its warnings traced to one place: each bit of an
instruction being written drove all 256 words of program memory, across the die. Now each
32-word block keeps its own copy of a write for one clock before it goes in, and a read on that
clock returns the held word, so nothing outside can tell; a formal proof shows it. The next run
had 5.1 ns of slack instead of 2.1, 2 slew warnings instead of 22, and about 4,000 fewer cells.

**The hold margin.** The first two v4 columns are the same RTL. In between, Tiny Tapeout moved its flow
to newer tools, and the same Verilog came out as a different layout, whose worst hold slack had
fallen from 0.10 ns to 0.003 ns. That is a pass, but another change of tools could use it up,
and a hold violation cannot be cured with a slower clock. So the margin the flow aims for was
raised from 0.1 ns to 0.2 ns. That gave 0.157 ns of hold slack, for 4.7 points more of the area
and 0.25 ns of setup slack.

**Ethernet.** Its decoder samples the line on both edges of the clock, which no run had tried. In
the finished netlist the two flip-flops share one input buffer and sit equally deep in the clock
tree, but for one inverter. In simulation, moving the falling-edge sample by 1.25 ns, twice the
clock's skew, lost one frame of 1,800; a clock that is high for a third of its period lost two of
1,200.

Warnings remain, 13 for capacitance and 31 for slew. Timing is computed with the real loads and
passes, and the precheck accepts them. 29% of the area is still free.

## 8. Using it

- **Assemble:** `python -m pemu.asm program.s`. A program's `.define`s can be replaced on the
  command line, which is how one source builds all four SPI modes.
- **Run in the emulator or the chip model:** `pemu.emu.Emu` for one engine, `pemu.chip.Chip` for
  the whole chip, with the same SPI bytes as the real one.
- **Drive the real chip:** `sw/pemu/host.py` builds every SPI transaction and places programs in
  free blocks. `sw/board/pemu_board.py` does the same in MicroPython on the demo board.
- **Protocol drivers for the host** are in `sw/pemu/`: `jtag.py`, `onewire.py`, `swd.py`,
  `usb.py`, `usb_dev.py`, `can.py`, `dali.py` and `eth.py`; `debug.py` is for the bus debugging
  programs.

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

- **Wrong expectations in its own tests,** such as toggle counts, flag sequences and program
  sizes. Each was found by running the test and working out which side was wrong.
- **Timing slips in hand-timed firmware.** In the USB host, two paths were a tick off, found by
  checking the program tick by tick against its comments. The bus models found three timing
  mistakes in CAN, two in the USB device and three in DALI (section 6.8).
- **Misremembered facts.** Two of four CRC5 values it recalled from a USB white paper were
  wrong. Token bytes from real bus captures, and a second CRC written a different way, settled
  which were right.
- **A claim in a comment that was not true.** The formal proof of the host interface showed that
  a register access could happen during reset (section 6.5).
- **Tests weaker than they looked.** Mutation testing found bus models that were too lenient,
  and cases no test reached; coverage found pins no end-to-end test used (sections 6.6 to 6.8).
- **A wrong conclusion.** This document said that 10 Mbit/s Ethernet could not fit, on the
  assumption that the chip had to store a frame. When the author asked for a full build all the
  same, the assumption did not hold (section 3).
- **Stale statements.** After v4 its documents and a test comment still said the USB host took
  five blocks of program memory, a v3 figure; it is four. The test now checks the real number.
- **Tool surprises.** Yosys turned the first version of the held-write memory into a transparent
  read port, which put the memory read on the fetch path. Synthesis showed it, and the design
  was changed.

One risk remained: Claude wrote the bus models as well as the firmware, so both could rest on the
same wrong idea of a protocol. That is why the signals were also checked with sigrok's decoders,
which it did not write (section 6.2).

Each document records what was tried and what was found, including things that did not work.
For example, LibreLane's post-routing repair was tried and dropped. A reader can rerun every
claim, and every number here comes from a test run, a proof or a flow report.

## 10. Limitations and next steps

What still limits the programs:

- **One timeout per program.** Every `watch` in a program waits at most the same number of
  ticks; a longer wait has to loop.
- **A `watch` sees any edge.** CAN resynchronises only on recessive-to-dominant edges, so its
  receiver needs a wider window. A watch for one kind of edge is the first thing a v5 would add.
- **Registers.** The CAN node and the USB device each need two engines. Receiving extended and
  remote CAN frames, rather than skipping them, would not fit beside the transmitter.
- **No call and return.** The PS/2 host repeats its receive and send loops.

What limits Ethernet:

- **The host has to keep up,** moving a byte every 800 ns while a frame lasts. The MicroPython
  driver cannot, and a driver that can is not written.
- **It takes the whole chip's clock.** Ethernet needs 40 MHz and USB 48, so the two cannot run
  together. The wide link also takes seven pins from programs.
- **One line, at one speed.** The decoder does Manchester code at four clocks a bit, and nothing
  else.
- **Half duplex only,** and with every edge off by the full 13.5 ns the receiver loses frames.

Not done yet:

- CAN error counting, error-passive and bus-off, which the host could do from the flags.
- The USB device arms one packet at a time, has endpoints 0 and 1 only, and does not check a
  token's PID check bits.
- DALI with several controllers: the controller does not watch for a collision while it sends.
- An SRAM macro instead of flip-flop program memory.
- A run on the demo board, and a fast SPI for the board driver, which USB and Ethernet will need.

## Where things are

| Path | Contents |
| --- | --- |
| `src/` | RTL; the formal properties sit at the end of three of its files |
| `sw/pemu/` | instruction set, assembler, emulator, chip model, host side, protocol drivers |
| `sw/programs/` | the 23 programs |
| `sw/demo.py` | four engines debugging a bus (`make demo`) |
| `sw/tests/` | bus models and the software tests |
| `sw/board/` | the MicroPython driver for the demo board |
| `test/` | end-to-end tests, lockstep tests (`test/engine/`), the sigrok, coverage and mutation checks |
| `formal/` | the formal proof runner |
| `docs/` | this write-up and its figures (`figures.py` draws them); `isa-notes.md` (every design decision, round by round), `verification.md` (every test and what it found), `info.md` (the datasheet) |
