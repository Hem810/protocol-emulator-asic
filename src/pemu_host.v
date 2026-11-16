/*
 * Host interface: an SPI target (mode 0, MSB first) with a small register map.
 * The host loads the program and its settings, starts and stops the engine,
 * and exchanges FIFO bytes through it. sw/pemu/host.py is the host side.
 *
 * A transaction is one command byte, then data bytes, with CS low throughout:
 *   command   bit 7 = 1 to read, 0 to write; bits 3:0 = register
 *   data      written to, or read from, the register. After each data byte
 *             the register number goes up by one, until it reaches PROG_DATA;
 *             PROG_DATA and above stay put, so they take a stream of bytes.
 * While the command byte is clocked in, STATUS is clocked out.
 *
 *   0  CTRL       bit 0 = run, bit 1 = empty both FIFOs and clear the flags
 *                 (write only)
 *   1  STATUS     read only: bit 7 = run, bits 6:4 = RX FIFO level,
 *                 bit 3 = a flag is set, bits 2:0 = TX FIFO level
 *   2  CLKDIV_L   clocks per tick, minus one
 *   3  CLKDIV_H
 *   4  PINCFG     bit 4 = shift MSB first, bits 3:0 = side pin
 *   5  OPENDRAIN  bit n = uio[n] is open drain
 *   6  ESC_PIN    bits 3:0 = escape pin
 *   7  ESC_ADDR   escape address
 *   8  LAST       address of the program's last instruction
 *   9  PROG_ADDR  where the next PROG_DATA word goes
 *  10  PROG_DATA  write only: instructions, high byte then low byte
 *  11  FIFO       write: a byte for the TX FIFO; read: a byte from the RX FIFO
 *  12  FLAGS      bits 3:0 = the program's flags; writing 1 to a bit clears it
 *  15  ID         read only: 0x50
 *
 * Registers 2 to 10 can only be written while run is 0. A write to a full TX
 * FIFO is dropped; a read from an empty RX FIFO returns 0. Read STATUS first.
 *
 * Everything runs on clk: SCK is sampled, so each SCK phase must last at
 * least four clk periods (SCK no faster than clk/8).
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_host #(
    parameter ADDR_W = 6
) (
    input  wire              clk,
    input  wire              rst_n,

    // SPI. The inputs must already be synchronised to clk.
    input  wire              spi_cs_n,
    input  wire              spi_sck,
    input  wire              spi_mosi,
    output wire              spi_miso,

    // To the core
    output reg               run,
    output reg  [      15:0] cfg_clkdiv,
    output reg               cfg_msb_first,
    output reg  [       7:0] cfg_opendrain,
    output reg  [       3:0] cfg_side_pin,
    output reg  [       3:0] cfg_esc_pin,
    output reg  [ADDR_W-1:0] cfg_esc_addr,
    output reg  [ADDR_W-1:0] cfg_last,
    output wire              prog_we,
    output reg  [ADDR_W-1:0] prog_addr,
    output wire [      15:0] prog_wdata,
    output wire              fifo_clear,
    output wire              tx_wr,
    output wire [       7:0] tx_wdata,
    input  wire [       2:0] tx_level,
    output wire              rx_rd,
    input  wire [       7:0] rx_rdata,
    input  wire [       2:0] rx_level,
    input  wire [       3:0] flags,
    output wire [       3:0] flags_clear
);

  localparam [3:0] REG_CTRL = 4'd0, REG_STATUS = 4'd1, REG_CLKDIV_L = 4'd2, REG_CLKDIV_H = 4'd3;
  localparam [3:0] REG_PINCFG = 4'd4, REG_OPENDRAIN = 4'd5, REG_ESC_PIN = 4'd6, REG_ESC_ADDR = 4'd7;
  localparam [3:0] REG_LAST = 4'd8, REG_PROG_ADDR = 4'd9, REG_PROG_DATA = 4'd10, REG_FIFO = 4'd11;
  localparam [3:0] REG_FLAGS = 4'd12, REG_ID = 4'd15;
  localparam [7:0] ID = 8'h50;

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
  reg [3:0] addr;      // register for the next data byte
  reg       have_hi;   // the high byte of an instruction has arrived
  reg [7:0] prog_hi;
  reg       rd_valid;  // the byte being clocked out came from the RX FIFO

  wire [7:0] byte_in   = {sh_in, spi_mosi};
  wire       byte_done = sck_rise && (bit_cnt == 3'd7);
  wire       data_done = byte_done && have_cmd;
  wire       wr        = data_done && !is_read;

  wire [7:0] status = {run, rx_level, |flags, tx_level};
  wire       rx_has_data = (rx_level != 3'd0);

  reg [7:0] rdata;
  always @(*) begin
    case (addr)
      REG_CTRL:      rdata = {7'd0, run};
      REG_STATUS:    rdata = status;
      REG_CLKDIV_L:  rdata = cfg_clkdiv[7:0];
      REG_CLKDIV_H:  rdata = cfg_clkdiv[15:8];
      REG_PINCFG:    rdata = {3'd0, cfg_msb_first, cfg_side_pin};
      REG_OPENDRAIN: rdata = cfg_opendrain;
      REG_ESC_PIN:   rdata = {4'd0, cfg_esc_pin};
      REG_ESC_ADDR:  rdata = {{(8 - ADDR_W) {1'b0}}, cfg_esc_addr};
      REG_LAST:      rdata = {{(8 - ADDR_W) {1'b0}}, cfg_last};
      REG_PROG_ADDR: rdata = {{(8 - ADDR_W) {1'b0}}, prog_addr};
      REG_FIFO:      rdata = rx_has_data ? rx_rdata : 8'h00;
      REG_FLAGS:     rdata = {4'd0, flags};
      REG_ID:        rdata = ID;
      default:       rdata = 8'h00;
    endcase
  end

  assign spi_miso   = sh_out[7];

  assign fifo_clear = wr && (addr == REG_CTRL) && byte_in[1];
  assign prog_we    = wr && (addr == REG_PROG_DATA) && have_hi && !run;
  assign prog_wdata = {prog_hi, byte_in};
  assign tx_wr      = wr && (addr == REG_FIFO);
  assign tx_wdata   = byte_in;
  assign flags_clear = (wr && (addr == REG_FLAGS)) ? byte_in[3:0] : 4'd0;
  // Only take a byte out of the RX FIFO once the host has clocked all of it
  // out, and only if it was there when the host started on it.
  assign rx_rd      = data_done && is_read && (addr == REG_FIFO) && rd_valid;

  always @(posedge clk) begin
    if (!rst_n) begin
      run           <= 1'b0;
      cfg_clkdiv    <= 16'd0;
      cfg_msb_first <= 1'b0;
      cfg_opendrain <= 8'd0;
      cfg_side_pin  <= 4'd0;
      cfg_esc_pin   <= 4'd0;
      cfg_esc_addr  <= {ADDR_W{1'b0}};
      cfg_last      <= {ADDR_W{1'b0}};
      prog_addr     <= {ADDR_W{1'b0}};
      bit_cnt       <= 3'd0;
      sh_in         <= 7'd0;
      sh_out        <= 8'd0;
      have_cmd      <= 1'b0;
      is_read       <= 1'b0;
      addr          <= 4'd0;
      have_hi       <= 1'b0;
      prog_hi       <= 8'd0;
      rd_valid      <= 1'b0;
    end else if (!selected) begin
      bit_cnt  <= 3'd0;
      have_cmd <= 1'b0;
      is_read  <= 1'b0;
      have_hi  <= 1'b0;
      rd_valid <= 1'b0;
    end else begin
      if (xfer_start) sh_out <= status;

      if (sck_rise) begin
        sh_in   <= byte_in[6:0];
        bit_cnt <= bit_cnt + 3'd1;
      end

      if (sck_fall) begin
        if (bit_cnt == 3'd0) begin
          // A byte has just finished: put the next one on MISO.
          sh_out   <= is_read ? rdata : 8'h00;
          rd_valid <= is_read && (addr == REG_FIFO) && rx_has_data;
        end else begin
          sh_out <= {sh_out[6:0], 1'b0};
        end
      end

      if (byte_done) begin
        if (!have_cmd) begin
          have_cmd <= 1'b1;
          is_read  <= byte_in[7];
          addr     <= byte_in[3:0];
        end else if (addr < REG_PROG_DATA) begin
          addr <= addr + 4'd1;
        end
      end

      if (wr) begin
        case (addr)
          REG_CTRL: run <= byte_in[0];
          REG_CLKDIV_L: if (!run) cfg_clkdiv[7:0] <= byte_in;
          REG_CLKDIV_H: if (!run) cfg_clkdiv[15:8] <= byte_in;
          REG_PINCFG:
          if (!run) begin
            cfg_msb_first <= byte_in[4];
            cfg_side_pin  <= byte_in[3:0];
          end
          REG_OPENDRAIN: if (!run) cfg_opendrain <= byte_in;
          REG_ESC_PIN: if (!run) cfg_esc_pin <= byte_in[3:0];
          REG_ESC_ADDR: if (!run) cfg_esc_addr <= byte_in[ADDR_W-1:0];
          REG_LAST: if (!run) cfg_last <= byte_in[ADDR_W-1:0];
          REG_PROG_ADDR: if (!run) prog_addr <= byte_in[ADDR_W-1:0];
          REG_PROG_DATA: begin
            if (!have_hi) begin
              prog_hi <= byte_in;
              have_hi <= 1'b1;
            end else begin
              have_hi <= 1'b0;
              if (!run) prog_addr <= prog_addr + 1'b1;
            end
          end
          default: ;
        endcase
      end
    end
  end

endmodule
