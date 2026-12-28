; I2C fault injector: spoils one chosen clock of someone else's transfer, once.
;
; Host protocol: write three bytes to arm it.
;   write 1: the address byte to wait for (address and read/write bit)
;   write 2: how many clocks to let pass after it: 0 is the address's ACK, 1 to 8
;            the bits of the next byte, 9 its ACK, and so on
;   write 3: 0      hold SDA low for that clock: a 1 becomes a 0, a NACK an ACK
;            n > 0  hold SCL low before that clock, for n x 257 ticks
;   flag 0:  done
;   flag 1:  the transfer ended before that clock; nothing was touched
; Until the address comes by, and after the one clock, it leaves the bus alone.
; pemu.debug builds the three bytes.
;
; An open-drain line can be pulled low but not forced high, so it cannot turn a 0
; into a 1. One tick = 40 ns (50 MHz / 2).

.clkdiv 2
.order msb
.define SCL uio2
.define SDA uio3
.opendrain SCL SDA
.escape SDA, over               ; a START or STOP while the clocks are counted

arm:    peek                    ; the address byte stays in the FIFO until it matches
        mov y, osr
idle:   wait 1, SDA
        wait 0, SDA             ; START: SDA falls while SCL is high
        jmp pin SCL, start
        jmp idle

start:  set x, 7
        wait 0, SCL
abit:   wait 1, SCL
        in SDA
        wait 0, SCL
        jmp xdec, abit
        mov x, isr
        jmp xney, idle          ; another device, or the other direction
        pull                    ; ours: drop the address byte
        pull
        mov x, osr
        jmp more

; ---- let x clocks pass
clock:  wait 1, SCL
        jmp pin SDA, one
        wait 0, SCL escape high
        jmp more
one:    wait 0, SCL escape low
more:   jmp xdec, clock

; ---- SCL has just fallen: the next clock is the one
        pull
        mov x, osr
        jmp xz, data
        pin low, SCL
        jmp xdec, hold          ; the first turn
hold:   watch SCL               ; we hold it, so it cannot change: 256 ticks
        jmp xdec, hold
        pin high, SCL
        jmp done
data:   pin low, SDA
        wait 1, SCL
        wait 0, SCL
        pin high, SDA
done:   flag 0
        jmp arm

over:   flag 1
        pull                    ; drop the third byte
        jmp arm
