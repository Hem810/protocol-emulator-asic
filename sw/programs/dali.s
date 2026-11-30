; DALI (IEC 62386) application controller: sends forward frames to control
; gear and receives their backward frames. The host side is sw/pemu/dali.py.
;
; Host protocol: a byte n - 1, then a forward frame's n bytes (n = 2, or 3 for
; a DALI-2 24-bit frame). The chip sends it, listens for a backward frame,
; and gives the host two bytes, a status and a byte:
;   0, 0   nothing started within 12.4 ms of the forward frame's end
;   1, b   a backward frame, of byte b
;   2, 0   something answered, but not as one good backward frame: a framing
;          error, or several control gear answering at once
; Then it waits for the bus to be idle for 3 ms before taking the next frame:
; forward frames end up at least 13.5 ms apart, and a backward frame is
; followed by at least 2.4 ms.
;
; Manchester coding: a bit is two half bits of Te = 416.7 us; a 1 is low then
; high, a 0 high then low, MSB first, after a start bit, a 1. The bus idles
; high, and any device can pull it low. A tick is 26.04 us (.clkdiv 1302 at
; 50 MHz), so Te is 16 ticks.
;
; Receiving: the start bit's fall is looked for every 4 ticks (a chain of
; watches could miss one that came on a watch's first tick), and then each bit
; has an edge in its middle: after one seen at tick d
; the next comes 2 Te later; IEC 62386-101 has a receiver take 667 to 1000 us
; (25.6 to 38.4 ticks) for that, and 333 to 500 us (12.8 to 19.2 ticks) for a
; half bit, as from d to an edge at the bit boundary. So a watch from d+21 to
; d+39 sees only the next bit's middle edge, and the level after it is the bit.
;
; The bus pin is open drain with a pull-up; with a DALI transceiver, give its
; receive output to RX (for example -D RX=ui0).

.clkdiv 1302
.order msb
.timeout 19                     ; a watch covers 19 ticks
.define BUS uio0
.define RX uio0
.opendrain BUS

next:   pull                    ; n - 1: the bytes after the first
        mov y, osr
        pin low, BUS      [7]   ; S0     the start bit: low,
        mov isr, isr      [7]   ; S0+8
        pin high, BUS     [7]   ; S0+16  then high
        pull                    ; S0+24  the first byte
        set x, 7          [5]   ; S0+25
sbit:   jmp osr, sone           ; S-1, S being the start of the bit
        pin high, BUS     [7]   ; S      a 0: high,
        mov isr, isr      [7]   ; S+8
        pin low, BUS            ; S+16   then low
        jmp scount              ; S+17
sone:   pin low, BUS      [7]   ; S      a 1: low,
        mov isr, isr      [7]   ; S+8
        pin high, BUS           ; S+16   then high
        mov isr, isr            ; S+17
scount: jmp xdec, spad          ; S+18   more bits in this byte?
        jmp ydec, sbyte         ; S+19   more bytes?
        mov isr, isr      [7]   ; S+20
        mov isr, isr      [3]   ; S+28
        pin high, BUS           ; S+32   the end of the frame: let go

        set x, 118              ; look 119 times, 4 ticks apart: 12.4 ms
listen: jmp pin RX, lhigh       ; s      low: a start bit fell, at most 4 ticks ago
        mov y, y                ; s+1
        watch RX                ; s+2    its middle edge, Te after the fall
        jmp timeout, garbled
        jmp pin RX, start       ; m+2    it rose: a 1
        jmp garbled
start:  set x, 7                ; m+3
        mov y, y          [7]   ; m+4
        mov y, y          [7]   ; m+12
        jmp rbit                ; m+20
lhigh:  mov y, y          [1]
        jmp xdec, listen
        set y, 0                ; no answer: 0, 0
        mov isr, y
        push
        push
        jmp quiet

spad:   mov isr, isr      [7]   ; S+19
        mov isr, isr      [2]   ; S+27
        jmp sbit                ; S+30
sbyte:  pull                    ; S+20   the next byte
        set x, 7          [7]   ; S+21
        mov isr, isr            ; S+29
        jmp sbit                ; S+30

rpad:   mov y, y          [7]   ; d+4
        mov y, y          [7]   ; d+12
        jmp rbit                ; d+20
rbit:   watch RX                ; d+21   the next bit's middle edge
        jmp timeout, garbled    ; d+1    none: not a frame
        in RX                   ; d+2    the level after it is the bit
        jmp xdec, rpad          ; d+3
        mov y, y          [7]   ; d+4    eight bits: there must be no more
        mov y, y          [7]   ; d+12
        mov y, y                ; d+20
        watch RX                ; d+21
        jmp timeout, ended
        jmp garbled
ended:  jmp pin RX, good        ;        and the bus idle, high
garbled: set y, 2               ; 2, 0
        mov isr, y
        push
        set y, 0
        mov isr, y
        push
        jmp quiet
good:   mov x, isr              ; 1, the byte
        set y, 1
        mov isr, y
        push
        mov isr, x
        push

quiet:  set x, 5                ; the bus idle and high for 6 watches, 3 ms
qwait:  watch RX
        jmp timeout, qnext
        jmp quiet               ; it moved: start again
qnext:  jmp xdec, qwait
        jmp pin RX, next
        jmp quiet
