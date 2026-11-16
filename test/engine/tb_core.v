`default_nettype none
`timescale 1ns / 1ps

/* Instantiates the core and exposes its ports to the cocotb tests in
   test_engine.py, which also read the engine's registers through the hierarchy.
*/
module tb_core ();

  initial begin
    $dumpfile("tb_core.fst");
    $dumpvars(0, tb_core);
    #1;
  end

  localparam ADDR_W = 6;

  reg               clk;
  reg               rst_n;
  reg               run;

  reg  [      15:0] cfg_clkdiv;
  reg               cfg_msb_first;
  reg  [       7:0] cfg_opendrain;
  reg  [       3:0] cfg_side_pin;
  reg  [       3:0] cfg_esc_pin;
  reg  [ADDR_W-1:0] cfg_esc_addr;
  reg  [ADDR_W-1:0] cfg_last;

  reg               prog_we;
  reg  [ADDR_W-1:0] prog_addr;
  reg  [      15:0] prog_wdata;

  reg               tx_wr;
  reg  [       7:0] tx_wdata;
  wire [       2:0] tx_level;

  wire [       3:0] flags;
  reg  [       3:0] flags_clear;

  reg               rx_rd;
  wire [       7:0] rx_rdata;
  wire [       2:0] rx_level;

  reg  [       7:0] ui_in;
  reg  [       7:0] uio_in;
  wire [       7:0] uo_out;
  wire [       7:0] uio_out;
  wire [       7:0] uio_oe;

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
      .fifo_clear   (1'b0),
      .flags        (flags),
      .flags_clear  (flags_clear),
      .tx_wr        (tx_wr),
      .tx_wdata     (tx_wdata),
      .tx_level     (tx_level),
      .rx_rd        (rx_rd),
      .rx_rdata     (rx_rdata),
      .rx_level     (rx_level),
      .ui_in        (ui_in),
      .uio_in       (uio_in),
      .uo_out       (uo_out),
      .uio_out      (uio_out),
      .uio_oe       (uio_oe)
  );

endmodule
