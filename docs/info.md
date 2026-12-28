## How it works

This is a protocol emulator: four small programmable engines for bit-level protocols such as
UART, SPI and I2C. The protocols are firmware rather than fixed logic, so the chip can be taught
a new protocol after it is made, and it can run up to four protocols at once.

The engines share 256 instructions of program memory, each instruction 16 bits. The memory is
eight blocks of 32 instructions, and the host gives each block to one engine, so one engine can
have a program of up to 256 instructions, or four engines up to 64 each. The instruction set is
built for pin work:

- shift a bit out to a pin or in from a pin, LSB or MSB first
- wait for a pin, and give up the wait if a second pin changes
- count down a loop, branch on a pin, on the next data bit, or on two registers differing
- drive one chosen pin (usually the clock) as a side effect of any other instruction
- treat chosen pins as open drain, for buses such as I2C
- raise one of four flags to tell the host that something happened
- wait a set number of ticks for a pin to change, and shift in whether it did: clock
  recovery for self-clocked lines such as USB
- run a CRC of up to 16 bits with any polynomial, or CRC-32, over the bits shifted in, and
  branch on whether it checks out

Every instruction takes a known number of ticks, and a tick is a programmable number of clocks
(1 to 65536) for each engine, so the timing of a program is exact. Engines started together
count their ticks from the same clock.

The host loads the programs over SPI and exchanges bytes with each engine through its own two
4-byte FIFOs: one from the host to the program, one back. For protocols faster than SPI can
feed, the host can switch the link to four bits per clock.

A bit of 10 Mbit/s Ethernet lasts four clocks, too few for a program to follow another station's
clock. For that the chip has a Manchester decoder on `ui[3]`; while it is on, programs read the
bits it finds in place of `ui[0..2]`.

The engines share the pins. An output is high if any engine drives it high, and an open-drain
pin is low if any engine pulls it low. Every engine reads the pins as the chip drives them, so
two engines can talk to each other through the pins: an I2C controller on one engine and an I2C
target on another share SCL and SDA, with only pull-ups outside.

The repository has the assembler, a tick-accurate emulator, a model of the whole chip and
tested firmware (`sw/`): a UART transmitter and receiver, an SPI controller and target in all
four modes, an I2C controller and target, a JTAG controller, a WS2812 LED driver, a 1-Wire
controller, a PS/2 host, an SWD debug probe, a low-speed USB host and device, a CAN node, a DALI
controller and control gear, and a 10 Mbit/s Ethernet station (a transmitter and a receiver on
two engines). There are also three programs for debugging a bus: an I2C recorder, an I2C fault
injector and a timer for unknown lines. The RTL is checked against the chip model clock
by clock (`docs/verification.md`).

### Pins

| Pin | Use |
| --- | --- |
| `ui[0..2]` | Program inputs 0-2; on the wide link, bits 0-2 of the host's data |
| `ui[3]` | Program input 3, and the Manchester decoder's line |
| `ui[4]` | Program input 4 |
| `ui[5]` | Host SPI CS, active low (also program input 5) |
| `ui[6]` | Host SPI SCK (also program input 6) |
| `ui[7]` | Host SPI MOSI (also program input 7); on the wide link, bit 3 of the host's data |
| `uo[0..2]` | Program outputs 0-2 |
| `uo[3]` | Program output 3; on the wide link, ready |
| `uo[4..6]` | Program outputs 4-6; on the wide link, bits 0-2 of the chip's data |
| `uo[7]` | Host SPI MISO; on the wide link, bit 3 of the chip's data |
| `uio[0..7]` | Program inputs and outputs 8-15 |

All outputs are low and all `uio` pins are inputs until a program runs, and a halted engine
lets go of its pins. Every input pad is synchronised, so a program sees its inputs two clocks
late; it sees what another engine drives on the next clock.

### Host interface

SPI mode 0, MSB first, with SCK no faster than one eighth of the chip's clock. A transaction is
one command byte and then data bytes, with CS low throughout.

- Command: bit 7 is 1 to read and 0 to write; bits 6:5 are the engine; bits 4:0 are the
  register.
- After each data byte the register number goes up by one, except `FIFO` and the registers
  from `PROG_DATA` up, which stay put so that they take a stream of bytes.
- While the command byte is sent, the chip returns `SUMMARY`: bit n is set if engine n has
  bytes for the host, bit 4 + n if engine n has raised a flag.

Registers 0 to 15 belong to the engine named in the command byte:

