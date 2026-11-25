; CAN receiver (classical CAN, ISO 11898-1): standard data frames, received,
; checked and acknowledged. Written for instruction set v4 with no change to it.
; The host side is sw/pemu/can.py; can_tx.s is the transmitter, on another engine.
;
; It pushes each frame in pieces as it arrives (pemu.can.Receiver puts them
; together): SOF and ID10-ID5; ID4-ID0 and RTR; ...d3; d2-d0; the data bytes;
; CRC14-CRC7; CRC6-CRC0. Then it raises flag 0 for a good frame, flag 1 for one
; it dropped for an error (after an error flag on the bus), or flag 2 for an
; extended or remote frame, which it skips without a word.
;
; The host must put one byte, 0x01, in this engine's TX FIFO before starting
; it, and leave it there: PEEK reads it as a constant.
;
; Timing: 25 ticks a bit (1 Mbit/s at 50 MHz with clkdiv 2). The comments give
; each instruction's tick from the start of the bit: d where a WATCH saw the
; bit's edge, b where the bit should have started when it saw none.
;
; Each bit: `watch RX` looks for an edge from 4 ticks before the bit should
; start to 4 after. An edge restarts the bit timing there (a resynchronisation,
; on either edge: the standard uses only recessive-to-dominant ones); none
; leaves it alone. Then `in RX` samples the bit 7 ticks in, which also feeds it
; to the CRC. Y counts equal bits: a sixth is a stuff error, and an edge after
; five is a stuff bit, dropped.
;
; The bits come in chunks of up to 8. OSR holds a 1 that comes out with a
; chunk's last bit; a chunk of the header has a second 1 just below it, a chunk
; of data does not. A header chunk ends at a handler chosen by X: 0 to 6, down
; the chain at rhdr. In the data, X counts the 8-bit chunks still to come.
;
; Wiring: RX is the bus as seen (a transceiver's RXD, or a uio pin that is
; also the bus). TX drives the bus for the acknowledgement and error flags: an
; open-drain uio pin, the same pin as RX when the chip is on the bus itself.
; TXING is high while this node's own transmitter sends: a node does not
; acknowledge its own frame.

.clkdiv 2
.order msb
.timeout 9                      ; a watch covers 9 ticks: 4 either side of a bit edge
.crc 0x4CD1, 0                  ; CAN's CRC15, bit-reversed; a good frame leaves 0
.define RX uio0
.define TX uio0
.define TXING uio1
.opendrain TX

; --- waiting for the bus to go idle, then a SOF. A frame stays recessive for at
; most 8 bits (its ACK delimiter and EOF), and frames are at least 10 apart, so
; 9.6 bit times of recessive bus is the end of one.
ridle:  crc zero
        set x, 3                ; the first chunk: SOF and ID10-ID5, 7 bits
        mov osr, x
ridle2: set y, 59               ; 60 polls of 4 ticks: 9.6 bit times
ridl:   jmp pin RX, ridl2
        jmp ridle2              ; dominant: start again
ridl2:  mov y, y          [1]
        jmp ydec, ridl
rwait:  wait 0, RX              ; s    the SOF's falling edge: hard synchronisation
        set x, 2                ; s+1  ... then E7
        jmp rnew                ; s+2

; --- each bit
rpad:   mov y, y          [7]   ; s+10
rpad2:  mov y, y          [2]   ; s+18
rbit:   watch RX                ; s+21 = b-4 to b+4
        jmp timeout, rsame      ; d+1 | b+5
        jmp yz, rstuff          ; d+2  an edge after five equal bits: a stuff bit
rnew:   set y, 4          [3]   ; d+3  a run of one
rin:    in RX                   ; d+7 | b+7  the bit
        jmp osr, rend           ; s+8  the last of a chunk?
        jmp rpad                ; s+9
rsame:  jmp ydec, rin           ; b+6  one more equal bit
        jmp rflag               ; b+7  a sixth: a stuff error
rstuff: set y, 4          [7]   ; d+3  drop it; it starts a run
        mov y, y          [5]   ; d+11
        jmp rpad2               ; d+17

; --- the end of a chunk
rend:   jmp osr, rhdr           ; s+9  a header chunk?
        push                    ; s+10 a data byte, or CRC14-CRC7
        jmp xdec, rdata         ; s+11 more to come
        set x, 3                ; s+12 the last 7 bits of the CRC
        mov osr, x              ; s+13
        set x, 6          [2]   ; s+14 ... then EEND
        jmp rpad2               ; s+17
rdata:  peek              [4]   ; s+12 the next 8 bits (OSR = 0x01)
        jmp rpad2               ; s+17

