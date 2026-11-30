; DALI (IEC 62386) control gear, the bit level: receives forward frames, and
; sends the backward frame its host decides on. The host side is
; pemu.dali.Gear, which keeps the gear's addresses and levels and answers the
; commands of IEC 62386-102.
;
; To the host: the two bytes of each 16-bit forward frame. Flag 0: a frame that
; was not 16 bits (a 24-bit frame, which is for control devices; another
; gear's backward frame; a framing error); it is dropped.
; From the host, for each frame it was given: 0 for no answer, or 1 and the
; byte to answer with. The backward frame starts 5.5 ms after the forward
; frame's end, or when the answer comes if that is later; 9.5 ms after the end
; it gives up, raises flag 1 and does not answer. The host must then empty the
; engine's FIFOs, or that late answer would go with the next frame.
;
; Bits as in dali.s: Te = 416.7 us = 16 ticks of 26.04 us (.clkdiv 1302 at
; 50 MHz); a 1 is low then high; after an edge in the middle of a bit at tick
; d, a watch from d+21 to d+39 sees only the next bit's middle edge.

.clkdiv 1302
.order msb
.timeout 19
.define BUS uio0
.define RX uio0
.opendrain BUS

idle:   wait 1, RX              ;        the bus idle,
        wait 0, RX              ; s      then a start bit's fall
        mov y, y                ; s+1
        watch RX                ; s+2    its middle edge, Te after s
        jmp timeout, bad
        jmp pin RX, start       ; m+2    it rose: a 1
        jmp bad
start:  set y, 64               ; m+3    a marker: the OSR's second bit, a 1,
        mov osr, y              ; m+4    comes out at the end of the first byte
        set x, 7          [7]   ; m+5
        mov x, x          [6]   ; m+13
        jmp rbit                ; m+20
rpad:   mov x, x          [7]   ; d+4
        mov x, x          [7]   ; d+12
        jmp rbit                ; d+20
rbit:   watch RX                ; d+21   the next bit's middle edge
        jmp timeout, bad        ; d+1    none: not 16 bits
        in RX                   ; d+2    the level after it is the bit
        jmp xdec, rpad          ; d+3
        jmp osr, second         ; d+4    a byte: the second?
        mov y, isr              ; d+5    the first: keep it
        set x, 7          [7]   ; d+6
        mov x, x          [5]   ; d+14
        jmp rbit                ; d+20
second: mov x, x          [7]   ; d+5
        mov x, x          [7]   ; d+13
        watch RX                ; d+21   no more bits
        jmp timeout, ended
        jmp bad                 ;        more: not 16 bits
ended:  jmp pin RX, got         ;        and the bus idle, high
        jmp bad
got:    mov x, isr              ; d+42
        mov isr, y
        push                    ;        the two bytes
        mov isr, x
        push                    ; d+46
        set x, 29               ; d+47   the frame ended at d, or at d+16 after
wait:   mov y, y          [4]   ;        a 0; wait until 5.5 ms after d+16
        jmp xdec, wait          ; d+48+180 = d+228
        set x, 76               ;        then look for the answer, 77 times, to
look:   jmp empty, lnext        ;        9.5 ms after d+16
        pull                    ;        0, or 1 and a byte
        mov x, osr
        jmp xz, idle            ;        no answer
        pull                    ;        the byte
        pin low, BUS      [7]   ; S0     the start bit: low,
        mov x, x          [7]   ; S0+8
        pin high, BUS     [7]   ; S0+16  then high
        set x, 7          [6]   ; S0+24
sbit:   jmp osr, sone           ; S-1
        pin high, BUS     [7]   ; S      a 0: high,
        mov y, y          [7]   ; S+8
        pin low, BUS            ; S+16   then low
        jmp scount              ; S+17
sone:   pin low, BUS      [7]   ; S      a 1: low,
        mov y, y          [7]   ; S+8
        pin high, BUS           ; S+16   then high
        mov y, y                ; S+17
scount: jmp xdec, spad          ; S+18
        mov y, y          [7]   ; S+19
        mov y, y          [4]   ; S+27
        pin high, BUS           ; S+32   the end: let go
        jmp idle
spad:   mov y, y          [7]   ; S+19
        mov y, y          [2]   ; S+27
        jmp sbit                ; S+30
lnext:  jmp xdec, look
        flag 1                  ;        too late: no answer
        jmp idle

bad:    flag 0
quiet:  set x, 1                ; wait for the bus to be idle and high for two
                                ; watches, 1 to 1.5 ms: as long as the longest gap
                                ; in a frame (a double half bit, up to 1 ms), and
                                ; short enough that, counting the watch that found
                                ; the frame bad, it listens again well within the
                                ; 2.4 ms a controller may leave after a backward
                                ; frame before its next forward frame
qwait:  watch RX
        jmp timeout, qnext
        jmp quiet
qnext:  jmp xdec, qwait
        jmp pin RX, idle
        jmp quiet
