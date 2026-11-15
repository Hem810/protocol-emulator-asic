; SPI controller, mode 0 (CPOL=0, CPHA=0), full duplex, MSB first.
; One bit = 4 ticks, 50% duty. 50 MHz / 12 / 4 = 1.04 MHz SCK as written;
; .clkdiv 1 gives 12.5 MHz.
;
; Host protocol, per transaction:
;   write  the number of bytes minus one (0-255), then that many bytes
;   read   one byte for every byte written: what came in on MISO meanwhile
;   CS goes low once the length arrives and high after the last byte. If the
;   host is slow, SCK pauses low with CS still asserted.
;
; Pins follow the Tiny Tapeout SPI pinout. CS floats until the program starts,
; so fit a pull-up on it.

.clkdiv 12
.order msb
.define CS   uio0
.define MOSI uio1
.define MISO uio2
.define SCK  uio3
.side SCK

        pin high, CS    side low        ; idle: CS high, SCK low
xfer:   pull                            ; transaction length, minus one
        mov y, osr
        pin low, CS
byte:   pull                            ; next byte to send
        set x, 7
bit:    out MOSI        side low  [1]   ; falling edge: next bit onto MOSI
        in MISO         side high       ; rising edge: sample MISO
        jmp xdec, bit
        push            side low        ; return the byte that was clocked in
        jmp ydec, byte
        pin high, CS              [3]   ; end of transaction
        jmp xfer
