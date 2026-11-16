# Instruction set notes: from v0 to v2

The instruction set is being designed by writing real protocols against the emulator and fixing
what gets in the way. Each round leaves the instruction set alone while the programs are
written, so the gaps show, and then fixes what was found:

- **v0** was a small PIO-like strawman. A UART transmitter, an SPI controller and an I2C
  controller were written for it.
- **v1** answered what those three found. A UART receiver, an SPI target and an I2C target
  were then written for v1.
- **v2** (`sw/pemu/isa.py`) answers what those found.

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

## Still open

- Program memory depth, and whether it is built from flip-flops or an SRAM macro. The RTL
  uses 64 instructions of flip-flops. A rough Yosys estimate of the v2 core (engine, FIFOs and
  program memory, in generic gates) at each depth:

  | Instructions | Cells |
  | --- | --- |
  | 32 | 3,000 |
  | 64 | 4,300 |
  | 128 | 7,600 |

  The whole chip at 64 instructions is about 4,900 cells, against a budget of roughly 32,000
  for 8x4 tiles. Flip-flop memory dominates as it grows, which is the case for an SRAM macro
  beyond this.
- What to spend the spare area on: more program memory, more engines, or helper units.
- Opcode 7 and most of the `misc` sub-opcodes are free. Candidates: CRC and clock-recovery
  helpers for USB and Ethernet.
- Several engines sharing one program memory, so protocols can run at the same time.

## Settled while writing the RTL

- **`clkdiv` is 16 bits** (1-65536 clocks per tick), which reaches 300 baud at 50 MHz.
- **The program length is a setting.** The pc wraps to 0 after the last instruction, so the
  engine needs that address.
- **The program memory has a synchronous read**, like an SRAM macro. The engine fetches the
  next instruction as the current one completes, so a macro can replace the flip-flops later.
- **Pin inputs are synchronised outside the engine.** The engine matches the emulator exactly;
  the top level adds two clocks of input delay that the emulator does not model.
- **The host interface is an SPI target** on `ui[5..7]` and `uo[7]` (`src/pemu_host.v`, described
  in `docs/info.md`). Output 7 is therefore not available to programs, and the assembler
  rejects it.
- **The flags live beside the FIFOs**, not in the engine. A flag that the program sets on the
  same clock the host clears it stays set.

## Things the RTL must match

`test/engine` checks all of these by running the RTL in lockstep with the emulator.


- Within a tick, pins are read before anything is written. `in SDA side low` samples the level
  from before the clock falls.
- A side-set takes effect on the first tick of its instruction, even if the instruction stalls.
- Reading a `uio` pin that the engine is driving returns the driven level, not the pad.
- `jmp xdec` and `jmp ydec` decrement even when the jump is not taken, so the register reads
  `0xFF` after a loop.
- A `wait` whose pin is at its level completes, even if the escape pin is at its level too.
  A `wait` that escapes skips its delay.
