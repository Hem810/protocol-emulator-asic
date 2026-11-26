; Low-speed USB device (1.5 Mbit/s), the receiver: one of two engines. The
; other, usb_dev.s, follows what this one decodes and answers the host. The
; host side is sw/pemu/usb_dev.py.
;
; It decodes every packet the USB host sends and gives the bytes after the
; SYNC to the chip's host, the PID first. It passes each bit to usb_dev.s on
; two pins: DBIT is the bit, and STB changes once it is there. PKT is high from
; the end of the SYNC to the end of the EOP; as it falls, DBIT says whether the
; packet's CRC16 was good. While PKT is high outside a packet, usb_dev.s is
; sending, and this engine leaves the bus alone.
;
; Flag 1: a bus reset (SE0 for 2.5 us or more). Flag 2: a bit-stuffing error.
;
; Clock 48 MHz and a tick per clock, so a bit is 32 ticks. Each bit: `watch DP`
; waits for D+ to change, from 8 ticks before the bit boundary to 8 after. A
; change is a 0, and the timing starts again from it; no change is a 1. The USB
; host's clock is within 0.25%, so it drifts at most a tick over the seven bits
; between two changes, and the window leaves room for each change to be up to
; about 60 ns from where it should be. X counts the bits of a byte and Y the 1s in a row; the
; OSR holds 1s that come out at the end of the SYNC and the PID.
;
; Wire D+ and D- through 27 ohm resistors, with a 1.5k pull-up on D- (a
; low-speed device); the pins between the two engines must be left unconnected.

.clkdiv 1
.order lsb
.timeout 17                     ; a watch covers 17 ticks: 8 either side of a boundary
.crc 0xA001, 0xB001             ; USB CRC16, and what a good packet leaves
.define DP uio0
.define DM uio1
.define PKT uio2                ; to usb_dev.s; usb_dev.s raises it too, while it sends
.define STB uio3                ; to usb_dev.s
.define DBIT uio4               ; to usb_dev.s
.side DBIT

        pin low, PKT            ; (the pins to usb_dev.s are outputs from the start)
idle:   jmp pin PKT, idle       ; usb_dev.s is sending
        jmp pin DP, sync        ; K: a packet starts
        jmp pin DM, idle        ; J: idle
        set x, 39               ; SE0 (or a K that came between the two checks):
se0:    jmp pin DP, sync        ; an EOP on its own, a keep-alive, or a bus
        jmp pin DM, idle        ; reset if it lasts 120 ticks
        jmp xdec, se0
reset:  flag 1                  ; (raised again every 120 ticks while it lasts)
        jmp idle

; The SYNC's first bit, a 0, began at the edge e, seen at e+1 to e+3.
sync:   set x, 3                ; e+2
        mov osr, x        [7]   ; e+3  the markers: SYNC, then PID
        set x, 6          [7]   ; e+11 seven more bits in the SYNC
        set y, 6          [3]   ; e+19
        jmp bit                 ; e+23: the next watch starts 8 ticks before e+32

; Each bit: a change seen at tick d, or none by b+8, b being where the bit
; boundary should be. Both paths reach `body` at d+14 or b+14, and the next
; watch starts at d+24 or b+24: 8 ticks before the next boundary.
pid:    push                    ; c+7  the PID: the CRC starts after it
        crc ones                ; c+8
        set x, 7                ; c+9
bit:    watch DP                ; from b-8
        jmp timeout, one        ; d+1, or b+9 when it gave up
        jmp yz, stuffed         ; d+2  a change after six 1s is a stuffed 0
        set y, 6  side low [7]  ; d+3  a 0
        mov y, y          [2]   ; d+11
body:   jmp pin DP, notse0      ; c    K?
        jmp pin DM, inbit       ; c+1  J?
        jmp eop                 ; c+2  neither: SE0, the EOP
notse0: jmp inbit               ; c+1
inbit:  in timeout              ; c+2  the bit: 1 if nothing changed
        pin toggle, STB         ; c+3
        jmp xdec, next          ; c+4
        jmp osr, marker         ; c+5  a byte
        push                    ; c+6
        set x, 7          [1]   ; c+7
        jmp bit                 ; c+9
marker: jmp pin PKT, pid        ; c+6
        pin high, PKT           ; c+7  the SYNC is over: a packet
        set x, 7                ; c+8
        jmp bit                 ; c+9
next:   mov y, y          [3]   ; c+5
        jmp bit                 ; c+9
onek:   mov y, y  side high [1] ; b+11
        jmp body                ; b+13
stuffed: jmp pin DP, stk        ; d+3  a stuffed 0 goes to K or J, not to SE0
        jmp pin DM, stj         ; d+4
        jmp stuffe              ; d+5  SE0 after six 1s: the stuffed 0 is missing
stk:    mov y, y                ; d+4
stj:    set y, 6          [7]   ; d+5  drop the stuffed bit
        mov y, y          [7]   ; d+13
        mov y, y          [1]   ; d+21
        jmp bit                 ; d+23
one:    jmp ydec, onek          ; b+10 a 1; a seventh in a row is an error

stuffe: flag 2                  ; a bit-stuffing error: the rest of the
        crc zero                ; packet is lost (and its CRC cannot pass)
serr:   jmp pin DP, serr
        jmp pin DM, serr
eop:    set x, 59               ; the J at the end of the EOP, within 120 ticks
eopw:   jmp pin DM, eopj
        jmp xdec, eopw
        jmp bad                 ; still SE0: a bus reset, which idle finds
eopj:   jmp crcok, good
bad:    pin low, PKT side low   ; tell usb_dev.s: the packet is over, and bad
        jmp idle
good:   pin low, PKT side high  ; over, and its CRC16 was good
        jmp idle
