/*
 * Protocol emulator: a small programmable engine for bit-level protocols.
 *
 * The host (the demo board's RP2350) loads a program over SPI and exchanges
 * bytes with it through two FIFOs. The program drives and reads the pins.
 *
 *   ui[5]  host SPI CS (active low)     uo[7]  host SPI MISO
 *   ui[6]  host SPI SCK
 *   ui[7]  host SPI MOSI
 *
 *   ui[0..7]   program inputs  0-7  (5-7 also carry the host SPI)
 *   uo[0..6]   program outputs 0-6  (output 7 is the host's MISO)
 *   uio[0..7]  program inputs and outputs 8-15
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module tt_um_hem810_protocol_emulator (
    input  wire [7:0] ui_in,    // Dedicated inputs
    output wire [7:0] uo_out,   // Dedicated outputs
    input  wire [7:0] uio_in,   // IOs: Input path
    output wire [7:0] uio_out,  // IOs: Output path
    output wire [7:0] uio_oe,   // IOs: Enable path (active high: 0=input, 1=output)
    input  wire       ena,      // always 1 when the design is powered, so you can ignore it
    input  wire       clk,      // clock
    input  wire       rst_n     // reset_n - low to reset
);

  localparam ADDR_W = 6;  // 64 instructions of program memory

  // Every input goes through two flip-flops before anything uses it. The
  // program therefore sees its inputs two clocks late.
  reg [7:0] ui_meta, ui_sync;
  reg [7:0] uio_meta, uio_sync;
  always @(posedge clk) begin
    ui_meta  <= ui_in;
    ui_sync  <= ui_meta;
    uio_meta <= uio_in;
    uio_sync <= uio_meta;
  end

  wire              run;
  wire [      15:0] cfg_clkdiv;
  wire              cfg_msb_first;
  wire [       7:0] cfg_opendrain;
  wire [       3:0] cfg_side_pin;
  wire [       3:0] cfg_esc_pin;
  wire [ADDR_W-1:0] cfg_esc_addr;
  wire [ADDR_W-1:0] cfg_last;
  wire              prog_we;
  wire [ADDR_W-1:0] prog_addr;
  wire [      15:0] prog_wdata;
  wire              fifo_clear;
  wire              tx_wr;
  wire [       7:0] tx_wdata;
  wire [       2:0] tx_level;
  wire              rx_rd;
  wire [       7:0] rx_rdata;
  wire [       2:0] rx_level;
  wire [       3:0] flags;
  wire [       3:0] flags_clear;

  wire              host_miso;
  wire [       7:0] core_uo;

  pemu_host #(
      .ADDR_W(ADDR_W)
  ) u_host (
      .clk          (clk),
      .rst_n        (rst_n),
      .spi_cs_n     (ui_sync[5]),
      .spi_sck      (ui_sync[6]),
      .spi_mosi     (ui_sync[7]),
      .spi_miso     (host_miso),
      .run          (run),
      .cfg_clkdiv   (cfg_clkdiv),
      .cfg_msb_first(cfg_msb_first),
      .cfg_opendrain(cfg_opendrain),
      .cfg_side_pin (cfg_side_pin),
      .cfg_esc_pin  (cfg_esc_pin),
      .cfg_esc_addr (cfg_esc_addr),
      .cfg_last     (cfg_last),
      .prog_we      (prog_we),
      .prog_addr    (prog_addr),
      .prog_wdata   (prog_wdata),
      .fifo_clear   (fifo_clear),
      .tx_wr        (tx_wr),
      .tx_wdata     (tx_wdata),
      .tx_level     (tx_level),
      .rx_rd        (rx_rd),
      .rx_rdata     (rx_rdata),
      .rx_level     (rx_level),
      .flags        (flags),
      .flags_clear  (flags_clear)
  );

  pemu_core #(
      .ADDR_W(ADDR_W)
  ) u_core (
      .clk          (clk),
      .rst_n        (rst_n),
      .run          (run),
      .cfg_clkdiv   (cfg_clkdiv),
      .cfg_msb_first(cfg_msb_first),
      .cfg_opendrain(cfg_opendrain),
      .cfg_side_pin (cfg_side_pin),
      .cfg_esc_pin  (cfg_esc_pin),
      .cfg_esc_addr (cfg_esc_addr),
      .cfg_last     (cfg_last),
      .prog_we      (prog_we),
      .prog_addr    (prog_addr),
      .prog_wdata   (prog_wdata),
      .fifo_clear   (fifo_clear),
      .flags        (flags),
      .flags_clear  (flags_clear),
      .tx_wr        (tx_wr),
      .tx_wdata     (tx_wdata),
      .tx_level     (tx_level),
      .rx_rd        (rx_rd),
      .rx_rdata     (rx_rdata),
      .rx_level     (rx_level),
      .ui_in        (ui_sync),
      .uio_in       (uio_sync),
      .uo_out       (core_uo),
      .uio_out      (uio_out),
      .uio_oe       (uio_oe)
  );

  assign uo_out = {host_miso, core_uo[6:0]};

  wire _unused = &{ena, core_uo[7], 1'b0};

endmodule
