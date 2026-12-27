# SPDX-License-Identifier: Apache-2.0
"""Mutation check: break the design in known ways and confirm the tests notice.

Each mutant is a small change to the RTL or to a firmware program. Firmware
mutants are run against the bus-model tests in sw/tests, host-interface mutants
against the end-to-end tests in test/, and engine mutants against the lockstep
tests in test/engine. The mutants in the modules that have formal properties
are also run against the formal checks (formal/run.py) on their own. A mutant
that survives is a gap in the tests.

Run with `make mutation`, or name the groups to run:
`python test/mutation.py firmware host engine formal`. Files are restored after every
mutant.
"""

import os
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (file, original text, replacement, what the change breaks)
RTL = [
    ("pemu_engine.v", "cfg_msb_first ? osr[7] : osr[0]", "cfg_msb_first ? osr[0] : osr[7]",
     "OUT takes the wrong end of the OSR"),
    ("pemu_engine.v", "{isr[6:0], in_src} : {in_src, isr[7:1]}", "{in_src, isr[7:1]} : {in_src, isr[7:1]}",
     "IN ignores the shift direction"),
    ("pemu_engine.v", "wire side_en = exec &&", "wire side_en = done &&",
     "side-set is skipped while stalled"),
    ("pemu_engine.v", "cfg_side_pin, side == 2'd2,", "cfg_side_pin, side == 2'd1,",
     "side-set level inverted"),
    ("pemu_engine.v", "if (cond == 5'd2) x <= x - 8'd1;", "if (cond == 5'd2 && taken) x <= x - 8'd1;",
     "xdec does not decrement on fall-through"),
    ("pemu_engine.v", "if (cond == 5'd5) osr <= osr_shifted;", "",
     "jmp osr does not consume its bit"),
    ("pemu_engine.v", "delay <= (is_jmp || escape) ? 3'd0 : dly;", "delay <= escape ? 3'd0 : dly;",
     "jmp treats condition bits as a delay"),
    ("pemu_engine.v", "delay <= (is_jmp || escape) ? 3'd0 : dly;", "delay <= is_jmp ? 3'd0 : dly;",
     "an escape keeps the wait's delay"),
    ("pemu_engine.v", "                              escape ? cfg_esc_addr :\n", "",
     "an escape falls through instead of jumping"),
    ("pemu_engine.v", "waiting && arg[6] && (level[cfg_esc_pin] == arg[5]);", "waiting && arg[6] && level[cfg_esc_pin];",
     "escape ignores the level it was given"),
    ("pemu_engine.v", "4'd6:    taken = (x != y);", "4'd6:    taken = (x == y);", "xney is inverted"),
    ("pemu_engine.v", "4'd7:    taken = !tx_valid;", "4'd7:    taken = tx_valid;", "empty is inverted"),
    ("pemu_engine.v", "if (is_pull || is_peek) osr <= tx_data;", "if (is_pull) osr <= tx_data;",
     "peek does not load the OSR"),
    ("pemu_engine.v", "assign tx_pop  = done && is_pull;", "assign tx_pop  = done && (is_pull || is_peek);",
     "peek removes the byte from the FIFO"),
    ("pemu_engine.v", "(done && is_flag) ? (4'd1 << arg[1:0]) : 4'd0;", "(done && is_flag) ? 4'd1 : 4'd0;",
     "flag always sets flag 0"),
    ("pemu_engine.v", "(pc == cfg_last) ? cfg_start : pc + 1'b1", "pc + 1'b1",
     "pc does not wrap after the last instruction"),
    ("pemu_engine.v", "(pc == cfg_last) ? cfg_start : pc + 1'b1", "(pc == cfg_last) ? 8'd0 : pc + 1'b1",
     "pc wraps to 0, not to the start"),
    ("pemu_engine.v", "      pc      <= cfg_start;", "      pc      <= 8'd0;",
     "a halted engine's pc is not at its start"),
    ("pemu_engine.v", "assign fetch_addr = run ? pc_next : cfg_start;", "assign fetch_addr = run ? pc_next : 8'd0;",
     "the first instruction is fetched from 0"),
    ("pemu_engine.v", "(in_bit != arg[7])", "(in_bit == arg[7])",
     "wait polarity inverted"),
    ("pemu_engine.v", "wr_value = !written[pin];", "wr_value = !level[pin];",
     "toggle flips the level read, not the level written"),
    ("pemu_engine.v", "float_en = pin[3];", "float_en = 1'b1;",
     "float on a uo index releases a uio pin"),
    ("pemu_engine.v", "f_oe[idx[2:0]]  = !value;", "f_oe[idx[2:0]]  = 1'b1;",
     "an open-drain pin never releases"),
    ("pemu_engine.v", "if (arg[7]) y <= {1'b0, arg[6:0]};", "if (arg[7]) y <= arg;",
     "set y leaks the register-select bit"),
    ("pemu_engine.v", "case (arg[3:2])", "case (arg[1:0])",
     "mov writes to its source"),
    ("pemu_engine.v", "assign fetch_addr = run ? pc_next :", "assign fetch_addr = run ? pc :",
     "fetch is one instruction late"),
    ("pemu_engine.v", "if (tick && delay != 3'd0)", "if (delay != 3'd0)",
     "delay counts clocks, not ticks"),
    ("pemu_fifo.v", "assign full  = count[2];", "assign full  = (count == 3'd3);",
     "FIFO holds three entries, not four"),
    ("pemu_fifo.v", "if (do_rd) rptr <= rptr + 2'd1;", "if (rd) rptr <= rptr + 2'd1;",
     "FIFO read pointer moves when empty"),
    # --- v3: the cluster around the engines
    ("pemu_cluster.v", "{(oe_any & high_any) | (~oe_any & uio_in), ui_in}", "{uio_in, ui_in}",
     "a driven pin reads the pad, not the driven level"),
    ("pemu_cluster.v", "uo_any   = uo_any | core_uo[8*i+:8];", "uo_any   = core_uo[8*i+:8];",
     "only the last engine drives the outputs"),
    ("pemu_cluster.v", "oe_any   = oe_any | core_uio_oe[8*i+:8];", "oe_any   = core_uio_oe[8*i+:8];",
     "only the last engine drives the uio pins"),
    ("pemu_cluster.v", "high_any = high_any | (core_uio_out[8*i+:8] & core_uio_oe[8*i+:8]);",
     "high_any = high_any | core_uio_out[8*i+:8];", "a pin an engine does not drive can still be pulled high"),
    ("pemu_cluster.v", ".raddr(fetch_addr[8*own+:5]),", ".raddr(fetch_addr[0+:5]),",
     "every block is read at engine 0's address"),
    ("pemu_cluster.v", "assign instr[16*e+:16] = block_rdata[16*block+:16];", "assign instr[16*e+:16] = block_rdata[16*e+:16];",
     "each engine runs from the block with its own number"),
    ("pemu_cluster.v", "always @(posedge clk) block <= fetch_addr[8*e+5+:3];", "always @(posedge clk) block <= fetch_addr[8*e+4+:3];",
     "an engine picks its block from the wrong address bits"),
    ("pemu_cluster.v", "REG_BLOCKS_HI: owner[15:8] <= bus_wdata;", "REG_BLOCKS_HI: ;",
     "blocks 4-7 stay with engine 0"),
    ("pemu_cluster.v", ".wdata({prog_hi, bus_wdata}),", ".wdata({bus_wdata, prog_hi}),",
     "instruction bytes swapped"),
    ("pemu_cluster.v", "              if (prog_we) prog_addr <= prog_addr + 8'd1;\n", "",
     "the program address never advances"),
    ("pemu_cluster.v", "assign bus_rvalid = engine_reg && bus_reg[3:0] == REG_FIFO[3:0] && rx_ready[bus_engine];",
     "assign bus_rvalid = engine_reg && bus_reg[3:0] == REG_FIFO[3:0] && rx_ready[0];",
     "a FIFO read is judged by engine 0's FIFO"),
    ("pemu_cluster.v", "assign summary    = {flagged, rx_ready};", "assign summary    = {rx_ready, flagged};",
     "SUMMARY has its halves swapped"),
    ("pemu_progmem.v", "rdata <= held_hit ? held_data : mem[raddr];", "rdata <= mem[raddr];",
     "a word written on the clock before its engine starts is fetched too late"),
    ("pemu_progmem.v", "held_hit <= we && waddr == raddr;", "held_hit <= we;",
     "any word just written is fetched in place of the one asked for"),
    ("pemu_core.v", "REG_ESC_ADDR:  cfg_esc_addr <= wdata;", "REG_ESC_ADDR:  ;",
     "the escape address is never set"),
    ("pemu_core.v", "REG_START:     cfg_start <= wdata;", "REG_START:     ;",
     "the start address is never set"),
    ("pemu_core.v", "REG_FIFO:      rdata = rx_empty ? 8'h00 : rx_head;", "REG_FIFO:      rdata = rx_head;",
     "an empty RX FIFO returns stale data"),
    ("pemu_core.v", "wire [3:0] flags_clear = (wr && reg_addr == REG_FLAGS) ? wdata[3:0] : 4'd0;",
     "wire [3:0] flags_clear = 4'd0;", "flags cannot be cleared"),
    # --- v4: WATCH, `in timeout` and the CRC
    ("pemu_engine.v", "wire       watch_seen = watching && (in_bit != watch_level);",
     "wire       watch_seen = (in_bit != watch_level);", "a watch can end on its first tick"),
    ("pemu_engine.v", "wire [7:0] watch_tick = watching ? watch_cnt + 8'd1 : 8'd1;",
     "wire [7:0] watch_tick = watching ? watch_cnt + 8'd1 : 8'd0;", "a watch waits a tick too long"),
    ("pemu_engine.v", "timed_out <= watch_end;", "timed_out <= 1'b0;", "a watch never says it gave up"),
    ("pemu_engine.v", "(watch_tick == cfg_timeout);", "(watch_tick == cfg_timeout) && (cfg_timeout != 8'd0);",
     "a timeout of 0 never gives up, not after 256 ticks"),
    # (Taking the level on every tick, not just the first, is the same thing:
    # any change ends the watch, so the level cannot move before it ends.)
    ("pemu_engine.v", "if (!watching) watch_level <= in_bit;", "if (!watching) watch_level <= 1'b0;",
     "a watch always waits for its pin to go high"),
    ("pemu_engine.v", "wire       in_src      = arg[4] ? timed_out : in_bit;", "wire       in_src      = in_bit;",
     "`in timeout` shifts the pin"),
    ("pemu_engine.v", "            crc <= crc_next;\n", "", "IN does not feed the CRC"),
    ("pemu_engine.v", "{1'b0, crc[15:1]} ^ ((crc[0] ^ in_src)", "{1'b0, crc[15:1]} ^ ((crc[15] ^ in_src)",
     "the CRC feeds back from the wrong end"),
    ("pemu_engine.v", "if (is_crc) crc <= arg[0] ? crc_ones : 16'd0;", "if (is_crc) crc <= arg[0] ? 16'hFFFF : 16'd0;",
     "`crc ones` ignores the polynomial's width"),
    ("pemu_engine.v", "4'd9:    taken = (crc == cfg_crc_check);", "4'd9:    taken = (crc == 16'd0);",
     "`jmp crcok` ignores the check value"),
    ("pemu_core.v", "REG_TIMEOUT:     cfg_timeout <= wdata;", "REG_TIMEOUT:     ;", "the timeout is never set"),
    ("pemu_core.v", "REG_CRC_CHECK_H: cfg_crc_check[15:8] <= wdata;", "REG_CRC_CHECK_H: ;",
     "the check value's high byte is never set"),
]

