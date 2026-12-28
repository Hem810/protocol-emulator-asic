"""One chip debugs a bus: `make demo` runs this on the chip model, with no hardware.

Three engines are an I2C controller, a device at address 0x50 and a recorder; the fourth injects
faults, and is then loaded twice more, while the bus keeps going, to find the speed of an unknown
serial line and to read it. The programs and the SPI traffic are what the real chip would get.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "tests"))

import test_i2c_target as i2c  # noqa: E402
from pemu import debug, host  # noqa: E402
from test_debug import Bus, serial_line  # noqa: E402
from test_multi import firmware  # noqa: E402

DEVICE = 0x50
WRITE = i2c.write(DEVICE << 1, b"\x20\xff\x55")


def main() -> None:
    bus = Bus()
    chip, told = bus.board.chip, bus.board.inbox[1]

    def show(title: str, frames: list = WRITE, fault: bytes = b"") -> None:
        bus.arm(fault)
        told.clear()
        acks = [ack for _, ack in bus.transfer(frames)]
        flags = bus.flags()
        print(f"\n{title}")
        print(f"  recorder     {bus.text()}")
        print(f"  controller   {'every byte acknowledged' if all(acks) else 'saw a NACK'}")
        print(f"  device       {'received ' + told.hex(' ') if told else 'received nothing'}")
        if fault:
            print(f"  injector     {'done' if flags & debug.DONE else 'the transfer ended first'}")

    print("One chip, four engines on one I2C bus: a controller, a device, a recorder and a fault injector.")
    print("S START, P STOP, 50w a write to device 50, + ACK, - NACK")
    show("A write, left alone")
    show("The same write, with bit 4 of its second data byte held low", fault=debug.force_low(DEVICE, False, 2, 4))
    show("And again, to show that the fault was for one clock only")
    missing = i2c.write(0x33 << 1, b"\x01")
    show("A write to 33, which is not there", missing)
    show("The same, with the ACK it is waiting for", missing, debug.force_low(0x33, False, 0, None))
    show("A clock stretched by 100 us: slower, and nothing else changes", fault=debug.stretch(DEVICE, False, 1, 7, 100))

    print("\nThe injector's engine is loaded again, while the bus keeps going: something talks on pin ui3.")
    say = serial_line(chip, bus.board, pin=3)

    def reload(name: str, clkdiv: int | None = None) -> None:
        prog = firmware(name)
        prog.clkdiv = clkdiv or prog.clkdiv
        chip.transact(host.write(host.REG_CTRL, host.ctrl(stop=[3])))
        bus.board.load(3, prog)
        bus.board.inbox[3].clear()
        bus.board.start(3)
        bus.board.run(2000)

    def line(text: bytes) -> None:
        for _ in range(4):  # transfers for the others, during the text
            bus.board.send(0, b"".join(bytes([flags, data]) for data, flags in WRITE))
        say(text, 57_600)

    reload("edges.s")
    line(b"What speed is this?")
    bit = debug.bit_time(debug.levels(bytes(bus.board.inbox[3])))
    print(f"  edges.s      a bit is {bit / 1000:.2f} us: {1e9 / bit:,.0f} baud")
    reload("uart_rx.s", round(bit / 20 / 8))
    line(b"Hello from an unknown line")
    print(f"  uart_rx.s    {bytes(bus.board.inbox[3]).decode(errors='replace')!r}")
    bus.log.feed(bytes(bus.board.inbox[2]))
    transfers = bus.text().split("\n")
    print(f"  recorder     {transfers[0]}, {len(transfers)} times meanwhile")
    assert len(set(transfers)) == 1


if __name__ == "__main__":
    main()
