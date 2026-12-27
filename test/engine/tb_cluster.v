`default_nettype none
`timescale 1ns / 1ps

/* Instantiates the cluster (four engines, program memory, pins and registers)
   and exposes its ports to the cocotb tests in test_engine.py, which also
   read each engine's registers through the hierarchy.
*/
module tb_cluster ();

  initial begin
    $dumpfile("tb_cluster.fst");
    $dumpvars(0, tb_cluster);
    #1;
  end

  reg        clk;
  reg        rst_n;

  reg        bus_sel;
  reg  [1:0] bus_engine;
  reg  [4:0] bus_reg;
  reg        bus_wr;
  reg  [7:0] bus_wdata;
  reg        bus_rd;
  wire [7:0] bus_rdata;
  wire       bus_rvalid;
  wire [7:0] summary;

  reg  [7:0] ui_in;
  reg  [7:0] uio_in;
  reg        rxd_half;
  wire       bus_room;
  wire       link_wide;
  wire [7:0] uo_out;
  wire [7:0] uio_out;
  wire [7:0] uio_oe;

  pemu_cluster u_cluster (
      .clk       (clk),
      .rst_n     (rst_n),
      .bus_sel   (bus_sel),
      .bus_engine(bus_engine),
      .bus_reg   (bus_reg),
      .bus_wr    (bus_wr),
      .bus_wdata (bus_wdata),
      .bus_rd    (bus_rd),
      .bus_rdata (bus_rdata),
      .bus_rvalid(bus_rvalid),
      .summary   (summary),
      .bus_room  (bus_room),
      .link_wide (link_wide),
      .ui_in     (ui_in),
      .uio_in    (uio_in),
      .rxd_half  (rxd_half),
      .uo_out    (uo_out),
      .uio_out   (uio_out),
      .uio_oe    (uio_oe)
  );

endmodule