| Register | Name | Contents |
| --- | --- | --- |
| 0 | `STATUS` | Read only. Bit 7: running. Bits 6:4: bytes waiting to be read. Bit 3: a flag is set. Bits 2:0: bytes the program has not taken yet |
| 1 | `FIFO` | Write: a byte for the program. Read: a byte from the program |
| 2 | `FLAGS` | Bits 3:0: the flags the program has raised. Writing 1 to a bit clears it |
| 3, 4 | `CLKDIV` | Clocks per tick, minus one; low byte first |
| 5 | `PINCFG` | Bit 5: the CRC is CRC-32, and `CRC_POLY` and `CRC_CHECK` are ignored. Bit 4: shift MSB first. Bits 3:0: side pin |
| 6 | `OPENDRAIN` | Bit n: `uio[n]` is open drain |
| 7 | `ESC_PIN` | Bits 3:0: the pin that lets a wait give up |
| 8 | `ESC_ADDR` | Where such a wait jumps to |
| 9 | `START` | Address of the program's first instruction; the program counter wraps back to it |
| 10 | `LAST` | Address of the program's last instruction |
| 11, 12 | `CRC_POLY` | The CRC polynomial, reflected and right-aligned (USB CRC16: `0xA001`); low byte first |
| 13, 14 | `CRC_CHECK` | What a good CRC leaves in the register (USB CRC16: `0xB001`); low byte first |
| 15 | `TIMEOUT` | Ticks a `watch` waits for a change, 1 to 255; 0 means 256 |

Registers 16 to 31 belong to the chip, whatever the engine bits say:

| Register | Name | Contents |
| --- | --- | --- |
| 16 | `CTRL` | Write: bits 7:4 pick engines, bits 3:0 are their new run bits; engines not picked carry on. Read: the run bits |
| 17 | `CLEAR` | Write only. Bit n: empty engine n's FIFOs and clear its flags |
| 18, 19 | `BLOCKS` | The engine that owns each block of program memory, two bits per block, block 0 in bits 1:0 of register 18 |
| 20 | `PROG_ADDR` | Where the next instruction is written |
| 21 | `PROG_DATA` | Write only. Instructions, high byte then low byte |
| 22 | `LINK` | Bit 0: the wide link, from the next transaction on |
| 23 | `DECODE` | Bit 0: the Manchester decoder is on |
| 31 | `ID` | Read only: `0x53` |

An engine's settings (registers 3 to 15) can only be written while it is halted, and an
instruction is only written into a block whose engine is halted, so one engine can be loaded
while the others run. An engine runs only from its own blocks; the host keeps track of which
blocks are in use (`host.Layout` in `sw/pemu/host.py`). A write to a full FIFO is dropped and a
read from an empty one returns 0, so read `STATUS` first.

### Wide link

With `LINK` bit 0 set, the command byte still goes one bit at a time, and then each SCK carries
four bits of a data byte, the high half first: into the chip on `ui[7]`, `ui[2]`, `ui[1]`, `ui[0]`
and out of it on `uo[7..4]`. SCK keeps its limit of an eighth of the chip's clock, so a byte takes
16 clocks.

`uo[3]` is a handshake for `FIFO`, so that the host can stream in one transaction without reading
`STATUS`. Sample it just before the first SCK edge of each byte. In a read, 1 means that the byte
about to come is real; 0 means that the FIFO was empty, and nothing is taken from it. In a write,
1 means that there is room for the byte. Programs cannot use `uo[3..6]` while the link is wide.

## How to test

Set the clock to 50 MHz and reset the chip. Hold `ui[5]` high when the host is not talking.
After a reset every block belongs to engine 0, so one program can be loaded at address 0
without touching `BLOCKS`.

1. Check the link: send `0x9F 0x00`. The second byte back is `0x53`.
2. Halt engine 0: send `0x10 0x10`. Empty its FIFOs and clear its flags: send `0x11 0x01`.
3. Load a program: send `0x14 0x00` (`PROG_ADDR` 0) followed by the instructions, high byte
   first. Then send `0x03` and the thirteen settings bytes (`CLKDIV` low and high, `PINCFG`,
   `OPENDRAIN`, `ESC_PIN`, `ESC_ADDR`, `START` 0, `LAST`, `CRC_POLY` low and high,
   `CRC_CHECK` low and high, `TIMEOUT`). `host.load()` in `sw/pemu/host.py`
   builds exactly these bytes from an assembled program, and `host.Layout().load()` adds the
   halt, the clear and the blocks for any engine.
4. Start it: send `0x10 0x11`.
5. Send bytes to the program with `0x01` followed by the bytes, and read its replies with
   `0x81` followed by one zero byte for each byte wanted. For engine n, add `n << 5` to these
   command bytes.