HOST = [
    ("pemu_core.v", "REG_STATUS:    rdata = {run, rx_level, flagged, tx_level};",
     "REG_STATUS:    rdata = {run, tx_level, flagged, rx_level};", "STATUS has the FIFO levels swapped"),
    ("pemu_core.v", "REG_STATUS:    rdata = {run, rx_level, flagged, tx_level};",
     "REG_STATUS:    rdata = {run, rx_level, 1'b0, tx_level};", "STATUS does not show that a flag is set"),
    ("pemu_core.v", "if (!rst_n || clear) flags <= 4'd0;", "if (!rst_n) flags <= 4'd0;",
     "CLEAR leaves the flags set"),
    ("pemu_core.v", ".clear(clear),\n      .wr   (wr && reg_addr == REG_FIFO),", ".clear(1'b0),\n      .wr   (wr && reg_addr == REG_FIFO),",
     "the TX FIFO ignores CLEAR"),
    ("pemu_core.v", "end else if (wr && !run) begin", "end else if (wr) begin",
     "a setting can change while its engine runs"),
    ("pemu_cluster.v", "? bus_wdata[ENGINES-1:0] : {ENGINES{1'b0}};", "? {ENGINES{1'b1}} : {ENGINES{1'b0}};",
     "CLEAR empties every engine's FIFOs"),
    ("pemu_cluster.v", "REG_CTRL: run <= (run & ~bus_wdata[7:4]) | (bus_wdata[3:0] & bus_wdata[7:4]);",
     "REG_CTRL: run <= bus_wdata[3:0];", "CTRL changes engines it does not name"),
    ("pemu_cluster.v", "REG_CTRL: run <= (run & ~bus_wdata[7:4]) | (bus_wdata[3:0] & bus_wdata[7:4]);",
     "REG_CTRL: run <= run | bus_wdata[3:0];", "an engine cannot be halted"),
    ("pemu_cluster.v", "&& have_hi && !run[prog_owner];", "&& have_hi;",
     "a running engine's program can be overwritten"),
    ("pemu_cluster.v", "wire [1:0] prog_owner = owner[2*prog_block+:2];", "wire [1:0] prog_owner = 2'd0;",
     "only engine 0's blocks are protected"),
    ("pemu_cluster.v", "      if (!bus_sel) have_hi <= 1'b0;\n", "",
     "half an instruction carries over to the next transaction"),
    ("pemu_host.v", "      if (xfer_start) sh_out <= summary;\n", "", "no SUMMARY during the command byte"),
    ("pemu_host.v", "      if (sck_fall) begin\n        if (bit_cnt == 3'd0) begin",
     "      if (sck_rise) begin\n        if (bit_cnt == 3'd0) begin", "MISO changes on the rising edge"),
    ("pemu_host.v", "    end else if (!selected) begin\n      bit_cnt  <= 3'd0;\n",
     "    end else if (!selected) begin\n", "an aborted transaction misaligns the next one"),
    ("pemu_host.v", "end else if (bus_reg != REG_FIFO && bus_reg < REG_PROG_DATA) begin", "end else if (1'b0) begin",
     "the register number never advances"),
    ("pemu_host.v", "end else if (bus_reg != REG_FIFO && bus_reg < REG_PROG_DATA) begin",
     "end else if (bus_reg < REG_PROG_DATA) begin", "FIFO does not stay put"),
    ("pemu_host.v", "bus_engine <= byte_in[6:5];", "bus_engine <= 2'd0;", "the engine bits are ignored"),
    ("project.v", "    ui_sync  <= ui_meta;", "    ui_sync  <= {ui_meta[7:3], ui_meta[1], ui_meta[2], ui_meta[0]};",
     "ui[1] and ui[2] swapped on the way in"),
    ("project.v", "    uio_sync <= uio_meta;", "    uio_sync <= {uio_meta[6], uio_meta[7], uio_meta[5:0]};",
     "uio[6] and uio[7] swapped on the way in"),
    ("project.v", "  assign uo_out = {host_miso, cluster_uo[6:0]};",
     "  assign uo_out = {host_miso, cluster_uo[5], cluster_uo[6], cluster_uo[4:0]};", "uo[5] and uo[6] swapped"),
    ("pemu_host.v", "assign bus_rd    = data_done && is_read && rd_valid;", "assign bus_rd    = data_done && is_read;",
     "takes an RX byte the host never saw"),
]

