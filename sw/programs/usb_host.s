; Low-speed USB host (1.5 Mbit/s) on D+ and D-.
; The chip does the bit level; the host does the rest (sw/pemu/usb.py).
;
; Host protocol (a command byte, then its operands):
;   0x00            keep-alive: an EOP on its own
;   0x01 n bytes    send a packet: the SYNC, the n bytes with bit stuffing, the EOP
;   0x02            receive the reply. Every byte goes to the host, the SYNC
;                   first, and flag 0 is raised at its EOP. Flag 1: no reply
;                   came within 16 bit times. Flag 2: a bit-stuffing error.
;   0x04 pid        send this handshake if the reply was a data packet (more
;                   than two bytes with the SYNC), else drop it
;   0x08            drive SE0, a bus reset, until the next command
; Queue each command before the one in front of it ends, and read replies as
; they come: a data packet is more than a FIFO. The handshake must follow the
; reply within 7.5 bit times, too soon for the host, so the chip answers it.
; The CRC is the host's to check, after the chip has acknowledged the packet.
;
; Clock 48 MHz, so a tick is 1/24 us and a bit is 16 ticks. The comments give
; each instruction's tick within the bit.
;
; Sending: a 0 bit changes the line (J <-> K, both lines at once give or take
; a tick), a 1 leaves it, and a 0 is stuffed after six 1s in a row (Y counts
; them down). The SYNC is the byte 0x80, made on the chip.
;
; Receiving: the line is J or K, and the code for each watches the other line
; for a change in a window of nine ticks around each bit boundary. A change is
; a 0 and sets the bit timing afresh; none is a 1. So the other end's clock may
; be off, and the time from one transition to the next may be off by 3 to 4
; ticks (125-165 ns): more than the 95 ns a low-speed device is allowed, about
; the 152 ns a host must take from a device behind a hub. An SE0 in the middle
; of a bit is the EOP. X counts the bits of a byte and Y the 1s. The OSR holds
; a 1 that comes out after two bytes, so at the EOP it is 0 after a data
; packet and not after a handshake: it goes to Y for the HANDSHAKE command.
;
; Wire D+ and D- through 27 ohm resistors, with 15k pull-downs on both.

.clkdiv 2
.order lsb
.define DP uio0
.define DM uio1

idle:   pull                    ; a command
        jmp osr, packet         ; 0x01
        jmp osr, recv           ; 0x02
        jmp osr, hshake         ; 0x04
        jmp osr, reset          ; 0x08
eop:    pin low, DP             ; 0x00, keep-alive; or t17 = t1 after a packet: SE0
        pin low, DM       [7]   ; t18
        mov y, y          [7]   ; t26
        mov y, y          [7]   ; t34
        mov y, y          [6]   ; t42
        pin high, DM      [7]   ; t49  J, two bit times after the SE0 began
        mov y, y          [7]   ; t57
        pin float, DP           ; t65  a bit time of J, then let go
        pin float, DM
        jmp idle
reset:  pin low, DP
        pin low, DM
        jmp idle

; --- sending
hshake: peek                    ; the PID to send
        jmp yz, hsend           ; Y is 0 after a data packet
        pull                    ; otherwise drop it
        jmp idle
hsend:  set x, 1          [7]   ; one byte; wait until 3 bit times after the
        mov y, y          [7]   ; reply's EOP before answering
        jmp send
packet: pull                    ; n
        mov x, osr
send:   pin low, DP             ; drive J
        pin high, DM
        set y, 0
        mov isr, y
        in DM                   ; ISR = 0x80, the SYNC: DM reads the 1 it drives
        mov osr, isr
        mov isr, x              ; bytes still to send after this one
        set x, 7
        set y, 5          [7]   ; (and a gap of 2 bit times after the last EOP)
tbit:   jmp osr, tone           ; t0
tzero:  pin toggle, DP          ; t1  a 0: J <-> K
        pin toggle, DM          ; t2
        set y, 5                ; t3
tcount: jmp xdec, tpad          ; t4  more bits in this byte?
        mov x, isr              ; t5
        jmp xdec, tmore         ; t6  more bytes?
        jmp teop                ; t7
tmore:  mov isr, x              ; t7
        pull                    ; t8  the next byte
        set x, 7          [5]   ; t9
        jmp tbit                ; t15
tone:   jmp ydec, tone2         ; t1  a 1: the line stays
        mov y, y          [7]   ; t2  the sixth 1 in a row: stuff a 0
        mov y, y          [5]   ; t10
        jmp tzero               ; t16 = t0 of the stuffed bit
