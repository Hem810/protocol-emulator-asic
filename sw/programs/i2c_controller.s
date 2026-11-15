; I2C controller: START, repeated START, STOP, write, read, clock stretching.
; One tick = 1 us (50 MHz / 50). One bit = 10 ticks = 100 kHz, standard mode.
; For fast mode use .clkdiv 13 (385 kHz); every delay scales with it.
;
; SCL and SDA are open drain, so the bus needs pull-ups.
;
; Host protocol - two bytes in and two bytes out for every byte on the bus:
;   write 1: flags
;              bit 7  START (or repeated START) before this byte
;              bit 6  level for the ACK slot: 1 = release (always when
;                     writing, NACK when reading), 0 = pull low (ACK a read)
;              bit 5  STOP after this byte
;   write 2: the byte to send; 0xFF to read
;   read 1:  the byte seen on the bus
;   read 2:  bit 0 = level seen in the ACK slot (1 = NACK)
;
;   While waiting for the host in the middle of a transaction, SCL is held low.

.clkdiv 50
.order msb
.define SCL uio2
.define SDA uio3
.opendrain SCL SDA
.side SCL

next:   pull                            ; flags
        jmp osr, start                  ; bit 7: START first
byte:   mov y, osr      side low        ; park the other flags; SCL low
        pull                            ; the byte for the bus
        set x, 7
bit:    out SDA                   [1]   ; SCL is low: next level onto SDA
        wait 1, SCL     side high [3]   ; SCL high, once any stretching ends
        in SDA          side low  [1]   ; sample, then SCL low
        jmp xdec, bit
        push                            ; read 1: the byte seen on the bus
        mov osr, y
        out SDA                   [1]   ; ACK slot: bit 6 onto SDA
        wait 1, SCL     side high [3]
        in SDA          side low  [1]
        push                            ; read 2: ACK level in bit 0
        jmp osr, stop                   ; bit 5: STOP
        jmp next
start:  pin high, SDA             [1]   ; release SDA (matters for a repeated START)
        wait 1, SCL     side high [4]
        pin low, SDA              [3]   ; START: SDA falls while SCL is high
        jmp byte
stop:   pin low, SDA              [1]
        wait 1, SCL     side high [3]
        pin high, SDA             [4]   ; STOP: SDA rises while SCL is high
        jmp next
