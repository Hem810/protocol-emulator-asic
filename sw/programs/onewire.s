; 1-Wire controller (the bus master), standard speed, on one open-drain pin.
; Bits go LSB first. A tick is 2 us (.clkdiv 100 at 50 MHz).
;
; Host protocol: a stream of commands. Bits 0 and 1 of the first byte say which.
;
;   reset   one byte: 0x01. Pulls the bus low for 514 us, releases it, reads
;           it 70 us later and waits out the rest of the 480 us recovery.
;           Reply: one byte; bit 7 is 0 if a device answered with a presence
;           pulse.
;
;   touch   two bytes: (n - 1) << 2 for n = 1-8 bits, then the bits, first in
;           bit 0. Each bit is one 72 us time slot: low for 6 us, then the bit
;           (released for a 1, held low for a 0) until 62 us, read at 14 us,
;           then 10 us of recovery, for a bus that is slow to rise.
;           Writing a 1 is the same slot as reading, so to read, write ones.
;           Reply: one byte, with the n bits read in its top n bits, the first
;           at bit 8 - n.
;
;   crc     one byte: 0x02. Every bit read goes into a CRC8, the 1-Wire one
;           (x^8 + x^5 + x^4 + 1). Reply: one byte, 0 if the bits read since
;           the last crc command end in their CRC (a ROM code, or a
;           scratchpad and its CRC byte), 0x80 if not. Then the CRC starts
;           again. So: crc, read the bytes and their CRC, crc; the first
;           reply means nothing.
;
; Bit-sized touches let the host run a ROM search: two bits read, one written,
; per ROM bit. sw/pemu/onewire.py does that, and the rest of the bookkeeping.
;
; The bus needs a pull-up (4.7k to 3.3 V). No strong pull-up for parasite-powered
; devices, and no overdrive speed.

.clkdiv 100
.order lsb
.timeout 256                    ; the reset pulse: a watch on a pin held low
.crc 0x8C, 0                    ; the 1-Wire CRC8, reflected; data and its CRC leave 0
.define DQ uio0
.opendrain DQ

next:   pull                    ; (the bus starts released)
        jmp osr, reset          ; bit 0: a reset
        jmp osr, crc            ; bit 1: a CRC check
        mov x, osr              ; a touch: number of bits, minus one
        pull                    ; the bits
bit:    pin low, DQ       [2]   ; 0 us: start the slot
        out DQ            [3]   ; 6 us: release for a 1, hold low for a 0
        in DQ             [7]   ; 14 us: read the bus (and feed the CRC)
        mov y, y          [7]   ; (a mov to itself is a pause)
        mov y, y          [7]
        pin high, DQ      [3]   ; 62 us: release, then recover for 10 us
        jmp xdec, bit
        push
        jmp next
crc:    mov isr, y              ; 0 (Y is never set)
        jmp crcok, crcput
        in DQ                   ; a bad CRC: the bus, idle and high, into bit 7
crcput: push
        crc zero                ; start again
        jmp next
reset:  pin low, DQ
        watch DQ                ; 256 ticks: the pin cannot change while held low
        pin high, DQ      [7]   ; 514 us
        mov y, y          [7]
        mov y, y          [7]
        mov y, y          [7]
        mov y, y          [2]
        in DQ                   ; 70 us after the release: a device pulls low here
        push
        set x, 22
rhigh:  mov y, y          [7]
        jmp xdec, rhigh         ; 490 us after the release, then round to next