tone2:  mov y, y                ; t2
        jmp tcount              ; t3
tpad:   mov y, y          [7]   ; t5
        mov y, y          [1]   ; t13
        jmp tbit                ; t15
teop:   mov y, y          [7]   ; t8
        jmp eop                 ; t16

; --- receiving
recv:   set y, 4
        mov osr, y              ; the handshake marker
        set x, 127              ; 128 tries of 2 ticks: 16 bit times
rwait:  jmp pin DP, rsync       ; K: the SYNC has started
        jmp xdec, rwait
        flag 1                  ; no reply
        set y, 1
        jmp idle
rsync:  set x, 6                ; e+1  the SYNC's first bit was a 0
        set y, 6                ; e+2
        in DM             [6]   ; e+3  a 0
        jmp pollk               ; e+10: a tick early, as the change was seen
                                ; by polls 2 ticks apart

; Each path below starts at "e+1", the tick after the one that saw a change, or
; at "b+5", five ticks after a boundary with no change, and reaches the window
; for the next boundary at e+12 or b+12: nine polls from 4 ticks before it.
tok:    jmp yz, kstuff          ; e+1  after six 1s this 0 is stuffing
        set y, 6                ; e+2
        in DM                   ; e+3  a 0 (DM is low in K)
        jmp xdec, kmore         ; e+4
        jmp osr, kpush          ; e+5  a byte: shift the marker
kpush:  push                    ; e+6
        set x, 7          [3]   ; e+7
        jmp pollk               ; e+11
kstuff: set y, 6          [2]   ; e+2
kmore:  mov y, y          [5]   ; e+5
        jmp pollk               ; e+11
pollk:  jmp pin DM, toj         ; b-4  K: watch for J
        jmp pin DM, toj         ; b-3
        jmp pin DM, toj         ; b-2
        jmp pin DM, toj         ; b-1
        jmp pin DM, toj         ; b
        jmp pin DM, toj         ; b+1
        jmp pin DM, toj         ; b+2
        jmp pin DM, toj         ; b+3
        jmp pin DM, toj         ; b+4
nok:    jmp ydec, nok1          ; b+5  no change: a 1. A seventh in a row is an error
        jmp stuffe              ; b+6
nok1:   in DP                   ; b+6  a 1
        jmp xdec, nok2          ; b+7
        jmp osr, nok3           ; b+8  a byte
nok3:   push                    ; b+9
        set x, 7                ; b+10
        jmp pollk               ; b+11
nok2:   jmp pin DP, nok4        ; b+8  still K? Else SE0: the EOP
        jmp rend
nok4:   mov y, y          [1]   ; b+9
        jmp pollk               ; b+11

toj:    jmp yz, jstuff          ; e+1
        set y, 6                ; e+2
        in DP                   ; e+3  a 0 (DP is low in J)
        jmp xdec, jmore         ; e+4
        jmp osr, jpush          ; e+5
jpush:  push                    ; e+6
        set x, 7          [3]   ; e+7
        jmp pollj               ; e+11
jstuff: set y, 6          [2]   ; e+2
jmore:  mov y, y          [5]   ; e+5
        jmp pollj               ; e+11
pollj:  jmp pin DP, tok         ; b-4  J: watch for K
        jmp pin DP, tok
        jmp pin DP, tok
        jmp pin DP, tok
        jmp pin DP, tok         ; b
        jmp pin DP, tok
        jmp pin DP, tok
        jmp pin DP, tok
        jmp pin DP, tok         ; b+4
noj:    jmp ydec, noj1          ; b+5
        jmp stuffe
noj1:   in DM                   ; b+6  a 1 (DM is high in J)
        jmp xdec, noj2          ; b+7
        jmp osr, noj3           ; b+8
noj3:   push                    ; b+9
        set x, 7                ; b+10
        jmp pollj               ; b+11
noj2:   jmp pin DM, noj4        ; b+8  still J? Else SE0: the EOP
        jmp rend
noj4:   mov y, y          [1]   ; b+9
        jmp pollj               ; b+11

rend:   wait 1, DM              ; the J at the end of the EOP
        mov y, osr              ; 0 after a data packet: HANDSHAKE sends
        flag 0
        jmp idle
stuffe: flag 2                  ; a bit-stuffing error: wait for the EOP, so
        set y, 1                ; that the host's next packet does not collide
serr:   jmp pin DP, serr        ; with the rest of this one
        jmp pin DM, serr
        wait 1, DM
        jmp idle
