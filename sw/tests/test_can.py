"""CAN: can_tx.s and can_rx.s against CAN nodes modelled from the standard, in the
emulator one engine at a time, and on the chip model as a node of two engines,
and as two transmitters arbitrating on the chip's own pin."""

import random
from pathlib import Path

import pytest

from bus_models import CanNode, can_bits, set_uio_in, uio_drive
from pemu import can, host
from pemu.asm import assemble
from pemu.emu import Emu
from test_multi import Board

PROGRAMS = Path(__file__).resolve().parent.parent / "programs"
RX = assemble((PROGRAMS / "can_rx.s").read_text())
TX = assemble((PROGRAMS / "can_tx.s").read_text())
TICK_NS = 40  # 25 ticks a bit: 1 Mbit/s
BIT_TICKS = 25


def random_frame(rng: random.Random, standard_data: bool = False) -> can.Frame:
    extended = not standard_data and rng.random() < 0.3
    remote = not standard_data and rng.random() < 0.2
    n = rng.randrange(9)
    data = b"" if remote else bytes(rng.choice([0x00, 0xFF, rng.randrange(256)]) for _ in range(n))
    dlc = rng.randrange(16) if remote else (rng.choice([None, 9, 15]) if n == 8 else None)
    return can.Frame(rng.randrange(1 << (29 if extended else 11)), data, extended, remote, dlc)


class Bus:
    """One engine in the emulator on a bus (uio0) with model nodes. With a
    transceiver, the engine drives TXD on uio0 (pulled up) and reads the bus as
    RXD on ui0."""

    def __init__(self, prog, *nodes: CanNode, transceiver: bool = False):
        self.emu = Emu(prog)
        self.nodes = list(nodes)
        self.transceiver = transceiver
        self._txd = 1
        self.flags: list[int] = []
        self.receiver = can.Receiver() if prog is RX else None

    def tick(self) -> None:
        level = 1
        for node in self.nodes:
            level &= node.drive()
        if self.transceiver:
            set_uio_in(self.emu, 0, 1)  # the pull-up on TXD
            self.emu.ui_in = (self.emu.ui_in & ~1) | (level & self._txd)
        else:
            set_uio_in(self.emu, 0, level)
        self.emu.tick()
        chip = uio_drive(self.emu, 0)
        self._txd = 1 if chip is None else chip
        bus = level & self._txd
        for node in self.nodes:
            node.step(bus)
        flags, self.emu.flags = self.emu.flags, 0
        if flags:
            self.flags.append(flags)
        if self.receiver:
            self.receiver.take(self.emu.host_read(), flags)

    def run(self, bits: int) -> None:
        for _ in range(bits * BIT_TICKS):
            self.tick()


# --- the receiver ----------------------------------------------------------------


def receiver(*nodes: CanNode) -> Bus:
    bus = Bus(RX, *nodes)
    bus.emu.host_write(b"\x01")  # the constant it PEEKs
    return bus


def test_frame_bits_agree_with_the_bus_model():
    rng = random.Random(1)
    for _ in range(500):
        frame = random_frame(rng)
        assert can.frame_bits(frame) == can_bits(frame), frame


def test_receives_and_acknowledges_standard_data_frames():
    frames = [can.Frame(0x123, b"\x01\x02\x03"), can.Frame(0x7FF, b"\xff" * 8), can.Frame(0, b"\x00" * 8),
              can.Frame(0x555), can.Frame(0x2AA, b"\xaa" * 8, dlc=15)]
    node = CanNode(TICK_NS)
    node.queue += frames
    bus = receiver(node)
    bus.run(130 * len(frames) + 20)
    assert bus.receiver.frames == frames
    assert node.sent == frames, "every frame acknowledged"
    assert node.errors == []
    assert bus.flags == [can.FLAG_FRAME] * len(frames)


