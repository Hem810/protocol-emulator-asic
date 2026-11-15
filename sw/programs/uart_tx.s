; UART transmitter, 8N1, LSB first. One bit = 8 ticks.
; 50 MHz / 54 clocks per tick / 8 ticks per bit = 115741 baud (+0.5%).

.clkdiv 54
.define TX uo4

        pin high, TX            ; idle level
next:   pull                    ; wait for a byte from the host
        set x, 7                ; 8 data bits
        pin low, TX     [7]     ; start bit: 8 ticks
bit:    out TX          [6]     ; data bit: 7 ticks here + 1 for the jmp
        jmp xdec, bit
        pin high, TX    [5]     ; stop bit: 6 ticks here + jmp + pull = 8
        jmp next