rhdr:   jmp xdec, rh1           ; s+10  X = 0:
E16:    push                    ; s+11  after r0, d3 (the 16th bit)
        set x, 0                ; s+12
        mov isr, x              ; s+13  from here the ISR holds d2-d0: the byte count
        set x, 48               ; s+14  3 bits
        mov osr, x              ; s+15
        jmp pin RX, e16big      ; s+16  d3: 8 bytes
        set x, 4          [2]   ; s+17  ... then E19
        jmp rbit                ; s+20
e16big: set x, 5          [2]   ; s+17  ... then E19_8
        jmp rbit                ; s+20
rh1:    jmp xdec, rh2           ; s+11  X = 1:
E13:    push                    ; s+12  after ID4-ID0, RTR
        jmp pin RX, rskip       ; s+13  RTR (or SRR): remote, or extended
        set x, 96               ; s+14  1 bit
        mov osr, x              ; s+15
        jmp osr, e13a           ; s+16  (a 0 out: the 1 is now at the top)
e13a:   set x, 3          [2]   ; s+17  ... then E14
        jmp rbit                ; s+20
rh2:    jmp xdec, rh3           ; s+12  X = 2:
E7:     push                    ; s+13  after SOF, ID10-ID5
        set x, 6                ; s+14  6 bits
        mov osr, x              ; s+15
        set x, 1                ; s+16  ... then E13
        jmp rpad2               ; s+17
rh3:    jmp xdec, rh4           ; s+13  X = 3:
E14:    jmp pin RX, rskip       ; s+14  IDE: extended
        set x, 96               ; s+15  2 bits: r0, d3
        mov osr, x              ; s+16
        set x, 0          [2]   ; s+17  ... then E16
        jmp rbit                ; s+20
rh4:    jmp xdec, rh5           ; s+14  X = 4:
E19:    push                    ; s+15  d2-d0
        mov x, isr              ; s+16  the bytes after the first 8-bit chunk
        peek              [2]   ; s+17
        jmp rbit                ; s+20
rh5:    jmp xdec, EEND          ; s+15  X = 5:
        push                    ; s+16  E19_8
        set x, 8                ; s+17
        peek              [1]   ; s+18
        jmp rbit                ; s+20

; --- after the CRC (s is the start of its last bit)
EEND:   push                    ; s+16  CRC6-CRC0
        jmp yz, eestuf          ; s+17  five equal bits: a stuff bit follows
eecrc:  jmp crcok, eegood       ; s+18  (from here s is the bit before the delimiter)
        set x, 78               ; s+19  a bad CRC: an error flag after the ACK delimiter
        jmp eewait              ; s+20
eestuf: mov y, y          [2]   ; s+18
        watch RX                ; s+21
        jmp timeout, rflag      ; d+1   no stuff bit: a stuff error
        mov y, y          [7]   ; d+2
        mov y, y          [6]   ; d+10
        jmp eecrc               ; d+17
eegood: set x, 10               ; s+19
eedel:  jmp xdec, eedel         ; s+20
        jmp pin RX, eeack       ; s+31  the CRC delimiter must be recessive
        jmp rflag               ; s+32
eeack:  jmp pin TXING, eenack   ; s+32  our own frame: no acknowledgement
        set x, 15               ; s+33
eeack1: jmp xdec, eeack1        ; s+34
        pin low, TX             ; s+50  the ACK slot
        set x, 22               ; s+51
eeack2: jmp xdec, eeack2        ; s+52
        pin high, TX            ; s+75  (released)
eeof:   set x, 28               ; s+76
eeof1:  jmp xdec, eeof1         ; s+77
        set y, 5                ; s+106 six EOF bits must be recessive
eeof2:  jmp pin RX, eeof3       ; s+106+25k
        jmp rflag               ;       a dominant bit: someone's error flag
eeof3:  set x, 21
eeof4:  jmp xdec, eeof4
        jmp ydec, eeof2
        flag 0                  ; s+256 a good frame
        crc zero
        set x, 3                ;       the next frame's first chunk
        mov osr, x
        set x, 57               ;       the last EOF bit and two of the intermission
eeof5:  jmp xdec, eeof5
        jmp rwait
eenack: set x, 40               ; s+33
eenac1: jmp xdec, eenac1        ; s+34
        jmp eeof                ; s+75
eewait: jmp xdec, eewait        ; s+21
        jmp rflag               ; s+100

; --- errors
rskip:  flag 2                  ; not a standard data frame: wait for it to end
        jmp ridle
rflag:  flag 1                  ; send an error flag: 7 dominant bits
        pin low, TX
        set x, 19
rflag1: mov y, y          [7]
        jmp xdec, rflag1
        pin high, TX
        jmp ridle
