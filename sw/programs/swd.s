; SWD (Serial Wire Debug) controller: the probe end. Drives SWCLK; SWDIO goes
; both ways. Bits go LSB first. The target reads SWDIO on the rising edge of
; SWCLK and changes it just after; this program reads it just before.
;
; Host protocol: a stream of commands. Bit 0 of the first byte says which.
;
;   drive   first byte: (n - 1) << 1 | 1, for n = 1-128 bits, then the bits,
;           first in bit 0 of the first byte, in (n + 7) / 8 bytes. SWDIO is
;           driven for each bit and the target reads it on the rising edge.
;           No reply.
;
;   read    one byte: (n - 1) << 1. SWDIO is released and read once per clock.
;           Reply: (n + 7) / 8 bytes, the first bit in bit 0; the last byte
;           holds its k bits at the top, the first of them at bit 8 - k.
;           A turnaround is a one-bit read.
;
; Requests, acknowledges, turnarounds, data, parity, line resets and the JTAG
; to SWD switch are all built from these by sw/pemu/swd.py, which also retries
; on WAIT and checks parity.
;
; A bit takes 5 ticks: 50 MHz / 5 / 5 = 2 MHz SWCLK as written, 10 MHz with
; .clkdiv 1. SWCLK stays high between commands.

.clkdiv 5
.order lsb
.define SWCLK uio0
.define SWDIO uio1
.side SWCLK

        pin high, SWCLK
next:   pull
        jmp osr, drive          ; bit 0 says which command
        mov y, osr              ; read: number of bits, minus one
        pin float, SWDIO
rbyte:  set x, 7
rbit:   mov y, y        side low  [1]
        in SWDIO        side high       ; read, then the rising edge
        jmp ydec, rmore
        push                            ; the last byte
        jmp next
rmore:  jmp xdec, rbit
        push
        jmp rbyte
drive:  mov y, osr              ; number of bits, minus one
dbyte:  pull
        set x, 7
dbit:   out SWDIO       side low  [1]   ; the next bit, with the falling edge
        mov y, y        side high       ; rising edge: the target reads it
        jmp ydec, dmore
        jmp next
dmore:  jmp xdec, dbit
        jmp dbyte
