; WS2812 ("NeoPixel") LED driver: one data line, each bit a pulse whose width
; is the bit.
;
; A bit is 10 ticks: high for 3, then the bit for 4, then low for 3. So a 0 is
; high for 3 ticks and low for 7, and a 1 is high for 7 and low for 3. With
; .clkdiv 6 at 50 MHz a tick is 120 ns: a 0 is 360 ns high, a 1 is 840 ns high,
; and a bit is 1.2 us (833 kHz). At 60 MHz use .clkdiv 7.
;
; Host protocol: write three bytes per LED, green, red, blue, MSB first, for
; the first LED in the chain first. Then write nothing for at least 50 us (some
; newer parts want 280 us): the line rests low and the LEDs show what they got.
; So within a frame the host must not let the FIFO run dry; a byte lasts 9.6 us.
;
; The program has no instruction to spare between bytes, so `next` is its
; first instruction and the last bit runs off the end of the program: the pc
; wraps to the start, and the pull and set there are the last bit's low time.

.clkdiv 6
.order msb
.define DOUT uo0

next:   pull                    ; the line rests low until the host sends a byte
        set x, 6
bit:    pin high, DOUT    [2]   ; 3 ticks high
        out DOUT          [3]   ; 4 ticks of the bit
        pin low, DOUT     [1]   ; 3 ticks low, with the jmp
        jmp xdec, bit
        pin high, DOUT    [2]   ; the eighth bit
        out DOUT          [3]
        pin low, DOUT           ; then pull and set x at `next`