@pytest.mark.parametrize("rate", [0.99, 0.995, 1.0, 1.005, 1.01])
@pytest.mark.parametrize("jitter_ns", [0, 60, 120])
def test_another_nodes_clock_off_and_jittery(rate, jitter_ns):
    # CAN oscillators are within 0.5% or so. The receiver's window takes an edge
    # up to 3 ticks (120 ns) early or late, as well as the drift since the last.
    if rate in (0.99, 1.01) and jitter_ns == 120:
        pytest.skip("beyond the window: 1% drift over five bits and 120 ns")
    rng = random.Random(int(rate * 1000) + jitter_ns)
    frames = [random_frame(rng, standard_data=True) for _ in range(10)]
    node = CanNode(TICK_NS, rate=rate, jitter_ns=jitter_ns, seed=jitter_ns)
    node.queue += frames
    bus = receiver(node)
    bus.run(130 * len(frames) + 20)
    assert bus.receiver.frames == frames
    assert node.errors == []


def test_skips_extended_and_remote_frames():
    rng = random.Random(2)
    frames = [random_frame(rng) for _ in range(30)]
    standard = [f for f in frames if not f.extended and not f.remote]
    sender, listener = CanNode(TICK_NS, name="sender"), CanNode(TICK_NS, rate=0.998, name="listener")
    sender.queue += frames
    bus = receiver(sender, listener)
    bus.run(150 * len(frames))
    assert sender.sent == frames
    assert bus.receiver.frames == standard
    assert bus.receiver.skipped == len(frames) - len(standard)
    assert sender.errors == listener.errors == []


def test_a_bad_crc_is_flagged_and_not_acknowledged():
    node = CanNode(TICK_NS)
    node.queue += [can.Frame(0x10, b"\x01"), can.Frame(0x11, b"\x02")]
    node.bad_crc = 1
    bus = receiver(node)
    bus.run(500)
    assert node.errors and "no acknowledgement" in node.errors[0], "it did not acknowledge the damaged frame"
    assert node.sent == [can.Frame(0x10, b"\x01"), can.Frame(0x11, b"\x02")], "the sender sent it again"
    assert bus.receiver.frames == node.sent
    assert bus.receiver.dropped == 1


def test_a_stuff_error_is_flagged():
    node = CanNode(TICK_NS)
    bus = receiver(node)
    bus.run(20)
    for level in [0] * 7 + [1] * 30:  # a SOF and six more dominant bits
        node.drive = lambda level=level: level  # noqa: E731
        bus.run(1)
    del node.drive
    assert bus.flags == [can.FLAG_DROPPED]
    node.queue.append(can.Frame(0x42, b"ok"))
    bus.run(150)
    assert bus.receiver.frames == [can.Frame(0x42, b"ok")], "and it takes the next frame"


# --- the transmitter -------------------------------------------------------------


def transmitter(*nodes: CanNode) -> Bus:
    return Bus(TX, *nodes)


def test_sends_every_kind_of_frame():
    rng = random.Random(3)
    frames = [can.Frame(0x123, b"\x01\x02\x03"), can.Frame(0x7FF, b"\xff" * 8), can.Frame(0, b"\x00" * 8),
              can.Frame(0x1ABCDE5, extended=True, remote=True, dlc=4), can.Frame(0x18FF1234, b"\x11\x22", True)]
    frames += [random_frame(rng) for _ in range(20)]
    node = CanNode(TICK_NS)
    bus = transmitter(node)
    for frame in frames:
        bus.emu.host_write(can.tx_command(frame))
    bus.run(160 * len(frames))
    assert node.received == frames
    assert node.errors == []
    assert bus.flags == [can.FLAG_SENT] * len(frames)


@pytest.mark.parametrize("rate", [0.99, 1.0, 1.01])
def test_sends_to_a_node_whose_clock_is_off(rate):
    rng = random.Random(int(rate * 1000))
    frames = [random_frame(rng) for _ in range(10)]
    node = CanNode(TICK_NS, rate=rate, jitter_ns=80, seed=4)
    bus = transmitter(node)
    for frame in frames:
        bus.emu.host_write(can.tx_command(frame))
    bus.run(160 * len(frames))
    assert node.received == frames
    assert node.errors == []


