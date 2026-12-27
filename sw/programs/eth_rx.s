; 10 Mbit/s Ethernet (10BASE-T), receiving: see eth_tx.s for the other half. The
; chip runs at 40 MHz, and its Manchester decoder (DECODE) turns the line on
; ui[3] into DATA, a STROBE for each bit and CARRIER while a frame lasts.
;
; Host protocol: the FIFO gives each frame's bytes after the preamble, FCS
; included. After the last byte, flag 0 says that the FCS was right and flag 1
; that it was not. A byte lasts 800 ns and the FIFO holds four, so the host
; reads on the wide link, with the transaction open before the frame comes. If
; it falls behind, the push waits, bits are lost and the FCS comes out wrong.
;
; A strobe lasts two ticks and comes every four (three to five with jitter), so
; the program may be one tick late for it, and catches up within a bit.

.clkdiv 1
.order lsb
.crc 0xEDB88320, 0xDEBB20E3
.define DATA    ui0
.define STROBE  ui1
.define CARRIER ui2
.escape CARRIER, end

start:  set y, 0                ; no frame yet
        crc ones
        wait high, CARRIER
hunt:   wait high, STROBE escape low    ; the preamble is 1010...1011: two 1s end it
        jmp pin DATA, one
        jmp hunt
one:    wait high, STROBE escape low
        jmp pin DATA, frame
        jmp hunt
frame:  set y, 1

byte:   wait high, STROBE escape low
        in DATA
        wait high, STROBE escape low
        in DATA
        wait high, STROBE escape low
        in DATA
        wait high, STROBE escape low
        in DATA
        wait high, STROBE escape low
        in DATA
        wait high, STROBE escape low
        in DATA
        wait high, STROBE escape low
        in DATA
        wait high, STROBE escape low
        in DATA
        push
        jmp byte

end:    jmp yz, start           ; a link pulse, or a carrier without a frame
        jmp crcok, good
        flag 1
        jmp start
good:   flag 0
        jmp start
