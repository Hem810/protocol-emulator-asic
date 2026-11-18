; 1-Wire controller (the bus master), standard speed, on one open-drain pin.
; Bits go LSB first. A tick is 2 us (.clkdiv 100 at 50 MHz).
;
; Host protocol: a stream of commands. Bit 0 of the first byte says which.
;
;   reset   one byte: 0x01. Pulls the bus low for 544 us, releases it, reads
;           it 70 us later and waits out the rest of the 480 us recovery.
;           Reply: one byte; bit 7 is 0 if a device answered with a presence
;           pulse.
;
;   touch   two bytes: (n - 1) << 1 for n = 1-8 bits, then the bits, first in
;           bit 0. Each bit is one 68 us time slot: low for 6 us, then the bit
;           (released for a 1, held low for a 0) until 62 us, read at 14 us.
;           Writing a 1 is the same slot as reading, so to read, write ones.
;           Reply: one byte, with the n bits read in its top n bits, the first
;           at bit 8 - n.
;
; Bit-sized touches let the host run a ROM search: two bits read, one written,
; per ROM bit. sw/pemu/onewire.py does that, and the rest of the bookkeeping.
;
; The bus needs a pull-up (4.7k to 3.3 V). No strong pull-up for parasite-powered
; devices, and no overdrive speed.

.clkdiv 100
.order lsb
.define DQ uio0
.opendrain DQ

        pin high, DQ            ; release the bus
next:   pull
        jmp osr, reset          ; bit 0 says which command
        mov x, osr              ; touch: number of bits, minus one
        pull                    ; the bits
bit:    pin low, DQ       [2]   ; 0 us: start the slot
        out DQ            [3]   ; 6 us: release for a 1, hold low for a 0
        in DQ             [7]   ; 14 us: read the bus
        mov y, y          [7]   ; (a mov to itself is a pause)
        mov y, y          [7]
        pin high, DQ      [1]   ; 62 us: release, then recover
        jmp xdec, bit
        push
        jmp next
reset:  pin low, DQ
        set x, 29
rlow:   mov y, y          [7]
        jmp xdec, rlow          ; low for 272 ticks, 544 us
        pin high, DQ      [7]
        mov y, y          [7]
        mov y, y          [7]
        mov y, y          [7]
        mov y, y          [2]
        in DQ                   ; 70 us after the release: a device pulls low here
        set x, 22
rhigh:  mov y, y          [7]
        jmp xdec, rhigh         ; 488 us after the release before anything else
        push
        jmp next