def test_no_acknowledgement_is_reported():
    node = CanNode(TICK_NS, ack=False)
    bus = transmitter(node)
    bus.emu.host_write(can.tx_command(can.Frame(0x100, b"x")))
    bus.run(200)
    assert bus.flags == [can.FLAG_NO_ACK]


def test_loses_arbitration_to_a_lower_id_and_drops_the_frame():
    # A third node's frame goes first, so that both start after its intermission.
    first, winner = can.Frame(0x7F0, b"go"), can.Frame(0x0FF, b"\x00\x00\x00\x00")
    node, listener = CanNode(TICK_NS, name="winner"), CanNode(TICK_NS, name="listener", rate=1.002)
    listener.queue.append(first)
    bus = transmitter(node, listener)
    bus.run(30)
    node.queue.append(winner)
    mine = [can.Frame(0x100, b"mine!!!!"), can.Frame(0x101, b"next")]
    for frame in mine:
        bus.emu.host_write(can.tx_command(frame))
    bus.run(400)
    assert bus.flags == [can.FLAG_LOST, can.FLAG_SENT], "it lost the first, dropped the rest of it, and sent the next"
    assert node.received == [first, mine[1]]
    assert listener.received == [winner, mine[1]]
    assert node.errors == listener.errors == []


# --- on the chip ------------------------------------------------------------------


class CanBoard(Board):
    """The chip model with model nodes on uio0, and a host that reads each
    engine's flags before its FIFO. It gives each transmitting engine one frame
    at a time and sends it again after a lost arbitration or no acknowledgement,
    and puts the receiving engines' bytes back into frames."""

    def __init__(self, *nodes: CanNode):
        super().__init__(service_every=32)
        self.nodes = list(nodes)
        self.receivers: dict[int, can.Receiver] = {}
        self.queues: dict[int, list] = {}
        self.sent: dict[int, list] = {}
        self.retries: dict[int, int] = {}
        self.devices.append(self._wire)

    def _wire(self, chip) -> None:
        level = 1
        for node in self.nodes:
            level &= node.drive()
        bus = level & (0 if (chip.uio_oe & 1) else 1)  # the chip only ever pulls uio0 low
        for node in self.nodes:
            node.step(bus)
        chip.uio_in = (chip.uio_in & ~1) | level

    def receiver(self, engine: int) -> can.Receiver:
        self.receivers[engine] = can.Receiver()
        self.send(engine, b"\x01")  # the constant it PEEKs
        return self.receivers[engine]

    def transmit(self, engine: int, frames: list) -> None:
        self.queues[engine], self.sent[engine], self.retries[engine] = list(frames), [], 0
        if frames:
            self.send(engine, can.tx_command(frames[0]))

    def service(self) -> None:
        for engine in range(len(self.chip.engines)):
            flags = self.chip.transact(host.read(host.REG_FLAGS, 1, engine))[1]
            if flags:
                self.chip.transact(host.write(host.REG_FLAGS, [flags], engine))
            before = len(self.inbox[engine])
            outbox, inbox = self.outbox[engine], self.inbox[engine]
            status = host.parse_status(self.chip.transact(host.read(host.REG_STATUS, 1, engine))[1])
            if outbox and status.tx_room:
                chunk = bytes(outbox[: status.tx_room])
                del outbox[: len(chunk)]
                self.chip.transact(host.write(host.REG_FIFO, chunk, engine))
            if status.rx_level:
                inbox += self.chip.transact(host.read(host.REG_FIFO, status.rx_level, engine))[1:]
            if engine in self.receivers:
                self.receivers[engine].take(bytes(inbox[before:]), flags)
            if engine in self.queues and flags:
                queue = self.queues[engine]
                if flags & can.FLAG_SENT:
                    self.sent[engine].append(queue.pop(0))
                else:
                    self.retries[engine] += 1
                if queue:
                    self.send(engine, can.tx_command(queue[0]))


CLOCKS_PER_BIT = 50  # 25 ticks of 2 clocks at 50 MHz


