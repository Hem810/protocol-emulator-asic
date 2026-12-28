; I2C recorder: writes down everything that happens on a bus and never touches it.
; The bus can be outside the chip or between two of its own engines.
;
; Host protocol: read the log. One event is
;   0, byte     a byte, acknowledged
;   1, byte     a byte, not acknowledged
;   2           START or repeated START
;   3           STOP
;   4, n        a START or STOP that comes next cut a byte short, with n = 7 minus
;               its whole bits, modulo 256 (255: during the ACK)
; pemu.debug turns it into events and text.
;
; It cannot hold the bus up, so the host has to keep up: at 400 kHz a byte is two
; bytes of log every 22.5 us. Only if a host finds the FIFO full can something have been lost.
;
; One tick = 20 ns (50 MHz).

.clkdiv 1
.order msb
.define SCL uio2
.define SDA uio3
.escape SDA, change             ; a wait for SCL to fall gives up when SDA moves first

; ---- between a STOP and a START: SDA falls while SCL is high
idle:   wait 1, SDA
        wait 0, SDA
        jmp pin SCL, start
        jmp idle                ; SCL was low: the bus was busy when we came

start:  set y, 2
        mov isr, y
        push
        set x, 7
        wait 0, SCL escape high

; ---- a bit: SDA while SCL is high. If it moves then, it was no bit
bit:    wait 1, SCL
        in SDA
        jmp pin SDA, one
        wait 0, SCL escape high
        jmp next
one:    wait 0, SCL escape low
next:   jmp xdec, bit           ; after the eighth, x is 255

; ---- the ninth clock: the ACK first, then the byte
        mov y, isr
        mov isr, osr            ; clear: nothing ever goes into the OSR
        wait 1, SCL
        in SDA
        push
        mov isr, y
        push
        jmp pin SDA, nack
        wait 0, SCL escape high
        jmp byte
nack:   wait 0, SCL escape low
byte:   set x, 7
        jmp bit

; ---- SDA moved while SCL was high
change: set y, 7
        jmp xney, cut           ; not on the first clock of a byte
which:  jmp pin SDA, stop
        jmp start
cut:    set y, 4
        mov isr, y
        push
        mov isr, x
        push
        jmp which
stop:   set y, 3
        mov isr, y
        push
        jmp idle
