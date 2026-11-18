; JTAG controller (the probe end): drives TCK, TMS and TDI and reads TDO.
; Bits go LSB first, as JTAG shifts them. TCK rests low between commands.
;
; Host protocol: a stream of commands. Bit 0 of the first byte says which.
;
;   bytes   first byte: (n - 1) << 1, for n = 1-128
;           then n bytes for TDI. TMS stays where it is, which is low once
;           the TAP has entered Shift-DR or Shift-IR, so send it only there.
;           Reply: n bytes of TDO.
;           A bit takes 4 ticks: 50 MHz / 4 / 4 = 3.1 MHz TCK as written,
;           12.5 MHz with .clkdiv 1.
;
;   cycles  one byte: bit 0 = 1, then up to three (TMS, TDI) pairs from
;           bit 1 up, then a 1 that marks the end. Each pair is one TCK cycle.
;           Reply: one byte, with the k TDO bits in its top k bits, the first
;           at bit 8 - k. A cycle takes 6 ticks.
;
; Everything else (moving the TAP between states, the last bit of a scan,
; which has TMS high) is built from cycles. sw/pemu/jtag.py turns IR and DR
; scans into these commands and the replies back into values.
;
; Fit a pull-up on TMS, as JTAG asks: TMS is high from the first instruction,
; so the TAP heads for Test-Logic-Reset until the host says otherwise.

.clkdiv 4
.order lsb
.define TMS uio0
.define TDI uio1
.define TDO uio2
.define TCK uio3
.side TCK

        pin high, TMS   side low
next:   pull
        jmp osr, cycles             ; bit 0 says which command
        mov y, osr                  ; bytes: number of bytes, minus one
byte:   pull
        set x, 7
bit:    out TDI         side low [1]
        in TDO          side high   ; rising edge: the TAP samples TDI, we read TDO
        jmp xdec, bit
        push            side low
        jmp ydec, byte
        jmp next
cycles: set y, 1                    ; the OSR is 1 when only the end marker is left
cyc:    mov x, osr
        jmp xney, more
        push            side low
        jmp next
more:   out TMS         side low
        out TDI
        in TDO          side high   ; rising edge
        jmp cyc