def test_a_node_of_two_engines_talks_to_another_node():
    # Engine 0 transmits and engine 1 receives, on the same pin, with TXING
    # (uio1) between them; the other node sends to it at the same time.
    rng = random.Random(5)
    ours = [random_frame(rng) for _ in range(8)]
    theirs = [random_frame(rng, standard_data=True) for _ in range(8)]
    other = CanNode(20, rate=1.003, jitter_ns=40, name="other")
    other.queue += theirs
    board = CanBoard(other)
    board.load(0, TX)
    board.load(1, RX)
    received = board.receiver(1)
    board.transmit(0, ours)
    board.start(0, 1)
    board.run(CLOCKS_PER_BIT * 140 * 18)

    assert board.sent[0] == ours
    assert other.received == ours
    assert other.sent == theirs
    assert other.errors == []
    standard_ours = [f for f in ours if not f.extended and not f.remote]
    assert sorted(received.frames, key=str) == sorted(theirs + standard_ours, key=str), \
        "it hears the other node, and itself"
    assert received.dropped == 0


def test_two_transmitters_on_one_chip_arbitrate():
    # Engines 0 and 1 both send, and engine 2 receives and acknowledges, with
    # nothing outside the chip but the bus's pull-up. They start together, so
    # each round goes to the lower ID; the loser's host sends its frame again.
    board = CanBoard()
    board.load(0, assemble((PROGRAMS / "can_tx.s").read_text(), {"TXING": "uio1"}))
    board.load(1, assemble((PROGRAMS / "can_tx.s").read_text(), {"TXING": "uio2"}))
    board.load(2, assemble((PROGRAMS / "can_rx.s").read_text(), {"TXING": "uio7"}))
    assert sorted(board.layout.owners()) == [0, 0, 1, 1, 2, 2, 2, 2], "every block in use"
    received = board.receiver(2)
    rounds = [(can.Frame(0x100, b"A1"), can.Frame(0x0FF, b"B1")),  # B wins
              (can.Frame(0x050, b"A2" * 4), can.Frame(0x051, b"B2"))]  # A wins
    board.start(2)
    for a, b in rounds:
        board.transmit(0, [a])
        board.transmit(1, [b])
        board.run(CLOCKS_PER_BIT * 2)  # both frames are in before they start
        board.start(0, 1)
        board.run(CLOCKS_PER_BIT * 300)
        assert board.sent == {0: [a], 1: [b]}
        winner, loser = (b, a) if b.id < a.id else (a, b)
        assert received.frames[-2:] == [winner, loser]
        assert board.retries == {0: int(loser is a), 1: int(loser is b)}
        board.chip.transact(host.write(host.REG_CTRL, host.ctrl(stop=[0, 1])))
    assert received.dropped == 0


def test_a_node_does_not_acknowledge_its_own_frame():
    # Nobody else on the bus acknowledges, so the transmitter must hear no
    # acknowledgement, although its own receiver took the frame.
    deaf = CanNode(20, ack=False, name="deaf")
    board = CanBoard(deaf)
    board.load(0, TX)
    board.load(1, RX)
    received = board.receiver(1)
    board.transmit(0, [can.Frame(0x321, b"hi")])
    board.start(0, 1)
    board.run(CLOCKS_PER_BIT * 300)
    assert board.retries[0] >= 1 and board.sent[0] == []
    assert deaf.received == [can.Frame(0x321, b"hi")] * len(deaf.received) and deaf.received


def test_a_frame_with_an_error_flag_in_its_eof_is_dropped():
    # A third node pulls the bus low in the third bit of the EOF of the first
    # frame. The sender sends it again; the receiver takes only the second copy.
    sender = CanNode(TICK_NS, name="sender")
    sender.queue += [can.Frame(0x99, b"once")]
    bus = receiver(sender)
    spoiled = []

    class Spoiler:
        def drive(self) -> int:
            if not spoiled and sender._state == "eof" and sender._count == 2:
                return 0
            return 1

        def step(self, level: int) -> None:
            if not spoiled and sender._state == "error flag":
                spoiled.append(True)

    bus.nodes.append(Spoiler())
    bus.run(400)
    assert spoiled
    assert bus.receiver.dropped == 1
    assert bus.receiver.frames == [can.Frame(0x99, b"once")]


