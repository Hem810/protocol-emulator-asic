; 10 Mbit/s Ethernet (10BASE-T), sending: one of two programs that make a
; half-duplex station; eth_rx.s is the other. The chip runs at 40 MHz, so a bit
; is 4 ticks and each half of its Manchester code is 2.
;
; TXD drives a line driver whose enable is TXEN. CRS is the Manchester decoder's
; carrier: another station is sending.
;
; Host protocol: write a whole frame to the FIFO, from the preamble to the FCS,
; every byte inverted, on the wide link and without a gap of more than 2 us
; (pemu.eth does this). The program waits for 9.7 us of quiet, sends the frame
; and its end mark, and raises flag 0. If another station starts meanwhile it
; jams for 32 bits, raises flag 1 and throws away what the host still writes,
; until the host restarts it to try again.
;
; Between frames it sends a link pulse every 15 ms, which tells the other end
; that the cable is plugged in.
;
; A bit goes out as `out` and then `pin toggle`: the bit from the OSR and then
; its opposite. A 1 on the wire is low then high, so the host's bytes are inverted.

.clkdiv 1
.order lsb
.timeout 192
.define TXD  uo0
.define TXEN uo1
.define CRS  ui2
.side TXEN

idle:   set y, 127
poll:   jmp empty, none
        jmp defer
none:   pin low, TXD      [7]   ; 18 ticks a turn, 32,768 turns: 14.7 ms
        pin low, TXD      [7]
        jmp xdec, poll
        jmp ydec, poll
        pin high, TXD side high [3]     ; a link pulse, 100 ns
        pin low, TXD side low
        jmp idle

defer:  jmp pin CRS, defer      ; two watches of 192 ticks with no carrier
        watch CRS
        jmp timeout, still
        jmp defer
still:  watch CRS
        jmp timeout, send
        jmp defer
send:   jmp pin CRS, defer
        pull

byte:   out TXD side high [1]   ; bit 0
        pin toggle, TXD   [1]
        out TXD           [1]
        pin toggle, TXD   [1]
        out TXD           [1]
        pin toggle, TXD   [1]
        out TXD                 ; bit 3
        jmp pin CRS, jam        ; someone else is sending too
        pin toggle, TXD   [1]
        out TXD           [1]
        pin toggle, TXD   [1]
        out TXD           [1]
        pin toggle, TXD   [1]
        out TXD           [1]   ; bit 6
        pin toggle, TXD
        jmp empty, last         ; no byte after this one
        out TXD                 ; bit 7
        pull
        pin toggle, TXD
        jmp byte

last:   out TXD           [1]
        pin toggle, TXD   [1]
        pin high, TXD     [7]   ; the end mark: 300 ns high
        pin high, TXD     [3]
        pin low, TXD side low
        flag 0
        jmp idle

jam:    pin toggle, TXD         ; the rest of this bit
        set x, 63               ; and 32 more
jbit:   pin toggle, TXD
        jmp xdec, jbit
        pin high, TXD     [7]
        pin high, TXD     [3]
        pin low, TXD side low
        flag 1
drain:  pull
        jmp drain
