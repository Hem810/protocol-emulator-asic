/*
 * Protocol emulator core: one engine with its FIFOs, flags and settings, and
 * its share of the host's registers (0-15 in the map in sw/pemu/host.py).
 *
 * Program memory and the pins belong to the whole chip (pemu_cluster.v).
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_core (
    input  wire        clk,
    input  wire        rst_n,
    input  wire        run,         // 0 holds the engine in its reset state
    input  wire        clear,       // empties both FIFOs and clears the flags

    // Register access from the host, for this engine. rd high on FIFO takes
    // the byte the host has just read out of the RX FIFO.
    input  wire        wr,
    input  wire        rd,
    input  wire [ 3:0] reg_addr,
    input  wire [ 7:0] wdata,
    output reg  [ 7:0] rdata,
    output wire        rx_ready,    // the RX FIFO holds a byte (so a FIFO read returns one)
    output wire        tx_full,     // the TX FIFO has no room
    output wire        flagged,     // a flag is set

    // Program memory: instr is the word at the address fetched on the previous clock.
    output wire [ 7:0] fetch_addr,
    input  wire [15:0] instr,

    // Pins
    input  wire [15:0] pin_level,
    output wire [ 7:0] uo_out,
    output wire [ 7:0] uio_out,
    output wire [ 7:0] uio_oe
);

  localparam [3:0] REG_STATUS = 4'd0, REG_FIFO = 4'd1, REG_FLAGS = 4'd2, REG_CLKDIV_L = 4'd3;
  localparam [3:0] REG_CLKDIV_H = 4'd4, REG_PINCFG = 4'd5, REG_OPENDRAIN = 4'd6, REG_ESC_PIN = 4'd7;
  localparam [3:0] REG_ESC_ADDR = 4'd8, REG_START = 4'd9, REG_LAST = 4'd10;
  localparam [3:0] REG_CRC_POLY_L = 4'd11, REG_CRC_POLY_H = 4'd12, REG_CRC_CHECK_L = 4'd13;
  localparam [3:0] REG_CRC_CHECK_H = 4'd14, REG_TIMEOUT = 4'd15;

  // ---- Settings: written by the host while the engine is halted -----------

  reg [15:0] cfg_clkdiv;
  reg        cfg_msb_first;
  reg        cfg_crc32;
  reg [ 3:0] cfg_side_pin;
  reg [ 7:0] cfg_opendrain;
  reg [ 3:0] cfg_esc_pin;
  reg [ 7:0] cfg_esc_addr;
  reg [ 7:0] cfg_start;
  reg [ 7:0] cfg_last;
  reg [15:0] cfg_crc_poly;
  reg [15:0] cfg_crc_check;
  reg [ 7:0] cfg_timeout;

  always @(posedge clk) begin
    if (!rst_n) begin
      cfg_clkdiv    <= 16'd0;
      cfg_msb_first <= 1'b0;
      cfg_crc32     <= 1'b0;
      cfg_side_pin  <= 4'd0;
      cfg_opendrain <= 8'd0;
      cfg_esc_pin   <= 4'd0;
      cfg_esc_addr  <= 8'd0;
      cfg_start     <= 8'd0;
      cfg_last      <= 8'd0;
      cfg_crc_poly  <= 16'd0;
      cfg_crc_check <= 16'd0;
      cfg_timeout   <= 8'd0;
    end else if (wr && !run) begin
      case (reg_addr)
        REG_CLKDIV_L: cfg_clkdiv[7:0] <= wdata;
        REG_CLKDIV_H: cfg_clkdiv[15:8] <= wdata;
        REG_PINCFG: begin
          cfg_crc32     <= wdata[5];
          cfg_msb_first <= wdata[4];
          cfg_side_pin  <= wdata[3:0];
        end
        REG_OPENDRAIN: cfg_opendrain <= wdata;
        REG_ESC_PIN:   cfg_esc_pin <= wdata[3:0];
        REG_ESC_ADDR:  cfg_esc_addr <= wdata;
        REG_START:     cfg_start <= wdata;
        REG_LAST:      cfg_last <= wdata;
        REG_CRC_POLY_L:  cfg_crc_poly[7:0] <= wdata;
        REG_CRC_POLY_H:  cfg_crc_poly[15:8] <= wdata;
        REG_CRC_CHECK_L: cfg_crc_check[7:0] <= wdata;
        REG_CRC_CHECK_H: cfg_crc_check[15:8] <= wdata;
        REG_TIMEOUT:     cfg_timeout <= wdata;
        default: ;
      endcase
    end
  end

  // ---- FIFOs and flags ----------------------------------------------------

  wire [7:0] tx_data;
  wire       tx_empty;
  wire       tx_pop;
  wire [2:0] tx_level;
  wire [7:0] rx_data;
  wire       rx_full;
  wire       rx_push;
  wire [7:0] rx_head;
  wire       rx_empty;
  wire [2:0] rx_level;

  assign rx_ready = !rx_empty;

  pemu_fifo u_tx_fifo (
      .clk  (clk),
      .rst_n(rst_n),
      .clear(clear),
      .wr   (wr && reg_addr == REG_FIFO),
      .wdata(wdata),
      .full (tx_full),
      .rd   (tx_pop),
      .rdata(tx_data),
      .empty(tx_empty),
      .level(tx_level)
  );

  pemu_fifo u_rx_fifo (
      .clk  (clk),
      .rst_n(rst_n),
      .clear(clear),
      .wr   (rx_push),
      .wdata(rx_data),
      .full (rx_full),
      .rd   (rd && reg_addr == REG_FIFO),
      .rdata(rx_head),
      .empty(rx_empty),
      .level(rx_level)
  );

  // A flag that the program sets on the clock the host clears it stays set.
  reg  [3:0] flags;
  wire [3:0] flag_set;
  wire [3:0] flags_clear = (wr && reg_addr == REG_FLAGS) ? wdata[3:0] : 4'd0;
  always @(posedge clk) begin
    if (!rst_n || clear) flags <= 4'd0;
    else flags <= (flags & ~flags_clear) | flag_set;
  end
  assign flagged = |flags;

  // ---- Register reads -----------------------------------------------------

  always @(*) begin
    case (reg_addr)
      REG_STATUS:    rdata = {run, rx_level, flagged, tx_level};
      REG_FIFO:      rdata = rx_empty ? 8'h00 : rx_head;
      REG_FLAGS:     rdata = {4'd0, flags};
      REG_CLKDIV_L:  rdata = cfg_clkdiv[7:0];
      REG_CLKDIV_H:  rdata = cfg_clkdiv[15:8];
      REG_PINCFG:    rdata = {2'd0, cfg_crc32, cfg_msb_first, cfg_side_pin};
      REG_OPENDRAIN: rdata = cfg_opendrain;
      REG_ESC_PIN:   rdata = {4'd0, cfg_esc_pin};
      REG_ESC_ADDR:  rdata = cfg_esc_addr;
      REG_START:     rdata = cfg_start;
      REG_LAST:      rdata = cfg_last;
      REG_CRC_POLY_L:  rdata = cfg_crc_poly[7:0];
      REG_CRC_POLY_H:  rdata = cfg_crc_poly[15:8];
      REG_CRC_CHECK_L: rdata = cfg_crc_check[7:0];
      REG_CRC_CHECK_H: rdata = cfg_crc_check[15:8];
      default:         rdata = cfg_timeout;  // REG_TIMEOUT
    endcase
  end

  // ---- The engine ---------------------------------------------------------

  pemu_engine #(
      .ADDR_W(8)
  ) u_engine (
      .clk          (clk),
      .rst_n        (rst_n),
      .run          (run),
      .cfg_clkdiv   (cfg_clkdiv),
      .cfg_msb_first(cfg_msb_first),
      .cfg_opendrain(cfg_opendrain),
      .cfg_side_pin (cfg_side_pin),
      .cfg_esc_pin  (cfg_esc_pin),
      .cfg_esc_addr (cfg_esc_addr),
      .cfg_start    (cfg_start),
      .cfg_last     (cfg_last),
      .cfg_crc_poly (cfg_crc_poly),
      .cfg_crc_check(cfg_crc_check),
      .cfg_crc32    (cfg_crc32),
      .cfg_timeout  (cfg_timeout),
      .fetch_addr   (fetch_addr),
      .instr        (instr),
      .tx_data      (tx_data),
      .tx_valid     (!tx_empty),
      .tx_pop       (tx_pop),
      .rx_data      (rx_data),
      .rx_ready     (!rx_full),
      .rx_push      (rx_push),
      .flag_set     (flag_set),
      .pin_level    (pin_level),
      .uo_out       (uo_out),
      .uio_out      (uio_out),
      .uio_oe       (uio_oe)
  );

endmodule
