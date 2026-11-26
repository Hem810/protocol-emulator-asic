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
; Parity is worked out on the chip, both ways, by the CRC unit: parity is a
; CRC of one bit, with the polynomial x + 1. Started from 1, every bit IN
; shifts goes into it, so it holds the odd-parity bit of the bits so far, and 0
; once a right parity bit has gone in too.
;
; A released line takes microseconds to rise through its pull-up, so the
; program never reads back a line it has just let go of: it waits for it to
; read high, or for the device's clock to rise (half a clock later).
;
; While a received byte waits for room in the FIFO the clock is held low, which
; tells the device to keep its next byte, so nothing is lost if the host is slow.
;
; PS/2 devices run at 5 V with open-drain lines: put a level shifter and the
; pull-ups on a Pmod.

.clkdiv 50
.order lsb
.crc 1, 0                       ; parity: x + 1; a right frame leaves 0
.define CLK  uio0
.define DATA uio1
.opendrain CLK DATA

        pin high, CLK
        pin high, DATA
idle:   jmp empty, look         ; a byte to send?
        jmp send
look:   jmp pin CLK, idle       ; no: has the device started a frame?
; --- receive. The start bit's clock is low now.
        crc ones
        set x, 8                ; the start bit and 8 data bits; the start bit
rbit:   wait 0, CLK             ; ends up shifted out of the ISR
        in DATA
        wait 1, CLK
        jmp xdec, rbit
        wait 0, CLK             ; the parity bit: into the CRC through the
        mov x, isr              ; ISR, which X keeps the byte from meanwhile
        in DATA
        mov isr, x
        wait 1, CLK
        wait 0, CLK             ; the stop bit
        jmp pin DATA, rstop
        jmp rbad
rstop:  jmp crcok, rgood        ; the parity
rbad:   flag 0
rend:   wait 1, CLK             ; (until the clock is seen high again)
        jmp idle
rgood:  wait 1, CLK             ; the frame is over
        pin low, CLK            ; hold the device off until the FIFO has room
        push
        pin high, CLK
        jmp rend
; --- send
send:   pull
        pin low, CLK            ; inhibit for 108 us
        set x, 11
inhib:  mov y, y          [7]
        jmp xdec, inhib
        pin low, DATA           ; the start bit: a request to send
        pin high, CLK           ; let the device clock the rest
        wait 1, CLK
        crc ones
        set x, 7
sbit:   wait 0, CLK             ; the device wants the next bit
        out DATA
        wait 1, CLK             ; it reads the bit while the clock is high
        in DATA                 ; the bit, risen by now: into the CRC
        jmp xdec, sbit
        wait 0, CLK
        jmp crcok, spzero       ; parity: what the CRC holds
        pin high, DATA
        jmp spar
spzero: pin low, DATA
spar:   wait 1, CLK
        wait 0, CLK
        pin high, DATA          ; the stop bit
        wait 1, CLK
        wait 0, CLK             ; the device acknowledges by holding data low
        jmp pin DATA, noack
        jmp rend
noack:  flag 1
        jmp rend
