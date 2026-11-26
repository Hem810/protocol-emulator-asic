; Low-speed USB device (1.5 Mbit/s): the engine that answers the host. It
; follows the bits that usb_dev_rx.s decodes, on another engine, and answers
; within the 6.5 bit times USB allows, too soon for the chip's host: an ACK for
; a SETUP or OUT's data with a good CRC16, and for an IN to its address either
; the packet the chip's host armed for that endpoint or a NAK. The host side is
; sw/pemu/usb_dev.py.
;
; From the host:
;   first     the device address shifted left once (0 until SET_ADDRESS)
;   then      armed packets: a header byte, bit 0 the endpoint (0 or 1), then
;             the packet as bits to send, SYNC first, with the bit stuffing
;             already in: each byte holds 1-7 bits, the first in bit 0, and a 1
;             above the last; a 0 byte ends the packet. The next IN to that
;             endpoint takes it. Changing the address means restarting this
;             engine with the new one.
;
; To the host, one byte per packet the receiver passes on:
;   0-3       a token: 0 not for this device (or its CRC5 was bad); 1 a SETUP
;             or OUT for it, so the data packet after it gets an ACK if its
;             CRC16 is good; 2 an IN for it, answered with a NAK; 3 an IN
;             for it, answered with the armed packet
;   32-127    anything else: 127 less the number of bits after the PID, so
;             the receiver gave the host the PID and (127 - n) / 8 more bytes
;
; It checks a token's address and its CRC5 (with the CRC unit), and takes
; bit 0 of the endpoint number to choose between endpoints 0 and 1; the others
; do not exist.
;
; Clock 48 MHz, 32 ticks a bit. EXPECT, the side pin, is high from a SETUP or
; OUT for this device until the packet after it.

.clkdiv 1
.order lsb
.timeout 80                     ; longer than the 64 ticks around a stuffed bit
.crc 0x14, 0x06                 ; USB CRC5, and what a good token's 16 bits leave
.define DP uio0
.define DM uio1
.define PKT uio2                ; from usb_dev_rx.s; raised here while sending
.define STB uio3                ; from usb_dev_rx.s
.define DBIT uio4               ; from usb_dev_rx.s
.define EXPECT uio5
.side EXPECT

        pull                    ; the address, shifted left once
        mov y, osr  side low
        wait 0, PKT             ; not part way through a packet
idle:   wait 1, PKT             ; the receiver has seen a SYNC
        set x, 7
pid:    watch STB
        jmp timeout, quiet      ; no whole PID: nothing to report
        in DBIT
        jmp xdec, pid
        mov osr, isr
        jmp osr, pid1           ; PID bit 0
other:  set x, 127              ; not a token: count the bits after the PID
bits:   watch STB
        jmp timeout, dend
        jmp xdec, bits
dend:   wait 0, PKT             ; DBIT now says whether the CRC16 was good
        mov isr, x              ; the event, pushed once any answer has gone
        jmp pin EXPECT, dexp
        jmp report
dexp:   jmp pin DBIT, ack
        mov y, y  side low      ; the data had a bad CRC: no handshake
        jmp report
ack:    set x, 105  side low    ; the ACK, 0xD2, after its first bit: 0x69
        mov osr, x
        jmp hs
quiet:  wait 0, PKT
        jmp idle
pid1:   jmp osr, other          ; bit 1: data, or a handshake
        jmp osr, pid2
        jmp osr, pidin          ; 1001: IN
        mov y, y  side high     ; 0001: OUT
        jmp tok
pid2:   jmp osr, setup
        set x, 127  side low    ; 0101: SOF, never sent to low speed: count it
        jmp bits
setup:  mov y, y  side high     ; 1101: SETUP
        jmp tok
pidin:  mov y, y  side low
tok:    set x, 0
        mov isr, x
        crc ones
        set x, 6
addr:   watch STB               ; seven address bits into an empty ISR: the
        jmp timeout, short1     ; address shifted left once
        in DBIT
        jmp xdec, addr
        mov x, isr
        jmp xney, notus
        watch STB               ; bit 0 of the endpoint
        jmp timeout, short1
        in DBIT
        set x, 7
        jmp pin DBIT, ep1
ep0:    watch STB               ; the rest of the endpoint, and the CRC5
        jmp timeout, short2
        in DBIT
        jmp xdec, ep0
        jmp crcok, ok0
        jmp none
ok0:    jmp pin EXPECT, setout  ; a SETUP or OUT to endpoint 0
        jmp empty, nak
        peek
        jmp osr, nak            ; armed for endpoint 1
        jmp serve
ep1:    watch STB
        jmp timeout, short2
        in DBIT
        jmp xdec, ep1
        jmp crcok, ok1
        jmp none
ok1:    jmp pin EXPECT, none    ; a SETUP or OUT to endpoint 1, which has none
        jmp empty, nak
        peek
        jmp osr, serve
