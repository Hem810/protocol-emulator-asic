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
  wire       data_done = byte_done && have_cmd && rst_n;  // no register access in reset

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

`ifdef FORMAL
  // The interface does what the comment at the top says (formal/run.py proves
  // it). A reference decoder, written from that description, counts SCK
  // rising edges from the moment CS falls, and from that alone says when each
  // register access happens, which register it is for, what is written, and
  // what MISO shows at each rising edge. One assumption: SPI mode 0, so SCK is
  // low when CS falls.
  reg       f_past_valid = 1'b0;
  reg       f_cs_q, f_sck_q;  // the inputs a clock ago
  reg [2:0] f_bit;            // rising edges so far in this byte
  reg       f_cmd_in;         // the command byte has arrived
  reg [7:0] f_cmd;
  reg [6:0] f_last;           // the last seven MOSI bits
  reg [4:0] f_reg;            // the register for the current data byte
  reg [7:0] f_out;            // the byte going out on MISO
  reg       f_valid;          // it is a FIFO byte
  wire       f_sel = !spi_cs_n;
  wire       f_rise = f_sel && !f_cs_q && spi_sck && !f_sck_q;
  wire       f_fall = f_sel && !f_cs_q && !spi_sck && f_sck_q;
  wire       f_end = f_rise && f_bit == 3'd7;  // the last bit of a byte
  wire [7:0] f_byte = {f_last, spi_mosi};
  wire       f_read = f_cmd_in && f_cmd[7];

  initial assume (!rst_n);
  always @(*) if (f_sel && f_cs_q) assume (!spi_sck);

  always @(posedge clk) begin
    f_past_valid <= 1'b1;
    if (!rst_n) begin
      f_cs_q   <= 1'b1;
      f_sck_q  <= 1'b0;
      f_last   <= 7'd0;
      f_bit    <= 3'd0;
      f_cmd_in <= 1'b0;
      f_valid  <= 1'b0;
    end else begin
      f_cs_q  <= spi_cs_n;
      f_sck_q <= spi_sck;
      if (!f_sel) begin
        f_bit    <= 3'd0;
        f_cmd_in <= 1'b0;
        f_valid  <= 1'b0;
      end else begin
        if (f_cs_q) f_out <= summary;  // CS has just fallen
        if (f_rise) begin
          f_last <= f_byte[6:0];
          f_bit  <= f_bit + 3'd1;
          if (f_end && !f_cmd_in) begin
            f_cmd_in <= 1'b1;
            f_cmd    <= f_byte;
            f_reg    <= f_byte[4:0];
          end else if (f_end && f_reg != 5'd1 && f_reg < 5'd21) begin
            f_reg <= f_reg + 5'd1;
          end
        end
        if (f_fall && f_bit == 3'd0) begin  // a byte is done: the next one goes out
          f_out   <= f_read ? bus_rdata : 8'h00;
          f_valid <= f_read && bus_rvalid;
        end
      end
    end
  end

  wire [2:0] f_shifted = f_sck_q ? f_bit - 3'd1 : f_bit;  // MISO shifts on falling edges
  always @(*) begin
    if (f_past_valid) begin
      // What the rest of the chip sees
      assert (bus_sel == f_sel);
      assert (bus_wr == (rst_n && f_end && f_cmd_in && !f_cmd[7]));
      assert (bus_rd == (rst_n && f_end && f_read && f_valid));
      if (bus_wr) assert (bus_wdata == f_byte);
      if (f_cmd_in) assert (bus_engine == f_cmd[6:5] && bus_reg == f_reg);
      if (f_rise) assert (spi_miso == f_out[3'd7-f_bit]);
      // How the state relates to the reference's (needed for the proof)
      assert (cs_n_q == f_cs_q && sck_q == f_sck_q);
      assert (bit_cnt == f_bit && have_cmd == f_cmd_in && is_read == f_read && rd_valid == f_valid);
      assert (sh_in == f_last);
      if (!cs_n_q) assert (sh_out == f_out << f_shifted);
    end
  end
`endif

endmodule
