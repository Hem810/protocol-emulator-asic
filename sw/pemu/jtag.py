"""Host side of sw/programs/jtag.s: JTAG scans in, command bytes out, replies back to values.

Every operation starts and ends with the TAP in Run-Test/Idle, except
`reset`, which gets it there from any state.

    j = Jtag()
    j.reset()
    idcode = j.dr_scan(0, 32)          # after a reset the IR selects IDCODE
    j.ir_scan(0b1000, 4)
    old = j.dr_scan(0x12345, 20)
    reply = run(j.commands())          # send to the firmware, read len(reply) bytes back
    values = j.decode(reply)           # values[idcode], values[old]

Each scan returns an index into the list that `decode` gives back: the TDO
bits that came out during the shift, first bit in bit 0.
"""

BYTES_MAX = 128  # bytes in one `bytes` command
CYCLES_MAX = 3  # TCK cycles in one `cycles` command


class Jtag:
    def __init__(self):
        self._data = bytearray()
        # One entry per reply byte: (bit position of its first TDO bit, the
        # scan each TDO bit belongs to, or None for a bit nobody wants).
        self._replies: list[tuple[int, list[int | None]]] = []
        self._pending: list[tuple[int, int, int | None]] = []  # cycles not packed yet: (tms, tdi, scan)
        self._scans = 0

    # --- building ---------------------------------------------------------

    def tms(self, bits) -> None:
        """TCK cycles with these TMS levels and TDI low."""
        for bit in bits:
            self._pending.append((bit, 0, None))

    def reset(self) -> None:
        """Five cycles with TMS high reach Test-Logic-Reset from anywhere; one more with it low reaches Run-Test/Idle."""
        self.tms([1] * 5 + [0])

    def idle(self, cycles: int = 1) -> None:
        """Stay in Run-Test/Idle for this many TCK cycles."""
        self.tms([0] * cycles)

    def ir_scan(self, value: int, length: int) -> int:
        """Shift `length` bits of `value` into the IR chain; returns the scan's index."""
        return self._scan([1, 1, 0, 0], value, length)

    def dr_scan(self, value: int, length: int) -> int:
        """Shift `length` bits of `value` through the selected DR chain; returns the scan's index."""
        return self._scan([1, 0, 0], value, length)

    def _scan(self, enter: list[int], value: int, length: int) -> int:
        if length < 1 or value >> length:
            raise ValueError(f"value {value:#x} does not fit in {length} bits")
        scan = self._scans
        self._scans += 1
        self.tms(enter)  # Run-Test/Idle to Shift-xR, through Capture-xR
        bits = [(value >> i) & 1 for i in range(length)]
        whole = (length - 1) // 8  # bytes that can go out with TMS held low
        if whole:
            data = bytes(sum(bit << k for k, bit in enumerate(bits[8 * i : 8 * i + 8])) for i in range(whole))
            self._bytes(data, scan)
        for bit in bits[8 * whole : -1]:
            self._pending.append((0, bit, scan))
        self._pending.append((1, bits[-1], scan))  # the last bit leaves Shift-xR for Exit1-xR
        self.tms([1, 0])  # Update-xR, then Run-Test/Idle
        return scan

    def _bytes(self, data: bytes, scan: int) -> None:
        self._flush()
        for start in range(0, len(data), BYTES_MAX):
            chunk = data[start : start + BYTES_MAX]
            self._data.append((len(chunk) - 1) << 1)
            self._data += chunk
            self._replies += [(0, [scan] * 8) for _ in chunk]

    def _flush(self) -> None:
        while self._pending:
            group, self._pending = self._pending[:CYCLES_MAX], self._pending[CYCLES_MAX:]
            byte, pos = 1, 1
            for tms, tdi, _ in group:
                byte |= (tms << pos) | (tdi << (pos + 1))
                pos += 2
            self._data.append(byte | (1 << pos))  # the end marker
            self._replies.append((8 - len(group), [scan for _, _, scan in group]))

    # --- using --------------------------------------------------------------

    def commands(self) -> bytes:
        """The bytes to send to the firmware, for everything built so far."""
        self._flush()
        return bytes(self._data)

    @property
    def reply_length(self) -> int:
        """How many bytes the firmware sends back for `commands()`."""
        self._flush()
        return len(self._replies)

    def decode(self, reply: bytes) -> list[int]:
        """The TDO bits of every scan, as integers, in the order the scans were added."""
        if len(reply) != self.reply_length:
            raise ValueError(f"expected {self.reply_length} reply bytes, got {len(reply)}")
        values, counts = [0] * self._scans, [0] * self._scans
        for byte, (low, scans) in zip(reply, self._replies):
            for i, scan in enumerate(scans):
                if scan is not None:
                    values[scan] |= ((byte >> (low + i)) & 1) << counts[scan]
                    counts[scan] += 1
        return values