FIRMWARE = [
    ("uart_rx.s", "set x, 7        [6]", "set x, 7        [2]", "samples each bit too early"),
    ("uart_rx.s", "in RX           [6]", "in RX           [5]", "samples every 7 ticks"),
    ("uart_rx.s", "jmp pin RX, good        ; the stop bit must be high", "jmp good", "ignores framing errors"),
    ("uart_rx.s", "jmp pin RX, start       ; high again already: noise, not a start bit", "mov x, x",
     "takes a glitch for a start bit"),
    ("uart_rx.s", "        flag 0                  ; framing error: tell the host and drop the byte\n", "",
     "no flag on a framing error"),
    ("spi_target.s", ".order msb\n", "", "LSB first on the wire"),
    ("spi_target.s", "wait SAMPLE, SCK escape high ; sample edge", "wait SAMPLE, SCK             ; sample edge",
     "does not notice CS rising"),
    ("spi_target.s", ".define SHIFT  low\n", ".define SHIFT  high\n", "the source as written is not mode 0"),
    ("spi_target.s", "peek                    ; the byte to send stays queued for now", "pull",
     "a byte that is cut short is lost"),
    ("spi_target.s", "desel:  pin float, MISO", "desel:  mov x, x", "MISO stays driven when not selected"),
    ("spi_target.s", "        jmp empty, none\n", "", "stalls when nothing is queued"),
    ("spi_target.s", "        flag 0                  ; nothing was queued for it\n", "",
     "no flag when it had nothing to send"),
    ("i2c_target.s", "        jmp xney, idle          ; not ours: wait for the next START\n", "",
     "answers every address"),
    ("i2c_target.s", "        mov isr, x              ; clear, so only the address ends up in it\n", "",
     "stale bits get into the address"),
    ("i2c_target.s", "ack:    pin low, SDA      [7]", "ack:    pin low, SDA", "ACK set up too late"),
    ("i2c_target.s", "wait 0, SCL escape high ; SDA rising while SCL is high is a STOP", "wait 0, SCL",
     "misses a STOP"),
    ("i2c_target.s", "        jmp addr                ; it fell: repeated START", "        jmp idle",
     "misses a repeated START"),
    ("i2c_target.s", "        pin low, SCL            ; hold the clock until the host has room\n", "",
     "does not stretch when the host is slow to read"),
    ("i2c_target.s", "rbyte:  pin low, SCL            ; hold the clock until the host has given us a byte",
     "rbyte:  mov x, x", "does not stretch when the host is slow to write"),
    ("i2c_target.s", "jmp pin SDA, idle       ; NACK: it wants no more", "mov x, x", "keeps sending after a NACK"),
    ("i2c_controller.s", "wait 1, SCL     side high [3]   ; SCL high, once any stretching ends",
     "wait 1, SCL     side high [1]", "SCL high too short"),
    ("i2c_controller.s", "wait 1, SCL     side high [3]   ; SCL high, once any stretching ends",
     "pin high, SCL             [4]", "ignores clock stretching on data bits"),
    ("i2c_controller.s", "pin low, SDA              [3]   ; START", "pin low, SDA              [1]",
     "START hold too short"),
    ("i2c_controller.s", "in SDA          side low  [1]   ; sample, then SCL low", "in SDA          side low",
     "SCL low too short"),
    ("i2c_controller.s", "stop:   pin low, SDA              [1]\n        wait 1, SCL     side high [3]",
     "stop:   pin low, SDA              [1]\n        pin high, SCL             [4]",
     "ignores clock stretching before STOP"),
    ("i2c_controller.s", "        wait 1, SCL     side high [4]", "        pin high, SCL             [5]",
     "ignores clock stretching before a repeated START"),
    ("i2c_controller.s", ".opendrain SCL SDA\n", "", "drives the bus high"),
    ("i2c_controller.s", ".order msb\n", "", "LSB first on the wire"),
    ("i2c_controller.s", "        set x, 7\n", "        set x, 6\n", "7 bits per byte"),
    ("i2c_controller.s", "start:  pin high, SDA             [1]", "start:  pin low, SDA              [1]",
     "no repeated START"),
    ("spi_controller.s", "out MOSI        side SHIFT  [1]", "out MOSI        side SAMPLE [1]",
     "no clock edge as MOSI changes"),
    ("spi_controller.s", "in MISO         side SAMPLE", "in MISO         side SHIFT ", "no clock"),
    ("spi_controller.s", "push            side IDLE ", "push                     ",
     "SCK left away from idle between bytes"),
    ("spi_controller.s", ".define IDLE   low\n", ".define IDLE   high\n", "the source as written is not mode 0"),
    ("spi_controller.s", ".order msb\n", "", "LSB first on the wire"),
    ("spi_controller.s", "        set x, 7\n", "        set x, 6\n", "7 bits per byte"),
    ("spi_controller.s", "        mov y, osr\n", "", "ignores the length byte"),
    ("jtag.s", ".order lsb\n", ".order msb\n", "MSB first on the wire"),
    ("jtag.s", "jmp osr, cycles", "jmp xdec, cycles", "every command taken as bytes"),
    ("jtag.s", "        mov y, osr                  ; bytes: number of bytes, minus one\n", "",
     "ignores the byte count"),
    ("jtag.s", "byte:   pull\n        set x, 7", "byte:   pull\n        set x, 6", "7 bits per byte"),
    ("jtag.s", "in TDO          side high   ; rising edge: the TAP", "in TDO          side low    ; rising edge: the TAP",
     "no clock in a bytes command"),
    ("jtag.s", "        push            side low\n        jmp ydec", "        push\n        jmp ydec",
     "TCK left high after a byte"),
    ("jtag.s", "cycles: set y, 1", "cycles: set y, 0", "misses the end marker"),
    ("jtag.s", "        push            side low\n        jmp next\nmore:", "        jmp next\nmore:",
     "no reply to a cycles command"),
    ("jtag.s", "more:   out TMS         side low\n        out TDI\n",
     "more:   out TDI         side low\n        out TMS\n", "TMS and TDI swapped"),
    ("jtag.s", "        out TDI\n        in TDO          side high   ; rising edge\n",
     "        out TDI         side high\n        in TDO          side high   ; rising edge\n",
     "TDI changes on the rising edge"),
    ("ws2812.s", "bit:    pin high, DOUT    [2]", "bit:    pin high, DOUT    [1]", "a 0 is too short"),
    ("ws2812.s", "        out DOUT          [3]   ; 4 ticks of the bit", "        out DOUT          [2]   ; 4 ticks of the bit",
     "bits are 9 ticks"),
    ("ws2812.s", "        pin low, DOUT     [1]   ; 3 ticks low", "        pin low, DOUT           ; 3 ticks low",
     "low after a 1 too short"),
    ("ws2812.s", "        set x, 6", "        set x, 7", "9 bits per byte"),
    ("ws2812.s", ".order msb\n", "", "LSB first"),
    ("ws2812.s", "        pin low, DOUT           ; then pull", "        pin low, DOUT     [2]   ; then pull",
     "the eighth bit is longer than the rest"),
    ("onewire.s", "        pin high, DQ      [3]   ; 62 us", "        pin high, DQ      [1]   ; 62 us",
     "6 us of recovery, too little for a slow bus"),
    ("onewire.s", "        out DQ            [3]   ; 6 us", "        out DQ            [4]   ; 6 us",
     "reads at 16 us, after a fast device has let go"),
    ("onewire.s", "bit:    pin low, DQ       [2]", "bit:    pin low, DQ       [0]", "a 0 is low for 58 us"),
    ("onewire.s", ".timeout 256 ", ".timeout 230 ", "reset pulse too short"),
    ("onewire.s", "        mov y, y          [2]\n        in DQ", "        mov y, y          [7]\n        in DQ",
     "looks for a presence pulse too late"),
    ("onewire.s", "        set x, 22", "        set x, 20", "first slot too soon after a reset"),
    ("onewire.s", ".order lsb\n", ".order msb\n", "MSB first"),
    ("onewire.s", "        jmp xdec, bit\n        push\n", "        jmp xdec, bit\n", "no reply to a touch"),
    ("onewire.s", ".crc 0x8C, 0", ".crc 0x31, 0", "the CRC polynomial not reflected"),
    ("onewire.s", "        crc zero                ; start again\n", "", "the CRC does not start again"),
    ("onewire.s", "        jmp crcok, crcput", "        jmp crcput       ", "a bad CRC is reported good"),
    ("onewire.s", "        in DQ                   ; a bad CRC", "        mov y, y                ; a bad CRC",
     "a bad CRC answers 0"),
    ("onewire.s", "crc:    mov isr, y ", "crc:    mov isr, x ", "a good CRC does not answer 0"),
    ("ps2_host.s", "        set x, 8                ; the start bit", "        set x, 7                ; the start bit",
     "the start bit is taken for data"),
    ("ps2_host.s", "started a frame?\n; --- receive. The start bit's clock is low now.\n        crc ones\n",
     "started a frame?\n; --- receive. The start bit's clock is low now.\n        crc zero\n", "receive parity inverted"),
    ("ps2_host.s", "        crc ones\n        set x, 7\n", "        crc zero\n        set x, 7\n", "send parity inverted"),
    ("ps2_host.s", "        in DATA\n        mov isr, x\n", "        mov isr, x\n", "the parity bit is not checked"),
    ("ps2_host.s", "        in DATA\n        mov isr, x\n", "        in DATA\n        mov y, y\n",
     "the parity bit is kept in place of the first data bit"),
    ("ps2_host.s", "        out DATA\n        wait 1, CLK             ; it reads the bit while the clock is high\n        in DATA ",
     "        out DATA\n        in DATA\n        wait 1, CLK             ; it reads the bit while the clock is high\n        mov y, y",
     "counts the parity from a line it has just released"),
    ("ps2_host.s", "        jmp crcok, spzero", "        jmp spzero       ", "sends a parity of 0 every time"),
    ("ps2_host.s", "        pin low, CLK            ; hold the device off until the FIFO has room\n", "",
     "loses bytes when the host is slow"),
    ("ps2_host.s", "        set x, 11", "        set x, 9", "inhibits for less than 100 us"),
    ("ps2_host.s", "        pin high, CLK           ; let the device clock the rest\n        wait 1, CLK\n",
     "        pin high, CLK           ; let the device clock the rest\n", "reads the clock it has just released"),
    ("ps2_host.s", "        jmp pin DATA, rstop\n        jmp rbad\n", "        jmp pin DATA, rstop\n        jmp rstop\n",
     "a missing stop bit is not flagged"),
    ("ps2_host.s", "        jmp pin DATA, noack\n", "", "a missing acknowledge is not flagged"),
    ("usb_dev_rx.s", "idle:   jmp pin PKT, idle ", "idle:   mov y, y          ", "decodes the device's own packets"),
    ("usb_dev_rx.s", "se0:    jmp pin DP, sync ", "se0:    mov y, y         ", "takes a K between its two checks for an SE0"),
    ("usb_dev_rx.s", "        set x, 39 ", "        set x, 3  ", "takes a keep-alive for a bus reset"),
    ("usb_dev_rx.s", "reset:  flag 1", "reset:  mov y, y", "no flag for a bus reset"),
    ("usb_dev_rx.s", "        set x, 6          [7]   ; e+11", "        set x, 5          [7]   ; e+11",
     "takes a SYNC of seven bits"),
    ("usb_dev_rx.s", "        jmp stuffe              ; d+5", "        jmp stj                 ; d+5",
     "takes an EOP after six 1s for a stuffed 0"),
    ("usb_dev_rx.s", "        jmp yz, stuffed         ; d+2", "        mov y, y                ; d+2",
     "keeps the stuffed 0s"),
    ("usb_dev_rx.s", "one:    jmp ydec, onek ", "one:    jmp onek       ", "seven 1s in a row are not an error"),
    ("usb_dev_rx.s", "inbit:  in timeout ", "inbit:  in DP      ", "takes the bit from D+, not from the watch"),
    ("usb_dev_rx.s", "        set y, 6  side low [7]  ; d+3", "        set y, 6  side high [7] ; d+3",
     "passes every 0 on as a 1"),
    ("usb_dev_rx.s", "        jmp eop                 ; c+2", "        jmp inbit               ; c+2", "misses the EOP"),
    ("usb_dev_rx.s", "pid:    push                    ; c+7", "pid:    mov y, y                ; c+7", "drops the PID"),
    ("usb_dev_rx.s", "        crc ones                ; c+8", "        crc zero                ; c+8",
     "starts the CRC from 0, not all ones"),
    ("usb_dev_rx.s", "eopj:   jmp crcok, good", "eopj:   jmp good       ", "passes a bad CRC16 as good"),
    ("usb_dev_rx.s", "        crc zero                ; packet is lost", "        mov y, y                ; packet is lost",
     "a packet with a stuffing error can still pass its CRC"),
    ("usb_dev_rx.s", ".timeout 17 ", ".timeout 11 ", "a narrower receive window"),
    ("usb_dev.s", "        jmp xney, notus", "        mov y, y       ", "answers every address"),
    ("usb_dev.s", "        jmp crcok, ok0", "        jmp ok0       ", "ignores the CRC5 of a token to endpoint 0"),
    ("usb_dev.s", "        jmp crcok, ok1", "        jmp ok1       ", "ignores the CRC5 of a token to endpoint 1"),
    ("usb_dev.s", "dexp:   jmp pin DBIT, ack", "dexp:   jmp ack          ", "ACKs data with a bad CRC16"),
    ("usb_dev.s", "        jmp pin EXPECT, dexp", "        jmp dexp            ", "ACKs data sent to another device"),
    ("usb_dev.s", "ok0:    jmp pin EXPECT, setout", "ok0:    jmp setout           ", "takes an IN to endpoint 0 for an OUT"),
    ("usb_dev.s", "ok1:    jmp pin EXPECT, none ", "ok1:    jmp none             ", "never answers on endpoint 1"),
    ("usb_dev.s", "        jmp osr, nak            ; armed for endpoint 1", "        mov y, y                ; armed for endpoint 1",
     "sends endpoint 1's packet on endpoint 0"),
    ("usb_dev.s", "ok1:    jmp pin EXPECT, none    ; a SETUP or OUT to endpoint 1, which has none\n        jmp empty, nak\n",
     "ok1:    jmp pin EXPECT, none    ; a SETUP or OUT to endpoint 1, which has none\n",
     "waits for a packet to send when none is armed"),
    ("usb_dev.s", "hs:     set x, 77 ", "hs:     set x, 20 ", "answers with a handshake too soon"),
    ("usb_dev.s", "        set x, 68 ", "        set x, 5  ", "answers with data too soon"),
    ("usb_dev.s", "ack:    set x, 105  side low", "ack:    set x, 45   side low", "sends a NAK for an ACK"),
    ("usb_dev.s", "        set x, 45               ; 2: the NAK", "        set x, 105              ; 2: the NAK",
     "sends an ACK for a NAK"),
    ("usb_dev.s", "        set x, 6\nhsync:", "        set x, 5\nhsync:", "a handshake's SYNC is a 0 short"),
    ("usb_dev.s", "        crc ones\n        set x, 6\naddr:", "        crc zero\n        set x, 6\naddr:",
     "starts the CRC5 from 0"),
    ("usb_dev.s", "none:   set x, 0  side low", "none:   set x, 1  side low",
     "tells the host a token for another device was its own"),
    ("usb_dev.s", ".timeout 80 ", ".timeout 40 ", "takes the gap around a stuffed bit for the end of a packet"),
    ("usb_dev.s", "slast:  jmp xz, snext", "slast:  jmp snext    ", "sends one bit of each byte from the host"),
    ("usb_dev.s", "        mov isr, isr      [5]   ; t25\n        jmp sbit", "        mov isr, isr      [4]   ; t25\n        jmp sbit",
     "the first bit of each byte from the host is a tick short"),
    ("usb_dev.s", "        set x, 60               ; t35", "        set x, 30               ; t35", "an EOP of one bit time"),
    ("usb_dev.s", "        jmp osr, pidin          ; 1001: IN", "        jmp osr, setup          ; 1001: IN",
     "takes an IN for a SETUP"),
    ("usb_dev.s", "pid2:   jmp osr, setup", "pid2:   jmp osr, pidin", "takes a SETUP for an IN"),
    ("usb_dev.s", "pid1:   jmp osr, other ", "pid1:   jmp osr, tok   ", "takes data for a token"),
    ("dali.s", "        pin low, BUS      [7]   ; S0     the start bit: low,", "        pin high, BUS     [7]   ; S0     the start bit: low,",
     "sends no start bit"),
    ("dali.s", "sbit:   jmp osr, sone ", "sbit:   jmp sone     ", "sends every bit as a 1"),
    ("dali.s", "        pin low, BUS            ; S+16   then low", "        pin high, BUS           ; S+16   then low",
     "a 0 with no edge in its middle"),
    ("dali.s", "sone:   pin low, BUS      [7]   ; S      a 1: low,", "sone:   pin low, BUS      [4]   ; S      a 1: low,",
     "the first half of a 1 three ticks short"),
    ("dali.s", "        set x, 7          [5]   ; S0+25", "        set x, 6          [5]   ; S0+25", "seven bits in the first byte"),
    ("dali.s", "        jmp ydec, sbyte         ; S+19", "        mov y, y                ; S+19", "sends only the first byte"),
    ("dali.s", "        set x, 118 ", "        set x, 60  ", "gives up on a backward frame after 6.3 ms"),
    ("dali.s", "start:  set x, 7                ; m+3", "start:  set x, 6                ; m+3", "takes seven bits for a byte"),
    ("dali.s", "rpad:   mov y, y          [7]   ; d+4", "rpad:   mov y, y          [3]   ; d+4", "watches four ticks early"),
    ("dali.s", "        in RX                   ; d+2", "        in timeout              ; d+2", "takes the bit from the watch, not the bus"),
    ("dali.s", "        jmp timeout, garbled    ; d+1", "        mov y, y                ; d+1", "goes on when a bit has no middle edge"),
    ("dali.s", "        set y, 1\n", "        set y, 2\n", "reports a good backward frame as garbled"),
    ("dali.s", "quiet:  set x, 5 ", "quiet:  set x, 0 ", "leaves 0.5 ms before its next frame"),
    ("dali.s", ".timeout 19 ", ".timeout 15 ", "a narrower receive window"),
    ("dali_gear.s", "start:  set y, 64 ", "start:  set y, 32 ", "takes frames of 24 bits"),
    ("dali_gear.s", "        jmp osr, second         ; d+4", "        jmp second              ; d+4", "stops after one byte"),
    ("dali_gear.s", "        jmp bad                 ;        more: not 16 bits", "        jmp ended               ;        more: not 16 bits",
     "takes the first 16 bits of a longer frame"),
    ("dali_gear.s", "        set x, 29 ", "        set x, 10 ", "answers 3.5 ms early"),
    ("dali_gear.s", "        set x, 76 ", "        set x, 20 ", "gives up on its host after 6.5 ms"),
    ("dali_gear.s", "        jmp xz, idle            ;        no answer", "        jmp idle                ;        no answer",
     "never answers"),
    ("dali_gear.s", "        pin low, BUS      [7]   ; S0     the start bit: low,", "        pin high, BUS     [7]   ; S0     the start bit: low,",
     "sends no start bit"),
    ("dali_gear.s", "sbit:   jmp osr, sone ", "sbit:   jmp sone     ", "sends every bit as a 1"),
    ("dali_gear.s", "sone:   pin low, BUS      [7]   ; S      a 1: low,", "sone:   pin low, BUS      [4]   ; S      a 1: low,",
     "the first half of a 1 three ticks short"),
    ("dali_gear.s", "quiet:  set x, 1 ", "quiet:  set x, 5 ", "waits 3 ms after a bad frame, and misses the next"),
    ("dali_gear.s", "        flag 1                  ;        too late: no answer\n", "", "no flag when the host is too late"),
    ("dali_gear.s", "bad:    flag 0", "bad:    mov y, y", "no flag for a frame it drops"),
    ("dali_gear.s", ".timeout 19\n", ".timeout 15\n", "a narrower receive window"),
    ("dali_gear.s", "        in RX                   ; d+2", "        in timeout              ; d+2", "takes the bit from the watch, not the bus"),
    ("dali_gear.s", "        set x, 7          [7]   ; d+6", "        set x, 6          [7]   ; d+6", "seven bits in the second byte"),
    ("usb_host.s", "tone:   jmp ydec, tone2", "tone:   jmp tone2", "sends seven 1s with no stuffed 0"),
    ("usb_host.s", "        set y, 5                ; t3", "        set y, 6                ; t3",
     "stuffs after seven 1s, not six"),
    ("usb_host.s", "        in DM                   ; ISR = 0x80", "        in DP                   ; ISR = 0x80",
     "a SYNC of eight 0s"),
    ("usb_host.s", "        set x, 7          [7]   ; t9", "        set x, 7          [6]   ; t9",
     "the first bit of each byte is a tick short"),
    ("usb_host.s", "        set x, 60               ; t35", "        set x, 30               ; t35",
     "an EOP of one bit time"),
    ("usb_host.s", "hsend:  set x, 30", "hsend:  set x, 2", "answers the reply too soon"),
    ("usb_host.s", "        set x, 23               ; a gap", "        set x, 2                ; a gap",
     "too short a gap between its own packets"),
    ("usb_host.s", "        set x, 127              ; 128 tries", "        set x, 60               ; 128 tries",
     "gives up on a reply after 8 bit times"),
    ("usb_host.s", ".timeout 21 ", ".timeout 17 ", "a narrower receive window"),
    ("usb_host.s", "        jmp yz, rstuff          ; d+2", "        mov y, y                ; d+2",
     "keeps the stuffed 0s it receives"),
    ("usb_host.s", "rok:    in timeout", "rok:    in DP     ", "takes the bit from D+, not from the watch"),
    ("usb_host.s", "        jmp rend                ; c+2", "        jmp rok                 ; c+2", "misses the EOP"),
    ("usb_host.s", "rone:   jmp ydec, rbody", "rone:   jmp rbody", "seven 1s in a row are not an error"),
    ("usb_host.s", "recv:   set y, 2", "recv:   set y, 4", "starts the CRC a byte late"),
    ("usb_host.s", "rpid:   crc ones", "rpid:   crc zero", "starts the CRC from 0, not all ones"),
    ("usb_host.s", "rendj:  jmp crcok, rgood", "rendj:  jmp rgood       ", "acknowledges a packet with a bad CRC"),
    ("usb_host.s", "serr:   jmp pin DP, serr        ; with the rest of this one (and the CRC\n        jmp pin DM, serr ", "serr:   mov y, y \n        mov y, y ",
     "does not wait for the end of a bad packet"),
    ("usb_host.s", "        crc zero                ; that the host", "        mov y, y                ; that the host",
     "a bad packet whose CRC looks good so far is acknowledged"),
    ("usb_host.s", "rend:   set x, 127 ", "rend:   set x, 2   ", "gives up on an EOP before it ends"),
    ("usb_host.s", "        jmp xdec, rendw         ; device, which leaves it to the pull-downs\n        flag 3\n",
     "        jmp xdec, rendw         ; device, which leaves it to the pull-downs\n", "an unplugged device is not reported"),
    ("usb_host.s", "        jmp xdec, rendw ", "        jmp rendw       ", "waits for ever for the end of an EOP"),
    ("ps2_host.s", "rstop:  jmp crcok, rgood", "rstop:  jmp rgood       ", "parity not checked"),
    # CAN: the receiver
    ("can_rx.s", ".timeout 9 ", ".timeout 5 ", "a window only on the early side of each edge"),
    ("can_rx.s", ".crc 0x4CD1, 0", ".crc 0x4599, 0", "the CRC polynomial not bit-reversed"),
    ("can_rx.s", "ridle2: set y, 59", "ridle2: set y, 70", "waits too long for an idle bus, and misses frames"),
    ("can_rx.s", "        jmp yz, rstuff          ; d+2", "        mov y, y                ; d+2", "keeps stuff bits"),
    ("can_rx.s", "rnew:   set y, 4          [3]", "rnew:   set y, 5          [3]", "a run counts a bit too many"),
    ("can_rx.s", "rstuff: set y, 4          [7]", "rstuff: set y, 3          [7]", "a stuff bit does not start a run"),
    ("can_rx.s", "rsame:  jmp ydec, rin           ; b+6  one more equal bit\n        jmp rflag",
     "rsame:  jmp ydec, rin           ; b+6  one more equal bit\n        jmp rin  ", "six equal bits are not a stuff error"),
    ("can_rx.s", "        jmp pin RX, e16big", "        mov y, y          ", "ignores the DLC's top bit"),
    ("can_rx.s", "        jmp pin RX, rskip       ; s+13", "        mov y, y                ; s+13", "takes remote and extended frames for standard data"),
    ("can_rx.s", "E14:    jmp pin RX, rskip", "E14:    mov y, y         ", "takes extended frames with a dominant SRR for standard"),
    ("can_rx.s", "        mov x, isr              ; s+16", "        mov x, y                ; s+16", "counts the data from the wrong register"),
    ("can_rx.s", "        jmp yz, eestuf          ; s+17", "        mov y, y                ; s+17", "no stuff bit after the CRC"),
    ("can_rx.s", "eecrc:  jmp crcok, eegood", "eecrc:  jmp eegood       ", "acknowledges a bad CRC"),
    ("can_rx.s", "eeack:  jmp pin TXING, eenack", "eeack:  mov y, y              ", "acknowledges its own node's frames"),
    ("can_rx.s", "        set x, 15               ; s+33", "        set x, 3                ; s+33", "acknowledges a bit early"),
    ("can_rx.s", "        pin low, TX             ; s+50", "        pin high, TX            ; s+50", "never acknowledges"),
    ("can_rx.s", "eeof2:  jmp pin RX, eeof3", "eeof2:  jmp eeof3         ", "ignores an error flag in the EOF"),
    # CAN: the transmitter
    ("can_tx.s", "tbit:   jmp yz, tstuff", "tbit:   mov y, y      ", "no bit stuffing"),
    ("can_tx.s", "        set y, 4          side high", "        set y, 5          side high", "a 0 after a 1 counts a bit too many"),
    ("can_tx.s", "        set y, 4          side high", "        set y, 4                   ", "never says it is sending, so its own receiver acknowledges"),
    ("can_tx.s", "        jmp pin RX, tend                ; s+15", "        jmp tend                        ; s+15", "never loses arbitration"),
    ("can_tx.s", "tidle:  set y, 127", "tidle:  set y, 60 ", "starts before the intermission is over"),
    ("can_tx.s", "        watch RX                        ;       half", "        watch TXING                     ;       half",
     "does not join another node's SOF (the same wait, on a pin that does not change)"),
    ("can_tx.s", "tdone:  jmp yz, tdstuf", "tdone:  mov y, y      ", "no stuff bit after the CRC"),
    ("can_tx.s", "        jmp pin RX, tnack", "        mov y, y         ", "never notices a missing acknowledgement"),
    ("can_tx.s", "tbyte:  set x, 7", "tbyte:  set x, 6", "drops a bit of every byte"),
    ("can_tx.s", "tlost:  mov x, isr        side low", "tlost:  set x, 0          side low", "does not drop the rest of a lost frame"),
    ("swd.s", ".order lsb\n", ".order msb\n", "MSB first"),
    ("swd.s", "        pin float, SWDIO\n", "", "keeps driving SWDIO while the target answers"),
    ("swd.s", "        in SWDIO        side high", "        in SWDIO        side low ", "no clock while reading"),
    ("swd.s", "        mov y, y        side high       ; rising edge: the target",
     "        mov y, y        side low        ; rising edge: the target", "no clock while driving"),
    ("swd.s", "dbit:   out SWDIO       side low  [1]", "dbit:   out SWDIO       side high [1]",
     "SWDIO changes with SWCLK high"),
    ("swd.s", "        push                            ; the last byte\n", "", "no reply for the last byte"),
    ("swd.s", "rbyte:  set x, 7", "rbyte:  set x, 6", "7 bits per reply byte"),
    ("swd.s", "dbyte:  pull\n        set x, 7", "dbyte:  pull\n        set x, 6", "7 bits per byte driven"),
    ("uart_tx.s", "out TX          [6]", "out TX          [5]", "data bits too short"),
    ("uart_tx.s", "pin low, TX     [7]", "pin high, TX    [7]", "no start bit"),
]


