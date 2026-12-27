/*
 * Protocol emulator engine: executes instruction set v4 (see sw/pemu/isa.py).
 *
 * The emulator in sw/pemu/emu.py is the golden model. This module matches it
 * tick for tick, which test/engine checks by running four of them, in
 * pemu_cluster.v, beside the chip model in sw/pemu/chip.py.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_engine #(
    parameter ADDR_W = 8  // program memory holds 2**ADDR_W instructions (at most 8)
) (
    input  wire              clk,
    input  wire              rst_n,
    input  wire              run,            // 0 holds the engine in its reset state

    // Program settings. Change them only while run is low.
    input  wire [      15:0] cfg_clkdiv,     // clocks per tick, minus one
    input  wire              cfg_msb_first,  // shift direction of ISR and OSR
    input  wire [       7:0] cfg_opendrain,  // uio pins where writing 1 releases the pin
    input  wire [       3:0] cfg_side_pin,   // output pin driven by side-set
    input  wire [       3:0] cfg_esc_pin,    // input pin watched by `wait ... escape`
    input  wire [ADDR_W-1:0] cfg_esc_addr,   // where such a wait jumps to
    input  wire [ADDR_W-1:0] cfg_start,      // where the program starts, and where the pc wraps to
    input  wire [ADDR_W-1:0] cfg_last,       // address of the last instruction
    input  wire [      15:0] cfg_crc_poly,   // CRC polynomial, reflected and right-aligned
    input  wire [      15:0] cfg_crc_check,  // what `jmp crcok` compares the CRC with
    input  wire              cfg_crc32,      // the CRC is CRC-32; the two above are ignored
    input  wire [       7:0] cfg_timeout,    // ticks a WATCH waits (0 = 256)

    // Program memory with a synchronous read: instr is the word that was at
    // fetch_addr on the previous clock edge.
    output wire [ADDR_W-1:0] fetch_addr,
    input  wire [      15:0] instr,

    // Host to engine FIFO
    input  wire [       7:0] tx_data,
    input  wire              tx_valid,
    output wire              tx_pop,

    // Engine to host FIFO
    output wire [       7:0] rx_data,
    input  wire              rx_ready,
    output wire              rx_push,

    output wire [       3:0] flag_set,       // one clock high per flag the program sets

    // The 16 input levels as the chip drives them: ui, then uio (see
    // pemu_cluster.v). The pads must already be synchronised to clk.
    input  wire [      15:0] pin_level,
    output reg  [       7:0] uo_out,
    output reg  [       7:0] uio_out,
    output reg  [       7:0] uio_oe
);

  localparam [2:0] OP_JMP = 3'd0, OP_WAIT = 3'd1, OP_IN = 3'd2, OP_OUT = 3'd3;
  localparam [2:0] OP_PIN = 3'd4, OP_SET = 3'd5, OP_MISC = 3'd6, OP_WATCH = 3'd7;
  localparam [3:0] MISC_PULL = 4'd0, MISC_PUSH = 4'd1, MISC_MOV = 4'd2;
  localparam [3:0] MISC_PEEK = 4'd3, MISC_FLAG = 4'd4, MISC_CRC = 4'd5;

  reg [ADDR_W-1:0] pc;
  reg [       7:0] x, y, isr, osr;
  reg [       2:0] delay;  // extra ticks left before the next instruction
  reg [      15:0] div;    // clocks into the current tick
  reg [      31:0] crc;    // the upper half is only used by CRC-32
  reg              crc_ok;       // crc is at its check value; kept beside it to spare the fetch path
  reg              timed_out;    // the last WATCH gave up
  reg              watching;     // a WATCH is under way
  reg              watch_level;  // its pin's level on its first tick
  reg [       7:0] watch_cnt;    // ticks it has run

  // ---- Timing ----------------------------------------------------------

  wire tick = (div == cfg_clkdiv);
  wire exec = run && tick && (delay == 3'd0);  // the instruction is evaluated this clock

  // ---- Decode ----------------------------------------------------------

  wire [2:0] op   = instr[15:13];
  wire [4:0] cond = instr[12:8];   // JMP only
  wire [1:0] side = instr[12:11];  // everything but JMP
  wire [2:0] dly  = instr[10:8];   // everything but JMP
  wire [7:0] arg  = instr[7:0];
  wire [3:0] pin  = arg[3:0];
  wire [3:0] misc = arg[7:4];

  wire is_jmp  = (op == OP_JMP);
  wire is_pull = (op == OP_MISC) && (misc == MISC_PULL);
  wire is_push = (op == OP_MISC) && (misc == MISC_PUSH);
  wire is_mov  = (op == OP_MISC) && (misc == MISC_MOV);
  wire is_peek = (op == OP_MISC) && (misc == MISC_PEEK);
  wire is_flag = (op == OP_MISC) && (misc == MISC_FLAG);
  wire is_crc  = (op == OP_MISC) && (misc == MISC_CRC);
  wire is_watch = (op == OP_WATCH);

  // ---- Pins as the program sees them -----------------------------------

  wire [15:0] level = pin_level;
  wire        in_bit = level[pin];

  // The level last written to each output, which is what `pin toggle` flips.
  wire [15:0] written = {(cfg_opendrain & ~uio_oe) | (~cfg_opendrain & uio_out), uo_out};

  // ---- Shift registers --------------------------------------------------

  wire       osr_bit     = cfg_msb_first ? osr[7] : osr[0];
  wire [7:0] osr_shifted = cfg_msb_first ? {osr[6:0], 1'b0} : {1'b0, osr[7:1]};
  wire       in_src      = arg[4] ? timed_out : in_bit;  // `in timeout` shifts the timed-out bit
  wire [7:0] isr_shifted = cfg_msb_first ? {isr[6:0], in_src} : {in_src, isr[7:1]};

  // ---- CRC: every IN bit goes in, LSB-first style ------------------------

  wire [31:0] crc_poly = cfg_crc32 ? 32'hEDB88320 : {16'd0, cfg_crc_poly};
  wire [31:0] crc_check = cfg_crc32 ? 32'hDEBB20E3 : {16'd0, cfg_crc_check};
  wire [31:0] crc_next = {1'b0, crc[31:1]} ^ ((crc[0] ^ in_src) ? crc_poly : 32'd0);
  wire [15:0] crc_ones = cfg_crc_poly | (cfg_crc_poly >> 1) | (cfg_crc_poly >> 2) | (cfg_crc_poly >> 3) |
                         (cfg_crc_poly >> 4) | (cfg_crc_poly >> 5) | (cfg_crc_poly >> 6) | (cfg_crc_poly >> 7) |
                         (cfg_crc_poly >> 8) | (cfg_crc_poly >> 9) | (cfg_crc_poly >> 10) | (cfg_crc_poly >> 11) |
                         (cfg_crc_poly >> 12) | (cfg_crc_poly >> 13) | (cfg_crc_poly >> 14) | (cfg_crc_poly >> 15);

  // ---- Control flow -----------------------------------------------------

  reg taken;
  always @(*) begin
    if (cond[4]) taken = level[cond[3:0]];
    else
      case (cond[3:0])
        4'd0:    taken = 1'b1;
        4'd1:    taken = (x == 8'd0);
        4'd2:    taken = (x != 8'd0);
        4'd3:    taken = (y == 8'd0);
        4'd4:    taken = (y != 8'd0);
        4'd5:    taken = osr_bit;
        4'd6:    taken = (x != y);
        4'd7:    taken = !tx_valid;
        4'd8:    taken = timed_out;
        4'd9:    taken = crc_ok;
        default: taken = 1'b0;  // reserved
      endcase
  end

  // A WAIT whose pin is not at its level yet can give up, if it asks to and
  // the escape pin is at the level it names.
  wire waiting = (op == OP_WAIT) && (in_bit != arg[7]);
  wire escape  = waiting && arg[6] && (level[cfg_esc_pin] == arg[5]);

  // A WATCH ends when its pin differs from its level on the first tick, or on
  // its `timeout`-th tick (8-bit count: a timeout of 0 is 256).
  wire [7:0] watch_tick = watching ? watch_cnt + 8'd1 : 8'd1;  // this tick's number
  wire       watch_seen = watching && (in_bit != watch_level);
  wire       watch_end  = !watch_seen && (watch_tick == cfg_timeout);  // gives up
  wire       watch_wait = is_watch && !watch_seen && !watch_end;

  wire stall = (waiting && !escape) || ((is_pull || is_peek) && !tx_valid) || (is_push && !rx_ready) || watch_wait;
  wire done = exec && !stall;  // the instruction completes this clock

  wire        crc_write = done && ((op == OP_IN) || is_crc);
  wire [31:0] crc_new = !is_crc ? crc_next :
                        !arg[0] ? 32'd0 :
                        cfg_crc32 ? 32'hFFFFFFFF : {16'd0, crc_ones};

  wire [ADDR_W-1:0] pc_inc = (pc == cfg_last) ? cfg_start : pc + 1'b1;
  wire [ADDR_W-1:0] pc_next = !done ? pc :
                              escape ? cfg_esc_addr :
                              (is_jmp && taken) ? arg[ADDR_W-1:0] : pc_inc;

  // Fetch the next instruction as the current one completes, so instr always
  // holds the word at pc. A halted engine fetches its first instruction.
  assign fetch_addr = run ? pc_next : cfg_start;

  assign tx_pop  = done && is_pull;
  assign rx_push = done && is_push;
  assign rx_data = isr;

  assign flag_set = (done && is_flag) ? (4'd1 << arg[1:0]) : 4'd0;

  // ---- Pin writes -------------------------------------------------------

  // Write one output pin. The state is packed as {uio_oe, uio_out, uo_out}.
  function [23:0] pin_write;
    input [23:0] state;
    input [3:0] idx;
    input value;
    input [7:0] opendrain;
    reg [7:0] f_uo, f_uio, f_oe;
    begin
      {f_oe, f_uio, f_uo} = state;
      if (!idx[3]) f_uo[idx[2:0]] = value;
      else if (opendrain[idx[2:0]]) begin
        f_uio[idx[2:0]] = 1'b0;  // 0 drives low, 1 releases
        f_oe[idx[2:0]]  = !value;
      end else begin
        f_uio[idx[2:0]] = value;
        f_oe[idx[2:0]]  = 1'b1;
      end
      pin_write = {f_oe, f_uio, f_uo};
    end
  endfunction

  reg wr_en, wr_value, float_en;
  always @(*) begin
    wr_en    = 1'b0;
    wr_value = 1'b0;
    float_en = 1'b0;
    if (op == OP_OUT) begin
      wr_en    = 1'b1;
      wr_value = osr_bit;
    end else if (op == OP_PIN) begin
      case (arg[7:6])
        2'd0: wr_en = 1'b1;  // low
        2'd1: begin  // high
          wr_en    = 1'b1;
          wr_value = 1'b1;
        end
        2'd2: float_en = pin[3];  // float: uio pins only
        default: begin  // toggle
          wr_en    = 1'b1;
          wr_value = !written[pin];
        end
      endcase
    end
  end

  // The instruction's own write first, then the side-set, so the side-set
  // wins if both target the same pin. A side-set applies even on a stall.
  wire side_en = exec && !is_jmp && (side != 2'd0);

  reg [23:0] pins_next;
  always @(*) begin
    pins_next = {uio_oe, uio_out, uo_out};
    if (done && wr_en) pins_next = pin_write(pins_next, pin, wr_value, cfg_opendrain);
    if (done && float_en) pins_next[23:16] = pins_next[23:16] & ~(8'd1 << pin[2:0]);
    if (side_en) pins_next = pin_write(pins_next, cfg_side_pin, side == 2'd2, cfg_opendrain);
  end

  // ---- State ------------------------------------------------------------

  reg [7:0] mov_src;
  always @(*) begin
    case (arg[1:0])
      2'd0:    mov_src = x;
      2'd1:    mov_src = y;
      2'd2:    mov_src = isr;
      default: mov_src = osr;
    endcase
  end

  always @(posedge clk) begin
    if (!rst_n || !run) begin
      pc      <= cfg_start;
      x       <= 8'd0;
      y       <= 8'd0;
      isr     <= 8'd0;
      osr     <= 8'd0;
      delay   <= 3'd0;
      div     <= 16'd0;
      crc     <= 32'd0;
      crc_ok  <= (crc_check == 32'd0);
      timed_out   <= 1'b0;
      watching    <= 1'b0;
      watch_level <= 1'b0;
      watch_cnt   <= 8'd0;
      uo_out  <= 8'd0;
      uio_out <= 8'd0;
      uio_oe  <= 8'd0;
    end else begin
      div <= tick ? 16'd0 : div + 16'd1;
      pc  <= pc_next;
      {uio_oe, uio_out, uo_out} <= pins_next;

      if (tick && delay != 3'd0) delay <= delay - 3'd1;

      if (exec && watch_wait) begin
        watching  <= 1'b1;
        watch_cnt <= watch_tick;
        if (!watching) watch_level <= in_bit;
      end

      if (crc_write) begin
        crc    <= crc_new;
        crc_ok <= (crc_new == crc_check);
      end

      if (done) begin
        delay <= (is_jmp || escape) ? 3'd0 : dly;
        case (op)
          OP_JMP: begin
            // xdec and ydec decrement whether or not the jump is taken.
            if (cond == 5'd2) x <= x - 8'd1;
            if (cond == 5'd4) y <= y - 8'd1;
            if (cond == 5'd5) osr <= osr_shifted;
          end
          OP_IN: isr <= isr_shifted;
          OP_WATCH: begin
            watching  <= 1'b0;
            watch_cnt <= 8'd0;
            timed_out <= watch_end;
          end
          OP_OUT: osr <= osr_shifted;
          OP_SET: begin
            if (arg[7]) y <= {1'b0, arg[6:0]};
            else x <= {1'b0, arg[6:0]};
          end
          OP_MISC: begin
            if (is_pull || is_peek) osr <= tx_data;
            if (is_mov) begin
              case (arg[3:2])
                2'd0:    x <= mov_src;
                2'd1:    y <= mov_src;
                2'd2:    isr <= mov_src;
                default: osr <= mov_src;
              endcase
            end
          end
          default: ;  // WAIT and PIN change no registers
        endcase
      end
    end
  end

endmodule
