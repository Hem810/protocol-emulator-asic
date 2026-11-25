"""CAN 2.0 (classical CAN, ISO 11898-1) on two engines: the host side.

sw/programs/can_tx.s sends frames and sw/programs/can_rx.s receives and
acknowledges them. Each takes an engine; a node is one of each, sharing the
bus pins. The chip does the bit level: timing, bit stuffing, arbitration, the
CRC check and the acknowledgement. The host builds frames and reads them back.

Sending: tx_command(frame) is what the transmitter takes: the number of bytes
less one, then the frame from its SOF to the end of its CRC, unstuffed, MSB first, with
1s in front to make whole bytes (the transmitter skips them). The host works
out the CRC. The transmitter raises one flag per frame: 0 sent and
acknowledged, 1 no acknowledgement, 2 lost arbitration, 3 a bit error. CAN
says a frame is sent again after the last three; the host does that.

Receiving: the receiver pushes each frame in pieces as it arrives (Receiver
below puts them back together) and raises flag 0 when it is complete and its
CRC good, flag 1 when it was dropped for an error, and flag 2 when it was an
extended or remote frame, which the receiver does not take. Read the flags,
then the FIFO, at least every 16 bit times: the flag must be seen before the
next frame's first byte arrives.
"""

from dataclasses import dataclass

CRC_POLY = 0x4599  # x^15 + x^14 + x^10 + x^8 + x^7 + x^4 + x^3 + 1
CRC_POLY_REVERSED = 0x4CD1  # the same, bit-reversed, as the chip's CRC unit takes it
FLAG_SENT, FLAG_NO_ACK, FLAG_LOST, FLAG_BIT_ERROR = 1, 2, 4, 8  # transmitter
FLAG_FRAME, FLAG_DROPPED, FLAG_SKIPPED = 1, 2, 4  # receiver


@dataclass(frozen=True)
class Frame:
    id: int
    data: bytes = b""
    extended: bool = False
    remote: bool = False
    dlc: int | None = None  # the DLC field when it is not len(data): a remote frame's, or 9-15 for 8 bytes

    @property
    def code(self) -> int:
        """The DLC field."""
        return len(self.data) if self.dlc is None else self.dlc

    def __post_init__(self):
        if not 0 <= self.id < (1 << (29 if self.extended else 11)):
            raise ValueError(f"id {self.id:#x} out of range")
        if not 0 <= self.code <= 15 or len(self.data) > 8:
            raise ValueError("DLC 0-15, at most 8 data bytes")
        if self.remote and self.data:
            raise ValueError("a remote frame has no data")
        if not self.remote and len(self.data) != min(self.code, 8):
            raise ValueError("the DLC does not match the data")

    def __str__(self) -> str:
        kind = "remote" if self.remote else self.data.hex() or "-"
        return f"{self.id:#0{10 if self.extended else 5}x} [{self.code}] {kind}"


def _field(value: int, width: int) -> list[int]:
    return [(value >> i) & 1 for i in reversed(range(width))]


def crc15(bits: list[int]) -> int:
    crc = 0
    for bit in bits:
        feedback = bit ^ (crc >> 14)
        crc = (crc << 1) & 0x7FFF
        if feedback:
            crc ^= CRC_POLY
    return crc


def frame_bits(frame: Frame) -> list[int]:
    """SOF to the end of the CRC, before bit stuffing."""
    rtr = int(frame.remote)
    if frame.extended:
        bits = [0] + _field(frame.id >> 18, 11) + [1, 1] + _field(frame.id & 0x3FFFF, 18) + [rtr, 0, 0]
    else:
        bits = [0] + _field(frame.id, 11) + [rtr, 0, 0]
    bits += _field(frame.code, 4)
    for byte in frame.data:
        bits += _field(byte, 8)
    return bits + _field(crc15(bits), 15)


def stuff(bits: list[int]) -> list[int]:
    """A complementary bit after every five equal bits."""
    out, run, level = [], 0, None
    for bit in bits:
        out.append(bit)
        run = run + 1 if bit == level else 1
        level = bit
        if run == 5:
            out.append(1 - bit)
            run, level = 1, 1 - bit
    return out


def tx_command(frame: Frame) -> bytes:
    bits = frame_bits(frame)
    bits = [1] * (-len(bits) % 8) + bits
    data = bytes(int("".join(map(str, bits[i : i + 8])), 2) for i in range(0, len(bits), 8))
    return bytes([len(data) - 1]) + data


class Receiver:
    """Frames from what the receiver program pushes, given in order as (bytes, flags)."""

    def __init__(self):
        self.frames: list[Frame] = []
        self.dropped = self.skipped = 0
        self._bytes = bytearray()

    def take(self, data: bytes, flags: int) -> list[Frame]:
        """Bytes read from the FIFO after reading `flags`. Returns the frames completed."""
        # The flags were read first, so the bytes of every frame they report are
        # in by now, and the next frame has not got as far as its first byte.
        self._bytes += data
        done = []
        if flags & FLAG_FRAME:
            done.append(self._frame())
        if flags & (FLAG_DROPPED | FLAG_SKIPPED):
            self.dropped += bool(flags & FLAG_DROPPED)
            self.skipped += bool(flags & FLAG_SKIPPED)
            self._bytes.clear()
        self.frames += done
        return done

    def _frame(self) -> Frame:
        # The pieces, as the receiver pushes them (each is its last 8 bits):
        #   SOF, ID10-ID5 | ID4-ID0, RTR | ..., d3 | d2-d0 | data | CRC14-CRC7 | CRC6-CRC0
        b = self._bytes
        assert len(b) >= 6, f"frame too short: {b.hex()}"
        assert not b[0] & 0x40, "the SOF must be dominant"
        ident = ((b[0] & 0x3F) << 5) | ((b[1] >> 1) & 0x1F)
        code = ((b[2] & 1) << 3) | (b[3] & 7)
        n = min(code, 8)
        assert len(b) >= 6 + n, f"frame too short: {b.hex()}"
        data, crc_hi, crc_lo = bytes(b[4 : 4 + n]), b[4 + n], b[5 + n] & 0x7F
        del b[: 6 + n]
        frame = Frame(ident, data, dlc=None if code == n else code)
        assert crc15(frame_bits(frame)[:-15]) == (crc_hi << 7) | crc_lo, "the receiver passed a bad CRC"
        return frame
