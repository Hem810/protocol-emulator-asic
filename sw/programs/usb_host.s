; Low-speed USB host (1.5 Mbit/s) on D+ and D-, for instruction set v4.
; The chip does the bit level; the host does the rest (sw/pemu/usb.py).
;
; Host protocol (a command byte, then its operands):
;   0x00            keep-alive: an EOP on its own
;   0x01 n bytes    send a packet: the SYNC, the n bytes with bit stuffing, the EOP
;   0x02            receive the reply. Every byte goes to the host, the SYNC
;                   first, and flag 0 is raised at its EOP. Flag 1: no reply
;                   came within 16 bit times. Flag 2: a bit-stuffing error.
;                   Flag 3: the EOP did not end within 8 bit times, so the
;                   device has gone.
;   0x04 pid        send this handshake if the reply was a data packet with a
;                   good CRC, else drop it
;   0x08            drive SE0, a bus reset, until the next command
; Queue each command before the one in front of it ends, and read replies as
; they come: a data packet is more than a FIFO. The handshake must follow the
; reply within 7.5 bit times, too soon for the host, so the chip answers it,
; and checks the CRC first: a damaged packet is not acknowledged, so the
; device sends it again.
;
; Clock 48 MHz and a tick per clock, so a bit is 32 ticks. The comments give
; each instruction's tick within the bit.
;
; Sending: a 0 bit changes the line (J <-> K, both lines at once give or take
; a tick), a 1 leaves it, and a 0 is stuffed after six 1s in a row (Y counts
; them down). The SYNC is the byte 0x80, made on the chip.
;
; Receiving: one loop, whatever the line state. `watch DP` waits for D+ to
; change, from 10 ticks before the next bit boundary to 10 after it. A change
; is a 0, and the bit timing starts again from it; no change is a 1, and
; `in timeout` shifts in whichever it was. So the other end's clock may be off,
; and each transition up to about 10 ticks (200 ns) from where it should be. An
; SE0 (both lines low) is the EOP. X counts the bits of a byte and Y the 1s.
; The OSR holds a 1 that comes out after the second byte, the PID: the CRC
; starts there, and at the EOP `jmp crcok` says whether the packet is good.
;
; Wire D+ and D- through 27 ohm resistors, with 15k pull-downs on both.

.clkdiv 1
.order lsb
.timeout 21                     ; a watch covers 21 ticks: 10 either side of a boundary
.crc 0xA001, 0xB001             ; USB CRC16, and what a good packet leaves
.define DP uio0
.define DM uio1

idle:   pull                    ; a command
        jmp osr, packet         ; 0x01
        jmp osr, recv           ; 0x02
        jmp osr, hshake         ; 0x04
        jmp osr, reset          ; 0x08
eop:    pin low, DP             ; 0x00, keep-alive; or t33 = t1 after a packet: SE0
        pin low, DM             ; t34
        set x, 60               ; t35
eopse0: jmp xdec, eopse0        ; t36-t96
        pin high, DM            ; t97  J, two bit times after the SE0 began
        set x, 29               ; t98
eopj:   jmp xdec, eopj          ; t99-t128
        pin float, DP           ; t129 a bit time of J, then let go
        pin float, DM
        jmp idle
reset:  pin low, DP
        pin low, DM
        jmp idle

; --- sending
hshake: peek                    ; the PID to send
        jmp yz, hsend           ; Y is 0 after a good data packet
        pull                    ; otherwise drop it
        jmp idle
hsend:  set x, 30               ; wait until about 2.7 bit times after the
hwait:  jmp xdec, hwait         ; reply's EOP before answering
        set x, 1                ; one byte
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
        set x, 23               ; a gap of 2.5 bit times after the last EOP
sgap:   jmp xdec, sgap
        set x, 7
        set y, 5          [7]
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
        set x, 7          [7]   ; t9
        mov y, y          [7]   ; t17
        mov y, y          [5]   ; t25
        jmp tbit                ; t31
tone:   jmp ydec, tone2         ; t1  a 1: the line stays
        mov y, y          [7]   ; t2  the sixth 1 in a row: stuff a 0
        mov y, y          [7]   ; t10
        mov y, y          [7]   ; t18
        mov y, y          [5]   ; t26
        jmp tzero               ; t32 = t0 of the stuffed bit
tone2:  mov y, y                ; t2
        jmp tcount              ; t3
tpad:   mov y, y          [7]   ; t5
        mov y, y          [7]   ; t13
        mov y, y          [7]   ; t21
        mov y, y          [1]   ; t29
        jmp tbit                ; t31
teop:   mov y, y          [7]   ; t8
        mov y, y          [7]   ; t16
        mov y, y          [7]   ; t24
        jmp eop                 ; t32

; --- receiving
recv:   set y, 2
        mov osr, y              ; the PID marker
        set x, 127              ; 128 tries of 4 ticks: 16 bit times
rwait:  jmp pin DP, rsync       ; K: the SYNC has started
        mov y, y          [1]
        jmp xdec, rwait
        flag 1                  ; no reply
        set y, 1
        jmp idle
rsync:  set x, 6                ; e+1  the SYNC's first bit was a 0
        set y, 6                ; e+2
        in DM             [7]   ; e+3  a 0 (DM is low in K)
        mov y, y          [7]   ; e+11
        jmp rbit                ; e+19: the next watch starts 10 ticks before the next boundary

; Each bit: a change seen at tick d, or none by b+10, b being where the bit
; boundary should be. Both paths reach the shared part at d+13 or b+13, 9
; ticks before the next watch starts at b+22 (10 before the next boundary).
rbit:   watch DP                ; from b-10
        jmp timeout, rone       ; d+1, or b+11 when it gave up
        jmp yz, rstuff          ; d+2  a change after six 1s is a stuffed 0
        set y, 6          [7]   ; d+3
        mov y, y          [1]   ; d+11
rbody:  jmp pin DP, rk          ; c    K?
        jmp pin DM, rok         ; c+1  J?
        jmp rend                ; c+2  neither: SE0, the EOP
rk:     jmp rok                 ; c+1
rok:    in timeout              ; c+2  the bit: 1 if nothing changed
        jmp xdec, rnext         ; c+3
        jmp osr, rpid           ; c+4  a byte
        push                    ; c+5
        set x, 7          [1]   ; c+6
        jmp rbit                ; c+8
rpid:   crc ones                ; c+5  the PID is in: the CRC starts here
        push                    ; c+6
        set x, 7                ; c+7
        jmp rbit                ; c+8
rnext:  mov y, y          [3]   ; c+4
        jmp rbit                ; c+8
rone:   jmp ydec, rbody         ; b+12 a 1; a seventh in a row is an error
        jmp stuffe              ; b+13
rstuff: set y, 6          [7]   ; d+3  drop the stuffed bit
        mov y, y          [7]   ; d+11
        mov y, y          [1]   ; d+19
        jmp rbit                ; d+21

stuffe: flag 2                  ; a bit-stuffing error: wait for the EOP, so
        crc zero                ; that the host's next packet does not collide
serr:   jmp pin DP, serr        ; with the rest of this one (and the CRC
        jmp pin DM, serr        ; cannot pass)
rend:   set x, 127              ; the J at the end of the EOP, within 8 bit
rendw:  jmp pin DM, rendj       ; times; a bus left in SE0 has lost its
        jmp xdec, rendw         ; device, which leaves it to the pull-downs
        flag 3
        jmp rbad
rendj:  jmp crcok, rgood        ; a data packet with a good CRC
rbad:   set y, 1                ; anything else gets no handshake
        flag 0
        jmp idle
rgood:  set y, 0
        flag 0
        jmp idle
