; I2C target (the device end) at address ADDR.
;
; Host protocol:
;   read   the bytes the controller writes to the device, in order
;   write  the bytes the controller will read from the device, in order
; If the host is slow either way, the target holds SCL low (clock stretching)
; until it has room or data, so nothing is lost and nothing is made up.
;
; One tick = 40 ns (50 MHz / 2), which is short next to anything on the bus,
; so the program reacts in time. SCL and SDA are open drain.
;
; This program is 53 instructions; the chip holds 64.

.clkdiv 2
.order msb
.define SCL  uio2
.define SDA  uio3
.define ADDR 0x50
.opendrain SCL SDA
.escape SDA, change             ; a wait below can give up when SDA changes

; ---- wait for a START: SDA falls while SCL is high
idle:   wait 1, SDA
        wait 0, SDA
        jmp pin SCL, addr
        jmp idle                ; SCL was low: only data changing

; ---- the address: seven bits, compared with ADDR
addr:   wait 0, SCL
        set x, 0
        mov isr, x              ; clear, so only the address ends up in it
        set x, 6
abit:   wait 1, SCL
        in SDA
        wait 0, SCL
        jmp xdec, abit
        mov x, isr
        set y, ADDR
        jmp xney, idle          ; not ours: wait for the next START
        wait 1, SCL             ; the read/write bit
        jmp pin SDA, read

; ---- the controller writes to us
        wait 0, SCL
ack:    pin low, SDA      [7]   ; ACK, set up 320 ns before...
        pin high, SCL           ; ...the clock is released, if we were holding it
        wait 1, SCL
        wait 0, SCL
        pin high, SDA
        set x, 7
dbit:   wait 1, SCL
        in SDA
        jmp pin SDA, one
        wait 0, SCL escape high ; SDA rising while SCL is high is a STOP
        jmp next
one:    wait 0, SCL escape low  ; SDA falling while SCL is high is a START
next:   jmp xdec, dbit
        pin low, SCL            ; hold the clock until the host has room
        push
        jmp ack

; ---- SDA changed while SCL was high
change: jmp pin SDA, idle       ; it rose: STOP
        jmp addr                ; it fell: repeated START

; ---- the controller reads from us
read:   wait 0, SCL
        pin low, SDA      [7]   ; ACK the address
        wait 1, SCL
        wait 0, SCL
rbyte:  pin low, SCL            ; hold the clock until the host has given us a byte
        pull
        set x, 7
rbit:   out SDA           [7]   ; next bit, set up 320 ns before...
        pin high, SCL           ; ...the clock is released, if we were holding it
        wait 1, SCL
        wait 0, SCL
        jmp xdec, rbit
        pin high, SDA           ; release SDA for the controller's answer
        wait 1, SCL
        jmp pin SDA, idle       ; NACK: it wants no more
        wait 0, SCL
        jmp rbyte
