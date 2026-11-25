; CAN transmitter (classical CAN, ISO 11898-1): any frame, standard or
; extended, data or remote. Written for instruction set v4 with no change to it.
; The host side is sw/pemu/can.py; can_rx.s is the receiver, on another engine.
;
; The host sends a frame as its length in bytes less one, then the frame from its SOF to
; the end of its CRC, unstuffed, MSB first, with 1s in front to make whole bytes
; (pemu.can.tx_command). The program skips the 1s, waits for the bus to be
; idle, then sends the frame, stuffing a bit after every five equal ones. It
; reads back each 1 it sends: a 0 means another node won the arbitration, and
; it stops. It raises flag 0 when the frame went and was acknowledged, flag 1
; when nobody acknowledged it, and flag 2 when it lost; then it waits for the
; next frame. (It reports a frame sent once it is acknowledged, before the EOF:
; an error flag from another node during the EOF is not seen.) Sending it again is up to the host. Queue each byte before the
; one before it has gone.
;
; Timing: 25 ticks a bit (1 Mbit/s at 50 MHz with clkdiv 2). The comments give
; each instruction's tick from s, where the bit goes onto the bus; a 1 is read
; back at s+15. `watch TXING` is a delay of 13 ticks (the timeout): TXING does
; not change while a frame goes out.
;
; Wiring: TX drives the bus (an open-drain uio pin; the bus itself, or a
; transceiver's TXD with a pull-up), RX is the bus as seen. TXING, the side-set
; pin, is high while it sends, so that this node's receiver does not
; acknowledge its own frame.

.clkdiv 2
.order msb
.timeout 13
.define RX uio0
.define TX uio0
.define TXING uio1
.opendrain TX
.side TXING

tnew:   pull              side low      ; the frame's length in bytes, less one
        mov isr, osr                    ; the bytes after the first
        pull                            ; the first: 1s, then the SOF
        set x, 7
tskip:  jmp osr, tskip1                 ; a 1 in front: not sent
        jmp tidle                       ; the SOF: X is the bits after it
tskip1: jmp xdec, tskip

; Wait for the bus to be idle: 10 bit times recessive, then half a bit more
; looking for another node's SOF (tidle, in the bit loop below for the layout). If one comes, start with it,
; two ticks behind; if none, start, which is in the third bit of the
; intermission after a frame, where the standard lets a node start.
tidl3:  jmp pin RX, tz1                 ; t+2  still idle: start (the SOF at t+3)
tidl2:  jmp pin RX, tidl                ; recessive: count on
        jmp tidle                       ; dominant: start again

; Each bit. Y counts the equal bits still allowed before a stuff bit.
tmore:  mov isr, x                      ; s+19
        pull                            ; s+20  the next byte
tbyte:  set x, 7                        ; s+21
tbit:   jmp yz, tstuff                  ; s-3   five equal bits: a stuff bit first
        jmp osr, tone                   ; s-2
        jmp pin TX, tz1                 ; s-1   a 0 after a 1
        pin low, TX                     ; s     a 0 after a 0
        jmp ydec, tz                    ; s+1   (Y is not 0 here)
tidle:  set y, 127                      ;       the idle wait: 128 polls of 2 ticks
tidl:   jmp ydec, tidl2
        watch RX                        ;       half a bit more: another node's SOF?
        jmp timeout, tidl3              ; d+1 | t+1  none
tz1:    pin low, TX                     ; s     a 0 after a 1, or the SOF
        set y, 4          side high     ; s+1   (TXING is high from the SOF on)
tz:     watch TXING                     ; s+2
        jmp tend                        ; s+15
tone:   jmp pin TX, to1                 ; s-1   a 1 after a 1
        pin high, TX                    ; s     a 1 after a 0: let go
        set y, 4                        ; s+1
to:     watch TXING                     ; s+2
        jmp pin RX, tend                ; s+15  still recessive?
        jmp tlost                       ; s+16  no: another node's 0 won
to1:    pin high, TX                    ; s
        jmp ydec, to                    ; s+1

tend:   jmp xdec, tnext                 ; s+16  more bits in this byte
        mov x, isr                      ; s+17
        jmp xdec, tmore                 ; s+18  more bytes
        jmp tdone                       ; s+19
tnext:  mov y, y          [3]           ; s+17
        jmp tbit                        ; s+21

tstuff: mov y, y          [1]           ; s-2
        pin toggle, TX                  ; s     the opposite of the last bit
        set y, 4                        ; s+1
        watch TXING       [6]           ; s+2
        jmp tbit                        ; s+21

; After the CRC: a stuff bit if it ends in five equal bits, the delimiter,
; then the ACK slot, where another node must pull the bus low.
tdone:  jmp yz, tdstuf                  ; s+20
tdel:   mov y, y          [3]           ; s+21  (from here s is the last bit)
        pin high, TX                    ; s+25  the CRC delimiter
        watch TXING       [7]           ; s+26
        watch TXING       [6]           ; s+46
        jmp pin RX, tnack               ; s+65  the ACK slot: still recessive?
        flag 0            side low      ; s+66  acknowledged
        jmp tnew
tdstuf: mov y, y          [3]           ; s+21
        pin toggle, TX                  ; s+25  the stuff bit (now s+25 is the last bit)
        watch TXING       [5]           ; s+26
        jmp tdel                        ; s+45

tnack:  flag 1            side low      ; nobody acknowledged it
        jmp tnew
tlost:  mov x, isr        side low      ; lost: drop the rest of the frame
        flag 2
tdrain: jmp xz, tnew
        pull
        jmp xdec, tdrain