TIMEOUT = 15 * 60  # seconds; a full run of either cocotb suite takes a minute or two


def cocotb_tests_pass(directory: Path) -> bool:
    """Run a cocotb suite. A mutant that hangs the simulator (a combinational loop
    spins Icarus forever) is stopped after TIMEOUT and counts as caught."""
    env = dict(os.environ, PATH=f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    # In its own process group, so that a timeout stops the simulator too, not just make.
    proc = subprocess.Popen(["make", "-C", str(directory), "-B"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, env=env, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.communicate()
        print("          (the simulation hung and was stopped)", flush=True)
        return False
    return proc.returncode == 0 and " FAIL=0 " in out


def rtl_tests_pass() -> bool:
    return cocotb_tests_pass(ROOT / "test" / "engine")


def host_tests_pass() -> bool:
    return cocotb_tests_pass(ROOT / "test")


# Mutants for the formal checks: every RTL and host mutant in a module that has
# properties, and these, which no simulation test can see.
FORMAL_SOURCES = ("pemu_fifo.v", "pemu_progmem.v", "pemu_host.v")
FORMAL_ONLY = [
    ("pemu_host.v", "byte_done && have_cmd && rst_n;", "byte_done && have_cmd;",
     "a register access on the first clock of a reset"),
    ("pemu_fifo.v", "    if (!rst_n || clear) begin\n      wptr  <= 2'd0;", "    if (!rst_n) begin\n      wptr  <= 2'd0;",
     "CLEAR leaves the FIFO full"),
]


def formal_proves() -> bool:
    return subprocess.run([sys.executable, str(ROOT / "formal" / "run.py")], capture_output=True).returncode == 0


def firmware_tests_pass() -> bool:
    # A mutant can leave a test waiting for ever; that counts as caught.
    try:
        result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "tests"], cwd=ROOT / "sw",
                                capture_output=True, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return False
    return result.returncode == 0


def run_group(name: str, directory: Path, mutants: list, tests_pass) -> int:
    if not tests_pass():
        sys.exit(f"{name}: the tests fail before any mutation; fix that first")
    survivors = 0
    for filename, original, replacement, what in mutants:
        path = directory / filename
        source = path.read_text()
        if source.count(original) != 1:
            sys.exit(f"{filename}: expected exactly one match for {original!r}; update test/mutation.py")
        path.write_text(source.replace(original, replacement))
        try:
            caught = not tests_pass()
        finally:
            path.write_text(source)
        survivors += not caught
        print(f"{'caught  ' if caught else 'SURVIVED'}  {filename}: {what}", flush=True)
    print(f"{name}: {len(mutants) - survivors} of {len(mutants)} mutants caught\n", flush=True)
    return survivors


GROUPS = {
    "firmware": ("firmware", ROOT / "sw" / "programs", FIRMWARE, firmware_tests_pass),
    "host": ("host interface", ROOT / "src", HOST, host_tests_pass),
    "engine": ("engine", ROOT / "src", RTL, rtl_tests_pass),
    "formal": ("formal", ROOT / "src", [m for m in RTL + HOST if m[0] in FORMAL_SOURCES] + FORMAL_ONLY, formal_proves),
}


def main(names: list[str]) -> int:
    unknown = [name for name in names if name not in GROUPS]
    if unknown:
        sys.exit(f"unknown group {unknown[0]!r}; the groups are: {', '.join(GROUPS)}")
    return 1 if sum(run_group(*GROUPS[name]) for name in names or GROUPS) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
