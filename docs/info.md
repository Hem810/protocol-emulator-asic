## How it works

This is a protocol emulator: a small programmable engine for bit-level protocols such as UART,
SPI and I2C. The protocol is firmware rather than fixed logic, so the chip can be taught a new
protocol after it is made.

The engine runs a program of up to 64 instructions, each 16 bits. The instruction set is built
for pin work:

- shift a bit out to a pin or in from a pin, LSB or MSB first
- wait for a pin, and give up the wait if a second pin changes
- count down a loop, branch on a pin, on the next data bit, or on two registers differing
- drive one chosen pin (usually the clock) as a side effect of any other instruction
- treat chosen pins as open drain, for buses such as I2C
- raise one of four flags to tell the host that something happened

Every instruction takes a known number of ticks, and a tick is a programmable number of clocks
(1 to 65536), so the timing of a program is exact.

The host loads the program over SPI and exchanges bytes with it through two 4-byte FIFOs: one
from the host to the program, one back.

The repository has the assembler, a tick-accurate emulator and tested firmware (`sw/`): a UART
transmitter and receiver, an SPI controller and target in all four modes, an I2C controller
and target, a JTAG controller, a WS2812 LED driver, a 1-Wire controller, a PS/2 host and an
SWD debug probe. The
RTL is checked against the emulator tick by tick (`docs/verification.md`).

### Pins

| Pin | Use |
| --- | --- |
| `ui[0..4]` | Program inputs 0-4 |
| `ui[5]` | Host SPI CS, active low (also program input 5) |
| `ui[6]` | Host SPI SCK (also program input 6) |
| `ui[7]` | Host SPI MOSI (also program input 7) |
| `uo[0..6]` | Program outputs 0-6 |
| `uo[7]` | Host SPI MISO |
| `uio[0..7]` | Program inputs and outputs 8-15 |

All outputs are low and all `uio` pins are inputs until a program runs. Every input is
synchronised, so a program sees its inputs two clocks late.

### Host interface

SPI mode 0, MSB first, with SCK no faster than one eighth of the chip's clock. A transaction is
one command byte and then data bytes, with CS low throughout.

- Command: bit 7 is 1 to read and 0 to write; bits 3:0 are the register.
- After each data byte the register number goes up by one until it reaches `PROG_DATA`.
  `PROG_DATA` and above stay put, so they take a stream of bytes.
- While the command byte is sent, the chip returns `STATUS`.

| Register | Name | Contents |
| --- | --- | --- |
| 0 | `CTRL` | Bit 0: run. Bit 1 (write only): empty both FIFOs and clear the flags |
| 1 | `STATUS` | Read only. Bit 7: run. Bits 6:4: bytes waiting to be read. Bit 3: a flag is set. Bits 2:0: bytes the program has not taken yet |
| 2, 3 | `CLKDIV` | Clocks per tick, minus one; low byte first |
| 4 | `PINCFG` | Bit 4: shift MSB first. Bits 3:0: side pin |
| 5 | `OPENDRAIN` | Bit n: `uio[n]` is open drain |
| 6 | `ESC_PIN` | Bits 3:0: the pin that lets a wait give up |
| 7 | `ESC_ADDR` | Where such a wait jumps to |
| 8 | `LAST` | Address of the program's last instruction |
| 9 | `PROG_ADDR` | Where the next instruction is written |
| 10 | `PROG_DATA` | Write only. Instructions, high byte then low byte |
| 11 | `FIFO` | Write: a byte for the program. Read: a byte from the program |
| 12 | `FLAGS` | Bits 3:0: the flags the program has raised. Writing 1 to a bit clears it |
| 15 | `ID` | Read only: `0x50` |

Registers 2 to 10 can only be written while run is 0. A write to a full FIFO is dropped and a
read from an empty one returns 0, so read `STATUS` first.

## How to test

Set the clock to 50 MHz and reset the chip. Hold `ui[5]` high when the host is not talking.

1. Check the link: send `0x8F 0x00`. The second byte back is `0x50`.
2. Stop the engine, empty the FIFOs and clear the flags: send `0x00 0x02`.
3. Load a program: send `0x02`, the eight settings bytes (`CLKDIV` low and high, `PINCFG`,
   `OPENDRAIN`, `ESC_PIN`, `ESC_ADDR`, `LAST`, then `0x00` for `PROG_ADDR`), then the
   instructions, high byte first. `host.load()` in `sw/pemu/host.py` builds exactly these
   bytes from an assembled program.
4. Start it: send `0x00 0x01`.
5. Send bytes to the program with `0x0B` followed by the bytes, and read its replies with
   `0x8B` followed by one zero byte for each byte wanted.

With `sw/programs/uart_tx.s` loaded, every byte written to the FIFO comes out of `uo[4]` at
115200 baud, 8N1. With `sw/programs/uart_rx.s`, bytes sent into `ui[3]` at the same rate can
be read back from the FIFO.

## External hardware

None for the UART programs. SPI and I2C devices connect to the bidirectional Pmod
(`uio[0..3]`, in the Tiny Tapeout pinout for each). I2C needs pull-ups on `uio[2]` and
`uio[3]`, and an SPI device wants a pull-up on its CS (`uio[0]`). JTAG uses the same four
pins as SPI: TMS on `uio[0]` (with a pull-up), TDI on `uio[1]`, TDO on `uio[2]` and TCK on
`uio[3]`.

- WS2812 LEDs take their data from `uo[0]`. LEDs run from 5 V want a level shifter on it.
- 1-Wire: the bus on `uio[0]`, with a 4.7k pull-up to 3.3 V.
- PS/2: CLK on `uio[0]` and DATA on `uio[1]`. The device runs at 5 V with open-drain lines, so
  fit a level shifter with the pull-ups on the device side.
- SWD: SWCLK on `uio[0]`, SWDIO on `uio[1]`, for a target at 3.3 V.
