/*
 * Host interface: an SPI target (mode 0, MSB first) that turns transactions
 * into register accesses on pemu_cluster.v. sw/pemu/host.py is the host side
 * and describes the register map.
 *
 * A transaction is one command byte, then data bytes, with CS low throughout:
 *   command   bit 7 = 1 to read, 0 to write; bits 6:5 = engine; bits 4:0 = register
 *   data      written to, or read from, the register. After each data byte
 *             the register number goes up by one, except FIFO (1) and the
 *             registers from PROG_DATA (21) up, which stay put so that they
 *             take a stream of bytes.
 * While the command byte is clocked in, the cluster's SUMMARY is clocked out.
 *
 * Everything runs on clk: SCK is sampled, so each SCK phase must last at
 * least four clk periods (SCK no faster than clk/8).
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_host (
    input  wire       clk,
    input  wire       rst_n,

    // SPI. The inputs must already be synchronised to clk.
    input  wire       spi_cs_n,
    input  wire       spi_sck,
    input  wire       spi_mosi,
    output wire       spi_miso,

    // To the cluster
    output wire       bus_sel,
    output reg  [1:0] bus_engine,
    output reg  [4:0] bus_reg,
    output wire       bus_wr,
    output wire [7:0] bus_wdata,
    output wire       bus_rd,
    input  wire [7:0] bus_rdata,
    input  wire       bus_rvalid,
    input  wire [7:0] summary
);

  localparam [4:0] REG_FIFO = 5'd1, REG_PROG_DATA = 5'd21;

  // ---- SPI edges ---------------------------------------------------------

  reg cs_n_q, sck_q;
  always @(posedge clk) begin
    if (!rst_n) begin
      cs_n_q <= 1'b1;
      sck_q  <= 1'b0;
    end else begin
      cs_n_q <= spi_cs_n;
      sck_q  <= spi_sck;
    end
  end

  wire selected = !spi_cs_n;
  wire xfer_start = selected && cs_n_q;
  wire sck_rise = selected && !cs_n_q && spi_sck && !sck_q;
  wire sck_fall = selected && !cs_n_q && !spi_sck && sck_q;

  // ---- Bytes -------------------------------------------------------------

  reg [2:0] bit_cnt;   // bits received of the current byte
  reg [6:0] sh_in;
  reg [7:0] sh_out;
  reg       have_cmd;  // the command byte has arrived
  reg       is_read;
  reg       rd_valid;  // the byte being clocked out came from a FIFO

  wire [7:0] byte_in   = {sh_in, spi_mosi};
  wire       byte_done = sck_rise && (bit_cnt == 3'd7);
  wire       data_done = byte_done && have_cmd;

  assign spi_miso  = sh_out[7];
  assign bus_sel   = selected;
  assign bus_wr    = data_done && !is_read;
  assign bus_wdata = byte_in;
  // Only take a byte out of a FIFO once the host has clocked all of it out,
  // and only if it was there when the host started on it.
  assign bus_rd    = data_done && is_read && rd_valid;

  always @(posedge clk) begin
    if (!rst_n) begin
      bit_cnt    <= 3'd0;
      sh_in      <= 7'd0;
      sh_out     <= 8'd0;
      have_cmd   <= 1'b0;
      is_read    <= 1'b0;
      bus_engine <= 2'd0;
      bus_reg    <= 5'd0;
      rd_valid   <= 1'b0;
    end else if (!selected) begin
      bit_cnt  <= 3'd0;
      have_cmd <= 1'b0;
      is_read  <= 1'b0;
      rd_valid <= 1'b0;
    end else begin
      if (xfer_start) sh_out <= summary;

      if (sck_rise) begin
        sh_in   <= byte_in[6:0];
        bit_cnt <= bit_cnt + 3'd1;
      end

      if (sck_fall) begin
        if (bit_cnt == 3'd0) begin
          // A byte has just finished: put the next one on MISO.
          sh_out   <= is_read ? bus_rdata : 8'h00;
          rd_valid <= is_read && bus_rvalid;
        end else begin
          sh_out <= {sh_out[6:0], 1'b0};
        end
      end

      if (byte_done) begin
        if (!have_cmd) begin
          have_cmd   <= 1'b1;
          is_read    <= byte_in[7];
          bus_engine <= byte_in[6:5];
          bus_reg    <= byte_in[4:0];
        end else if (bus_reg != REG_FIFO && bus_reg < REG_PROG_DATA) begin
          bus_reg <= bus_reg + 5'd1;
        end
      end
    end
  end

endmodule
