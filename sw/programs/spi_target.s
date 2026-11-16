; SPI target (the device end), mode 0, MSB first.
;
; Host protocol:
;   write  the bytes to send, in order. A byte leaves the queue only once the
;          controller has clocked all of it, so one that is cut short by CS
;          rising is sent again in the next transaction.
;   read   every byte the controller sent
;   flag 0 is set when the controller clocks a byte and nothing was queued;
;          the target sends zeros for that byte.
;
; MISO is released while CS is high. Start the program while CS is high.
; See docs/isa-notes.md for how fast the controller may clock.
;
; The loop is at address 0 so that the code which prepares the next byte, at
; the end, runs straight into it without a jump.

.clkdiv 1
.order msb
.define CS   uio0
.define MOSI uio1
.define MISO uio2
.define SCK  uio3
.escape CS, desel               ; any wait below gives up when CS is high

low:    wait 0, SCK escape high ; falling edge, or the start of a transaction
        out MISO
        wait 1, SCK escape high ; rising edge
        in MOSI
        jmp xdec, low
        push                    ; a whole byte has arrived
        jmp ydec, sent
        flag 0                  ; nothing was queued for it
        jmp next
desel:  pin float, MISO         ; not selected: release MISO
        wait 0, CS
        jmp next
none:   set y, 0                ; nothing queued: send zeros
        mov osr, y
        jmp low
sent:   pull                    ; the queued byte went out in full: remove it
next:   set x, 7
        jmp empty, none
        peek                    ; the byte to send stays queued for now
        set y, 1                ; ...and this remembers that it is a queued byte
