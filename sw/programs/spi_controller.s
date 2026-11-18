; SPI controller, any of the four modes, full duplex, MSB first.
; One bit = 4 ticks, 50% duty. 50 MHz / 12 / 4 = 1.04 MHz SCK as written;
; .clkdiv 1 gives 12.5 MHz.
;
; Host protocol, per transaction:
;   write  the number of bytes minus one (0-255), then that many bytes
;   read   one byte for every byte written: what came in on MISO meanwhile
;   CS goes low once the length arrives and high after the last byte. If the
;   host is slow, SCK pauses at its idle level with CS still asserted.
;
; The mode is chosen when the program is assembled, by replacing the three
; defines below (pemu.asm -D, or the `defines` argument of assemble()):
;
;   mode  CPOL  CPHA  IDLE  SHIFT  SAMPLE
;   0     0     0     low   low    high
;   1     0     1     low   high   low
;   2     1     0     high  high   low
;   3     1     1     high  low    high
;
; IDLE is where SCK rests. SHIFT is the level SCK moves to as the next bit goes
; onto MOSI, SAMPLE the level it moves to as MISO is read. Only the side-set
; levels change between modes; the instructions are the same.
;
; Pins follow the Tiny Tapeout SPI pinout. CS floats until the program starts,
; so fit a pull-up on it.

.clkdiv 12
.order msb
.define IDLE   low
.define SHIFT  low
.define SAMPLE high
.define CS   uio0
.define MOSI uio1
.define MISO uio2
.define SCK  uio3
.side SCK

        pin high, CS    side IDLE       ; idle: CS high
xfer:   pull                            ; transaction length, minus one
        mov y, osr
        pin low, CS
byte:   pull                            ; next byte to send
        set x, 7
bit:    out MOSI        side SHIFT  [1] ; next bit onto MOSI
        in MISO         side SAMPLE     ; sample MISO as SCK moves
        jmp xdec, bit
        push            side IDLE       ; return the byte that was clocked in
        jmp ydec, byte
        pin high, CS              [3]   ; end of transaction
        jmp xfer