# Frames whose CRC ends in five equal bits, so that a stuff bit follows it.
ENDS_IN_A_STUFF_BIT = [can.Frame(0x10C, bytes.fromhex("e748c4568cfdb2")),
                       can.Frame(0xD829C96, bytes.fromhex("462bace4c56c"), True)]


def test_frames_that_end_in_a_stuff_bit():
    for frame in ENDS_IN_A_STUFF_BIT:
        bits = can.stuff(can.frame_bits(frame))
        assert len(set(bits[-6:-1])) == 1 and bits[-1] != bits[-2]
    node = CanNode(TICK_NS)
    node.queue.append(ENDS_IN_A_STUFF_BIT[0])
    bus = receiver(node)
    bus.run(150)
    assert bus.receiver.frames == ENDS_IN_A_STUFF_BIT[:1] and node.errors == []

    node = CanNode(TICK_NS)
    bus = transmitter(node)
    for frame in ENDS_IN_A_STUFF_BIT:
        bus.emu.host_write(can.tx_command(frame))
    bus.run(300)
    assert node.received == ENDS_IN_A_STUFF_BIT and node.errors == []
    assert bus.flags == [can.FLAG_SENT] * 2


def test_skips_an_extended_frame_with_a_dominant_srr():
    # The standard sends SRR recessive, but has receivers take it either way.
    sender, listener = CanNode(TICK_NS, name="sender"), CanNode(TICK_NS, name="listener")
    sender.srr = 0
    sender.queue += [can.Frame(0x1234567, b"\x01\x02", True), can.Frame(0x55, b"std")]
    bus = receiver(sender, listener)
    bus.run(300)
    assert listener.received == sender.sent == [can.Frame(0x1234567, b"\x01\x02", True), can.Frame(0x55, b"std")]
    assert bus.receiver.skipped == 1 and bus.receiver.frames == [can.Frame(0x55, b"std")]
    assert sender.errors == listener.errors == []


def test_joins_the_sof_of_a_node_whose_clock_is_fast():
    # After a frame, a node whose clock is 2.5% fast ends the intermission a
    # quarter of a bit early and starts its SOF; the standard has the others
    # take it as a SOF and start with it. The transmitter must, to arbitrate.
    first = can.Frame(0x7F0, b"go")
    fast, listener = CanNode(TICK_NS, rate=1.025, name="fast"), CanNode(TICK_NS, name="listener")
    listener.queue.append(first)
    bus = transmitter(fast, listener)
    bus.run(30)
    fast.queue.append(can.Frame(0x200, b"fast"))
    bus.emu.host_write(can.tx_command(can.Frame(0x1FF, b"mine")))
    bus.run(300)
    assert bus.flags == [can.FLAG_SENT], "it won, so it started with the other"
    assert fast.lost == 1
    assert listener.received == [can.Frame(0x1FF, b"mine"), can.Frame(0x200, b"fast")]
    assert fast.errors == listener.errors == []


def test_through_a_transceiver():
    # TXD on uio0 (open drain, pulled up), RXD on ui0: what the bus sees reaches
    # the chip only through the transceiver, a tick later.
    rng = random.Random(11)
    frames = [random_frame(rng, standard_data=True) for _ in range(6)]
    defines = {"RX": "ui0"}
    node = CanNode(TICK_NS, rate=1.003, jitter_ns=40)
    node.queue += frames
    bus = Bus(assemble((PROGRAMS / "can_rx.s").read_text(), defines), node, transceiver=True)
    bus.receiver = can.Receiver()
    bus.emu.host_write(b"\x01")
    bus.run(130 * len(frames) + 20)
    assert bus.receiver.frames == frames and node.sent == frames and node.errors == []

    node = CanNode(TICK_NS, rate=0.997, jitter_ns=40)
    bus = Bus(assemble((PROGRAMS / "can_tx.s").read_text(), defines), node, transceiver=True)
    sent = [random_frame(rng) for _ in range(6)]
    for frame in sent:
        bus.emu.host_write(can.tx_command(frame))
    bus.run(160 * len(sent))
    assert node.received == sent and node.errors == []
