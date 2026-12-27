/*
 * Protocol emulator: four small programmable engines for bit-level protocols.
 *
 * The host (the demo board's RP2350) loads programs over SPI and exchanges
 * bytes with each engine through its FIFOs. The programs drive and read the pins.
 *
 *   ui[5]  host SPI CS (active low)     uo[7]  host SPI MISO
 *   ui[6]  host SPI SCK
 *   ui[7]  host SPI MOSI
 *
 *   ui[0..7]   program inputs  0-7  (5-7 also carry the host SPI)
 *   uo[0..6]   program outputs 0-6  (output 7 is the host's MISO)
 *   uio[0..7]  program inputs and outputs 8-15
 *
 * With the wide link on (sw/pemu/host.py), ui[2:0] and uo[6:4] carry three more
 * bits of the host's data each way, and uo[3] its handshake. With the
 * Manchester decoder on (sw/pemu/manchester.py), it listens to ui[3], and
 * programs read what it finds in place of ui[2:0].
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

  // Every input goes through two flip-flops before anything uses it. The
  // programs therefore see their inputs two clocks late.
  reg [7:0] ui_meta, ui_sync;
  reg [7:0] uio_meta, uio_sync;
  always @(posedge clk) begin
    ui_meta  <= ui_in;
    ui_sync  <= ui_meta;
    uio_meta <= uio_in;
    uio_sync <= uio_meta;
  end

  // The Manchester decoder samples its line on both edges of the clock. This is
  // the sample half a clock before the one in ui_sync[3].
  reg rxd_fall, rxd_meta, rxd_sync;
  always @(negedge clk) rxd_fall <= ui_in[3];
  always @(posedge clk) begin
    rxd_meta <= rxd_fall;
    rxd_sync <= rxd_meta;
  end

  wire       bus_sel;
  wire [1:0] bus_engine;
  wire [4:0] bus_reg;
  wire       bus_wr;
  wire [7:0] bus_wdata;
  wire       bus_rd;
  wire [7:0] bus_rdata;
  wire       bus_rvalid;
  wire       bus_room;
  wire       link_wide;
  wire [2:0] host_lanes;
  wire       host_handshake;
  wire [7:0] summary;

  wire       host_miso;
  wire [7:0] cluster_uo;

  pemu_host u_host (
      .clk       (clk),
      .rst_n     (rst_n),
      .spi_cs_n  (ui_sync[5]),
      .spi_sck   (ui_sync[6]),
      .spi_mosi  (ui_sync[7]),
      .spi_miso  (host_miso),
      .wide         (link_wide),
      .spi_in_lanes (ui_sync[2:0]),
      .spi_out_lanes(host_lanes),
      .spi_handshake(host_handshake),
      .bus_sel   (bus_sel),
      .bus_engine(bus_engine),
      .bus_reg   (bus_reg),
      .bus_wr    (bus_wr),
      .bus_wdata (bus_wdata),
      .bus_rd    (bus_rd),
      .bus_rdata (bus_rdata),
      .bus_rvalid(bus_rvalid),
      .bus_room  (bus_room),
      .summary   (summary)
  );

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
      .bus_room  (bus_room),
      .link_wide (link_wide),
      .summary   (summary),
      .ui_in     (ui_sync),
      .uio_in    (uio_sync),
      .rxd_half  (rxd_sync),
      .uo_out    (cluster_uo),
      .uio_out   (uio_out),
      .uio_oe    (uio_oe)
  );

  assign uo_out = {host_miso, link_wide ? {host_lanes, host_handshake} : cluster_uo[6:3], cluster_uo[2:0]};

  wire _unused = &{ena, cluster_uo[7], 1'b0};

endmodule