nak:    set x, 2
        jmp fin
serve:  set x, 3
        jmp fin
setout: set x, 1
        jmp fin
short1: set x, 127  side low    ; a token cut short: fewer than 8 bits after the PID
        jmp dend
short2: set x, 119  side low    ; 8 to 15
        jmp dend
notus:  watch STB               ; another device's: follow it to the end
        jmp timeout, short1
        set x, 7  side low
nbits:  watch STB
        jmp timeout, short2
        jmp xdec, nbits
none:   set x, 0  side low
fin:    watch STB               ; a token is three bytes: is there more?
        jmp timeout, fin2
        set x, 110  side low    ; yes: count its bits instead, 17 so far
        jmp bits
fin2:   wait 0, PKT
        mov isr, x
        jmp xdec, fin3
        jmp report              ; 0
fin3:   jmp xdec, fin4
        jmp report              ; 1: EXPECT stays high
fin4:   jmp xdec, send          ; 3
        set x, 45               ; 2: the NAK, 0x5A, after its first bit: 0x2D
        mov osr, x

; A handshake. Every handshake PID starts with a 0; the other seven bits are
; in the OSR. No stuffing needed. The ISR holds the event meanwhile.
hs:     set x, 77               ; about 3 bit times after the EOP
hsgap:  jmp xdec, hsgap
        pin high, PKT           ; sending: the receiver leaves the bus alone
        pin low, DP             ; J
        pin high, DM
        set x, 6
hsync:  pin toggle, DP          ; u    seven 0s
        pin toggle, DM    [7]   ; u+1
        mov isr, isr      [7]   ; u+9
        mov isr, isr      [7]   ; u+17
        mov isr, isr      [5]   ; u+25
        jmp xdec, hsync         ; u+31
        set x, 6          [7]   ; u+32  the SYNC's 1
        mov isr, isr      [7]   ; u+40
        mov isr, isr      [7]   ; u+48
        mov isr, isr      [7]   ; u+56
        pin toggle, DP          ; u+64  the PID's first bit, a 0
        pin toggle, DM    [7]   ; u+65
        mov isr, isr      [7]   ; u+73
        mov isr, isr      [7]   ; u+81
        mov isr, isr      [5]   ; u+89
hbit:   jmp osr, h1             ; t0 = u+95
        pin toggle, DP          ; t1   a 0: J <-> K
        pin toggle, DM          ; t2
hcount: jmp xdec, hpad          ; t3   more bits?
        mov isr, isr      [7]   ; t4   no: the EOP at t33
        mov isr, isr      [7]   ; t12
        mov isr, isr      [7]   ; t20
        mov isr, isr      [2]   ; t28
        jmp eop                 ; t31
hpad:   mov isr, isr      [7]   ; t4
        mov isr, isr      [7]   ; t12
        mov isr, isr      [7]   ; t20
        mov isr, isr      [2]   ; t28
        jmp hbit                ; t31
h1:     mov isr, isr            ; t1   a 1: the line stays
        jmp hcount              ; t2

; The armed packet: bits from the TX FIFO.
send:   pull                    ; the header, done with
        set x, 68               ; the same
sgap:   jmp xdec, sgap
        pin high, PKT
        pin low, DP             ; J
        pin high, DM
        pull                    ; the first bits
sbit:   jmp osr, s1             ; t0
        pin toggle, DP          ; t1   a 0
        pin toggle, DM          ; t2
scount: mov x, osr              ; t3
        jmp xdec, slast         ; t4   (the OSR is never 0 here)
slast:  jmp xz, snext           ; t5   only the 1 above the bits is left
        mov isr, isr      [7]   ; t6
        mov isr, isr      [7]   ; t14
        mov isr, isr      [7]   ; t22
        mov isr, isr            ; t30
        jmp sbit                ; t31
snext:  pull                    ; t6   the next bits (the host must keep up)
        mov x, osr              ; t7
        jmp xz, send0           ; t8   a 0 byte: the end
        mov isr, isr      [7]   ; t9
        mov isr, isr      [7]   ; t17
        mov isr, isr      [5]   ; t25
        jmp sbit                ; t31
send0:  mov isr, isr      [7]   ; t9
        mov isr, isr      [7]   ; t17
        mov isr, isr      [5]   ; t25
        jmp eop                 ; t31
s1:     mov isr, isr            ; t1   a 1
        jmp scount              ; t2

eop:    mov isr, isr            ; t32
        pin low, DP             ; t33  SE0 for two bit times
        pin low, DM             ; t34
        set x, 60               ; t35
eopse0: jmp xdec, eopse0        ; t36-t96
        pin high, DM            ; t97  J for a bit time
        set x, 29               ; t98
eopj:   jmp xdec, eopj          ; t99-t128
        pin float, DP           ; t129 then let go
        pin float, DM
        pin low, PKT
report: push                    ; the event
        jmp idle
