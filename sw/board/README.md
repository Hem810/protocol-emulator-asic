# Driving the chip from the demo board

`pemu_board.py` is the host side of the chip's SPI interface in MicroPython, for the RP2350
on the Tiny Tapeout demo board. It does what `sw/pemu/host.py` does on a PC: it loads programs
into free blocks of program memory, starts and halts engines, and moves bytes through their
FIFOs. Programs are assembled on a PC and copied over as images.

It has not been run on a board yet: there is none here. `sw/tests/test_board.py` runs it,
unchanged, against the chip model (loading, FIFOs, flags, a UART program) and its bit-level
SPI against a fake demo board, and the end-to-end tests in `test/test.py` check the same SPI
waveform against the RTL.

## Setting up

On the PC, make an image of each program you want (the `.define`s and the clock divider can
be changed here):

    cd sw
    ../.venv/bin/python -m pemu.image programs/uart_tx.s > uart_tx.py
    ../.venv/bin/python -m pemu.image programs/uart_rx.s > uart_rx.py

Copy the driver and the images to the board, for example with `mpremote`:

    mpremote cp board/pemu_board.py uart_tx.py uart_rx.py :

## Using it

At the board's REPL, where the SDK has already made `tt`:

    import pemu_board, uart_tx, uart_rx
    chip = pemu_board.connect(tt)          # selects the design, 50 MHz clock, reset, checks the ID
    chip.load(0, uart_tx.IMAGE)            # TX on uo[4]
    chip.load(1, uart_rx.IMAGE)            # RX on ui[3]: wire uo[4] to ui[3]
    chip.start(0)                          # the line goes idle (high)...
    chip.start(1)                          # ...before the receiver starts
    chip.send(0, b"Hello")
    chip.receive(1, 5)                     # b'Hello', back through the receiver

`connect(tt, fast=False)` clocks the SPI bits through the SDK's own pin objects instead of
writing the RP2350's GPIO registers: much slower, but it does not depend on the demo board's
pin mapping (ui[n] on GPIO 17+n, uo[n] on GPIO 33+n), which the fast path assumes.

## Speed

The fast path clocks SPI with idle loops between edges (`half`, 8 by default), so its speed
depends on the RP2350's clock, which the SDK sets to suit the project clock. Each SCK phase
must last at least four of the chip's clocks, 80 ns at 50 MHz. Every FIFO transfer costs a
STATUS read as well, to find the room or the data.

That is plenty for UART, SPI, I2C, JTAG, SWD, 1-Wire, PS/2 and the LEDs, whose programs wait
for the host. The USB host does not: while it sends a packet, it needs a byte every 5.3 us, and
it must be read as fast while a reply arrives. Run the chip at 48 MHz for USB
(`connect(tt, 48000000)`, and check `tt.auto_clocking_freq`), and expect to need a PIO-based
SPI to keep up with it. Neither has been tried yet. Ethernet needs a byte every 800 ns, on the
chip's wide link, which this driver does not support.
