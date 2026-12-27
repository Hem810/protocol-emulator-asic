"""The Manchester decoder: it recovers the bits and the clock of a line too fast
for a program to follow (src/pemu_manchester.v is the RTL; this is its model).

In Manchester code every bit has an edge in its middle, whose direction is the
bit, and between two equal bits there is one more edge that means nothing. The
decoder samples ui[3] on both edges of the clock, eight times a bit: a bit is four
clocks, which is 10 Mbit/s Ethernet at 40 MHz.

It keeps the time since the middle of the latest bit, in eighths of a sample. An
edge 6 1/2 samples after that or later is the middle of the next bit; an earlier
one lies between bits and is ignored. Each middle edge is up to a sample late, and
may have jitter of its own, so the clock is moved by only an eighth of the
difference. With no middle edge for 12 samples, the line is quiet.

After quiet the first edge counts as a middle one, so a frame has to start with
alternating bits, which have no edges between them. Ethernet's preamble does.

While the decoder is on, programs read what it found in place of ui[2:0]:

    ui[0]  DATA     the latest bit: the line's level after its middle edge
    ui[1]  STROBE   high for two clocks from each new bit, and low for at least one
                    between bits: one that comes too soon waits for its turn
    ui[2]  CARRIER  the line is active
"""


class Decoder:
    INPUT = 3  # the ui pin it listens to
    BIT, MIDDLE, QUIET = 8 * 8, 8 * 6 + 4, 8 * 12  # in eighths of a sample

    def __init__(self):
        self.on = False
        self.last = 0  # the line's latest sample
        self.count = 0  # eighths of a sample since the middle of the latest bit
        self.bit = 0  # the latest bit found, which may still be waiting
        self.waiting = 0
        self.shown = 0  # a bit went out on the latest clock
        self.data = self.strobe = self.carrier = 0

    @property
    def outputs(self) -> int:
        return self.data | (self.strobe << 1) | (self.carrier << 2)

    def clock(self, half: int, full: int) -> None:
        """One clock edge: the line half a clock ago, and now."""
        first, second = self.count + 8, self.count + 16  # the time at each of the two samples
        hit_first = half != self.last and (not self.carrier or first >= self.MIDDLE)
        hit_second = full != half and not hit_first and (not self.carrier or second >= self.MIDDLE)
        self.last = full
        if not self.on:
            self.count = self.bit = self.waiting = self.shown = self.data = self.strobe = self.carrier = 0
            return
        hit = hit_first or hit_second
        if hit:
            self.bit = half if hit_first else full
        show = int((hit or self.waiting) and not self.strobe)
        self.waiting = int((hit or self.waiting) and not show)
        if show:
            self.data = self.bit
        self.strobe, self.shown = show | self.shown, show
        if hit:
            late = (first if hit_first else second) - self.BIT
            self.count = (late - (late >> 3) if self.carrier else 0) + (8 if hit_first else 0)
            self.carrier = 1
        elif self.carrier:
            self.count = second
            if second >= self.QUIET:
                self.carrier = self.count = 0
