"""Host side of the Ethernet firmware (sw/programs/eth_tx.s and eth_rx.s).

The chip sends and receives frames bit by bit, waits for a quiet line, detects
collisions and checks each frame's FCS. This module builds and takes apart the
frames, and says how long to back off after a collision.
"""

import zlib
from dataclasses import dataclass

CLOCK_HZ = 40_000_000  # both programs count on it

TX_SENT, TX_COLLISION = 0x1, 0x2  # flags of eth_tx.s
RX_GOOD, RX_BAD = 0x1, 0x2  # flags of eth_rx.s

PREAMBLE = bytes([0x55] * 7 + [0xD5])
MIN_FRAME, MAX_FRAME = 64, 1518  # with the FCS, without the preamble
SLOT_US = 51.2  # 512 bits: the unit of backoff
MAX_ATTEMPTS = 16


def fcs(frame: bytes) -> bytes:
    return zlib.crc32(frame).to_bytes(4, "little")


def build(destination: bytes, source: bytes, ethertype: int, payload: bytes) -> bytes:
    """A frame from its destination to its FCS, padded to the shortest one allowed."""
    if len(destination) != 6 or len(source) != 6:
        raise ValueError("a MAC address has 6 bytes")
    if len(payload) > 1500:
        raise ValueError(f"{len(payload)} bytes of payload; a frame carries 1500")
    frame = destination + source + ethertype.to_bytes(2, "big") + payload
    frame += bytes(max(0, MIN_FRAME - 4 - len(frame)))
    return frame + fcs(frame)


def to_send(frame: bytes) -> bytes:
    """What eth_tx.s takes for a frame: preamble and frame, inverted."""
    return bytes(byte ^ 0xFF for byte in PREAMBLE + frame)


@dataclass(frozen=True)
class Frame:
    destination: bytes
    source: bytes
    ethertype: int
    payload: bytes  # with the padding, if the frame was a short one


def parse(frame: bytes) -> Frame:
    """A frame as eth_rx.s gives it. The chip has checked the FCS; this checks the length."""
    if not MIN_FRAME <= len(frame) <= MAX_FRAME:
        raise ValueError(f"a frame of {len(frame)} bytes")
    return Frame(frame[:6], frame[6:12], int.from_bytes(frame[12:14], "big"), frame[14:-4])


def backoff_us(attempt: int, rng) -> float:
    """How long to wait before trying again after the `attempt`-th collision in a row, from 1."""
    if attempt >= MAX_ATTEMPTS:
        raise TimeoutError(f"{attempt} collisions in a row")
    return rng.randrange(2 ** min(attempt, 10)) * SLOT_US
