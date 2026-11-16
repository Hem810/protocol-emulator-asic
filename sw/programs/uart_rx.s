; UART receiver, 8N1, LSB first. One bit = 8 ticks.
; 50 MHz / 54 clocks per tick / 8 ticks per bit = 115741 baud (+0.5%).
;
; Host protocol: every byte received is returned. A byte whose stop bit is low
; (a framing error) is dropped and flag 0 is set. A start bit shorter than 3
; ticks is ignored. If the host does not read fast enough the receiver stalls
; and loses bytes.
;
; Each bit is sampled 11 to 12 ticks after the start edge plus 8 per bit:
; just before the middle, which leaves room to get back for the next start bit
; when the sender is a little fast.

.clkdiv 54
.define RX ui3

idle:   wait 1, RX              ; line idle; a framing error resynchronises here
start:  wait 0, RX      [2]     ; falling edge of the start bit
        jmp pin RX, start       ; high again already: noise, not a start bit
        set x, 7        [6]
bit:    in RX           [6]     ; one data bit every 8 ticks
        jmp xdec, bit
        jmp pin RX, good        ; the stop bit must be high
        flag 0                  ; framing error: tell the host and drop the byte
        jmp idle
good:   push
        jmp start