On the demo board, `sw/board/pemu_board.py` does all of this from MicroPython (see the README
beside it). With `sw/programs/uart_tx.s` loaded, every byte written to the FIFO comes out of `uo[4]` at
115200 baud, 8N1. With `sw/programs/uart_rx.s` on another engine and `uo[4]` wired to `ui[3]`,
the same bytes can be read back from that engine's FIFO.

To see what happens on an I2C bus, load `sw/programs/i2c_spy.s` with the bus on `uio[2]` (SCL) and
`uio[3]` (SDA), read its bytes, and give them to `I2cLog` in `sw/pemu/debug.py`. It never drives a
pin. `sw/programs/i2c_fault.s`, on another engine, spoils one chosen bit: `force_low()` and
`stretch()` in the same file build the three bytes it wants. The bus can be outside the chip, or
between the I2C controller and target on the other two engines; `make demo` shows that.

## External hardware

None for the UART programs. SPI and I2C devices connect to the bidirectional Pmod
(`uio[0..3]`, in the Tiny Tapeout pinout for each). I2C needs pull-ups on `uio[2]` and
`uio[3]`, and an SPI device wants a pull-up on its CS (`uio[0]`). With the I2C controller and
target, or the SPI controller and target, on two engines, the chip talks to itself on those
pins; I2C still needs the pull-ups. JTAG uses the same four pins as SPI: TMS on `uio[0]` (with
a pull-up), TDI on `uio[1]`, TDO on `uio[2]` and TCK on `uio[3]`.

- WS2812 LEDs take their data from `uo[0]`. LEDs run from 5 V want a level shifter on it.
- 1-Wire: the bus on `uio[0]`, with a 4.7k pull-up to 3.3 V.
- PS/2: CLK on `uio[0]` and DATA on `uio[1]`. The device runs at 5 V with open-drain lines, so
  fit a level shifter with the pull-ups on the device side.
- SWD: SWCLK on `uio[0]`, SWDIO on `uio[1]`, for a target at 3.3 V.
- Low-speed USB: D+ on `uio[0]` and D- on `uio[1]`, each through a 27 ohm resistor, with 15k
  pull-downs on both; the device brings its own pull-up. Run the chip at 48 MHz. USB pads are
  3.3 V; a USB socket's 5 V only powers the device.
- Low-speed USB device (`usb_dev_rx.s` and `usb_dev.s` on two engines): D+ on `uio[0]` and D-
  on `uio[1]`, each through a 27 ohm resistor, with a 1.5k pull-up on D- to 3.3 V; the host
  brings the pull-downs. `uio[2..5]` carry signals between the two engines and must be left
  unconnected. Run the chip at 48 MHz; the two programs fill all of program memory.
- DALI: the bus needs a DALI transceiver (it runs at about 16 V); give the chip its transmit
  input on `uio[0]` (open drain: pulled low to pull the bus low) and its receive output on
  `uio[0]` too, or on an input with `-D RX=ui0`. Without one, `uio[0]` with a pull-up is a
  logic-level bus, and the controller (`dali.s`) and gear (`dali_gear.s`) on two engines talk
  there. 1200 bit/s at 50 MHz.
- CAN: a 3.3 V transceiver, its TXD on `uio[0]` (open drain, with a pull-up) and its RXD on an
  input (`-D RX=ui0` for both programs). Both CAN programs drive the same TX pin; the
  transmitter raises `uio[1]` while it sends, which the receiver reads. Without a transceiver,
  `uio[0]` with a pull-up is the bus itself, and two transmitters and a receiver on one chip
  arbitrate there. 1 Mbit/s at 50 MHz; `clkdiv` 16 gives 125 kbit/s.

- 10 Mbit/s Ethernet, 10BASE-T (`eth_tx.s` and `eth_rx.s` on two engines): a differential line
  driver with its input on `uo[0]` and its enable on `uo[1]`, a differential receiver with its
  output on `ui[3]`, and a 10BASE-T transformer between them and the cable. This has only been
  simulated: no such circuit has been built. Run the chip at 40 MHz, within
  100 ppm. The decoder samples on both edges of the clock, so an even duty cycle is best, which the
  demo board gives at 40 MHz; anything from a third to two thirds works in simulation. Turn on
  `DECODE` and the wide link, and stream each frame (`sw/pemu/eth.py` builds them): the host must
  move a byte every 800 ns while a frame lasts, and have its read open before one arrives. Half
  duplex.

Programs keep to the pins named in their source; a define moves them (for example
`-D TX=uo5`), so several programs can share the Pmods.
