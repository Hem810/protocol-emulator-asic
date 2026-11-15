# Instruction set notes: from v0 to v1

The instruction set is being designed by writing real protocols against the emulator and fixing
what gets in the way. v0 was a small PIO-like strawman. UART, SPI and I2C were written for it,
the problems were listed, and v1 (`sw/pemu/isa.py`) is the answer to that list.

Every v1 feature is used by at least one of the three programs. Ideas that no program needed
were left out, and are listed below with the reason.

## Before and after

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

## What changed, and why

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

## Left out, and why

- **Call and return.** Proposed for v0 because the I2C clock pulse could not be shared. With
  side-set the pulse is 3 instructions, so sharing it would save nothing.
- **`jmp` on TX FIFO empty.** Proposed for SPI framing. A length byte from the host does the job
  without a race between the host filling the FIFO and the engine draining it.
- **Automatic pull and push.** Would remove the loop `jmp` and take SPI from 4 ticks per bit to
  2. It needs shift counters and thresholds; worth revisiting if a faster protocol needs it.

## What v1 costs

- **Delays are 0-7, not 0-31.** The side-set field took two of the five bits. No program needed
  more: `clkdiv` sets the scale, and the I2C program moved from 0.5 us ticks to 1 us ticks.
- **`jmp` has no delay and no side-set.** Its five bits hold the condition. A loop still spends
  one tick on its `jmp`.
- **One side pin per program.**

## Still open

- Program memory depth, and whether it is built from flip-flops or an SRAM macro. The RTL
  uses 32 instructions of flip-flops. A rough Yosys estimate of the core (engine, FIFOs and
  program memory, in generic gates) at each depth:

  | Instructions | Cells |
  | --- | --- |
  | 32 | 2,800 |
  | 64 | 4,200 |
  | 128 | 7,800 |
  | 256 | 14,700 |

  The whole chip at 32 instructions is about 3,100 cells, against a budget of roughly 32,000
  for 8x4 tiles. Flip-flop memory dominates as it grows: 256 instructions would take nearly
  half the chip, which is the case for an SRAM macro.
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

## Things the RTL must match

`test/engine` checks all of these by running the RTL in lockstep with the emulator.


- Within a tick, pins are read before anything is written. `in SDA side low` samples the level
  from before the clock falls.
- A side-set takes effect on the first tick of its instruction, even if the instruction stalls.
- Reading a `uio` pin that the engine is driving returns the driven level, not the pad.
- `jmp xdec` and `jmp ydec` decrement even when the jump is not taken, so the register reads
  `0xFF` after a loop.
