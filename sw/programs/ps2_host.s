; PS/2 host: reads a keyboard or mouse, and sends it commands.
; The device drives the clock (10-16.7 kHz) both ways. A frame is a start bit
; (0), 8 data bits LSB first, odd parity and a stop bit (1). A tick is 1 us.
;
; Host protocol:
;   read   every byte the device sends, in order. A frame with a bad start,
;          parity or stop bit is dropped and raises flag 0.
;   write  bytes to send to the device. Each one waits until the bus is idle,
;          then holds the clock low for 108 us, pulls data low and lets the
;          device clock the byte in. Flag 1 is raised if the device does not
;          acknowledge it. A keyboard answers most commands with 0xFA.
;
; Parity is worked out on the chip, both ways, by counting the 1 bits down in
; Y from 1: bit 0 of Y is then the odd-parity bit of what has been counted.
;
; A released line takes microseconds to rise through its pull-up, so the
; program never reads back a line it has just let go of: it waits for it to
; read high, or takes the bit from the OSR instead.
;
; While a received byte waits for room in the FIFO the clock is held low, which
; tells the device to keep its next byte, so nothing is lost if the host is slow.
;
; PS/2 devices run at 5 V with open-drain lines: put a level shifter and the
; pull-ups on a Pmod.

.clkdiv 50
.order lsb
.define CLK  uio0
.define DATA uio1
.opendrain CLK DATA

        pin high, CLK
        pin high, DATA
idle:   jmp empty, look         ; a byte to send?
        jmp send
look:   jmp pin CLK, idle       ; no: has the device started a frame?
; --- receive. The start bit's clock is low now.
        set x, 8                ; the start bit and 8 data bits; the start bit
        set y, 1                ; ends up shifted out of the ISR
rbit:   wait 0, CLK
        in DATA
        jmp pin DATA, rone
        jmp rnext
rone:   jmp ydec, rnext         ; count a 1
rnext:  wait 1, CLK
        jmp xdec, rbit
        wait 0, CLK             ; the parity bit
        jmp pin DATA, rpone
        jmp rpar
rpone:  jmp ydec, rpar
rpar:   mov osr, y              ; bit 0: 1 if the start bit, data and parity are wrong
        wait 1, CLK
        wait 0, CLK             ; the stop bit
        jmp pin DATA, rstop
        flag 0
        jmp rend
rstop:  jmp osr, rbad
        wait 1, CLK             ; the frame is over
        pin low, CLK            ; hold the device off until the FIFO has room
        push
        pin high, CLK
        jmp rend
rbad:   flag 0
rend:   wait 1, CLK             ; (until the clock is seen high again)
        jmp idle
; --- send
send:   pull
        pin low, CLK            ; inhibit for 108 us
        set x, 11
inhib:  mov y, y          [7]
        jmp xdec, inhib
        pin low, DATA           ; the start bit: a request to send
        pin high, CLK           ; let the device clock the rest
        wait 1, CLK
        set x, 7
        set y, 1
sbit:   wait 0, CLK             ; the device wants the next bit
        jmp osr, sone           ; (not out DATA: a released line reads low
        pin low, DATA           ; until it has risen, so reading it back
        jmp snext               ; would miscount the parity)
sone:   pin high, DATA
        jmp ydec, snext         ; count a 1
snext:  wait 1, CLK             ; it reads the bit while the clock is high
        jmp xdec, sbit
        wait 0, CLK
        mov osr, y
        out DATA                ; parity: bit 0 of Y
        wait 1, CLK
        wait 0, CLK
        pin high, DATA          ; the stop bit
        wait 1, CLK
        wait 0, CLK             ; the device acknowledges by holding data low
        jmp pin DATA, noack
        jmp rend
noack:  flag 1
        jmp rend
