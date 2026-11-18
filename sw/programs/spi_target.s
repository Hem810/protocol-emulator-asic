; SPI target (the device end), any of the four modes, MSB first.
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
; The mode is chosen when the program is assembled, by replacing the two
; defines below (pemu.asm -D, or the `defines` argument of assemble()):
;
;   mode  CPOL  CPHA  SHIFT  SAMPLE
;   0     0     0     low    high
;   1     0     1     high   low
;   2     1     0     high   low
;   3     1     1     low    high
;
; SHIFT is the level SCK moves to when the next bit must go onto MISO, SAMPLE
; the level it moves to when MOSI is read. Modes 0 and 3 build the same program,
; and so do modes 1 and 2: the target never needs to know where SCK rests.
; With CPHA 0 the first wait finds SCK already at SHIFT, so the first bit goes
; out as soon as CS falls.
;
; The loop is the program's first instruction so that the code which prepares
; the next byte, at the end, runs straight into it as the pc wraps, without a jump.

.clkdiv 1
.order msb
.define SHIFT  low
.define SAMPLE high
.define CS   uio0
.define MOSI uio1
.define MISO uio2
.define SCK  uio3
.escape CS, desel               ; any wait below gives up when CS is high

bit:    wait SHIFT, SCK escape high  ; shift edge, or the start of a transaction
        out MISO
        wait SAMPLE, SCK escape high ; sample edge
        in MOSI
        jmp xdec, bit
        push                    ; a whole byte has arrived
        jmp ydec, sent
        flag 0                  ; nothing was queued for it
        jmp next
desel:  pin float, MISO         ; not selected: release MISO
        wait 0, CS
        jmp next
none:   set y, 0                ; nothing queued: send zeros
        mov osr, y
        jmp bit
sent:   pull                    ; the queued byte went out in full: remove it
next:   set x, 7
        jmp empty, none
        peek                    ; the byte to send stays queued for now
        set y, 1                ; ...and this remembers that it is a queued byte
