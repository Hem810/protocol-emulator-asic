; Times an unknown line: how long it stays low, then high, then low, and so on.
; The host works out what the line speaks and at what speed (pemu.debug), and can
; then load the program that reads it.
;
; Host protocol: from the first falling edge on, read a byte for every level, low
; first. 0-127 ends a level, which took 2 x (127 - byte) + 6 ticks; 255 is 260 ticks,
; and the level goes on. That is right to 1 tick, or to 5 if a level ends just as a 255
; is written, for it and the next; the errors do not add up. A level of less than 6
; ticks reads as 6 or is missed.
;
; One tick = 20 ns (50 MHz). A larger divider times slower lines with fewer bytes.

.clkdiv 1
.define LINE ui3

        wait 1, LINE
        wait 0, LINE    [4]     ; as long as the way from a high level to `low`
        set x, 127
low:    jmp pin LINE, rose
        jmp xdec, low
        mov isr, x              ; x has gone round to 255
        push
        set x, 127
        jmp low
rose:   mov isr, x      [2]     ; as long as the way from a high level to `low`
        push
        set x, 127
high:   jmp pin LINE, still
        jmp fell
still:  jmp xdec, high
        mov isr, x
        push
        set x, 127
        jmp high
fell:   mov isr, x
        push
        set x, 127
        jmp low
