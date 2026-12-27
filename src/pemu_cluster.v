/*
 * Protocol emulator cluster: four engines, the program memory they share, the
 * pins they share, and the host's register map (sw/pemu/host.py describes it;
 * pemu_host.v turns SPI transactions into the register accesses below).
 *
 * Program memory is eight blocks of 32 instructions. Each block has one read
 * port, used by the engine that owns it (BLOCKS registers), so an engine can
 * only run code from its own blocks and engines never wait for each other.
 *
 * Outputs: an output is high if any engine drives it high; an open-drain pin
 * is low if any engine pulls it low. Every engine reads the pins as the chip
 * drives them, so it sees another engine's outputs on the next clock.
 *
 * The chip model in sw/pemu/chip.py is the golden model; test/engine runs the
 * two side by side.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_cluster (
    input  wire       clk,
    input  wire       rst_n,

    // Register access. One access per clock at most.
    input  wire       bus_sel,     // a transaction is open; half an instruction is dropped when it closes
    input  wire [1:0] bus_engine,  // for registers 0-15
    input  wire [4:0] bus_reg,
    input  wire       bus_wr,      // write bus_wdata to the register
    input  wire [7:0] bus_wdata,
    input  wire       bus_rd,      // the host has taken bus_rdata: a FIFO byte leaves its FIFO
    output reg  [7:0] bus_rdata,   // the register's value, for the host to read
    output wire       bus_rvalid,  // bus_rdata is a FIFO byte (the FIFO is not empty)
    output wire       bus_room,    // the engine's TX FIFO has room for a byte
    output reg        link_wide,   // the host wants data bytes four bits at a time
    output wire [7:0] summary,     // bit n: engine n has bytes for the host; bit 4 + n: it set a flag

    // Pins. The inputs must already be synchronised to clk.
    input  wire [7:0] ui_in,
    input  wire [7:0] uio_in,
    input  wire       rxd_half,    // ui_in[3] half a clock earlier, for the Manchester decoder
    output wire [7:0] uo_out,
    output wire [7:0] uio_out,
    output wire [7:0] uio_oe
);

  localparam ENGINES = 4;
  localparam BLOCKS = 8;

  localparam [4:0] REG_FIFO = 5'd1, REG_CTRL = 5'd16, REG_CLEAR = 5'd17, REG_BLOCKS_LO = 5'd18;
  localparam [4:0] REG_BLOCKS_HI = 5'd19, REG_PROG_ADDR = 5'd20, REG_PROG_DATA = 5'd21, REG_ID = 5'd31;
  localparam [4:0] REG_LINK = 5'd22, REG_DECODE = 5'd23;
  localparam [7:0] ID = 8'h53;

  wire       engine_reg = !bus_reg[4];
  wire       global_wr = bus_wr && !engine_reg;

  // ---- Chip registers -------------------------------------------------------

  reg [ENGINES-1:0] run;
  reg [   2*BLOCKS-1:0] owner;  // two bits per block
  reg [         7:0] prog_addr;
  reg                have_hi;  // the high byte of an instruction has arrived
  reg [         7:0] prog_hi;
  reg                decode_on;  // the Manchester decoder is on

  wire [ENGINES-1:0] clear = (global_wr && bus_reg == REG_CLEAR) ? bus_wdata[ENGINES-1:0] : {ENGINES{1'b0}};

  // A word goes in only if the engine that owns its block is halted.
  wire [2:0] prog_block = prog_addr[7:5];
  wire [1:0] prog_owner = owner[2*prog_block+:2];
  wire       prog_data = global_wr && bus_reg == REG_PROG_DATA;
  wire       prog_we = prog_data && have_hi && !run[prog_owner];

  always @(posedge clk) begin
    if (!rst_n) begin
      run       <= {ENGINES{1'b0}};
      owner     <= {2 * BLOCKS{1'b0}};
      prog_addr <= 8'd0;
      have_hi   <= 1'b0;
      prog_hi   <= 8'd0;
      link_wide     <= 1'b0;
      decode_on     <= 1'b0;
    end else begin
      if (!bus_sel) have_hi <= 1'b0;
      if (global_wr) begin
        case (bus_reg)
          // Bits 7:4 pick the engines to change, bits 3:0 are their new run bits.
          REG_CTRL: run <= (run & ~bus_wdata[7:4]) | (bus_wdata[3:0] & bus_wdata[7:4]);
          REG_BLOCKS_LO: owner[7:0] <= bus_wdata;
          REG_BLOCKS_HI: owner[15:8] <= bus_wdata;
          REG_PROG_ADDR: prog_addr <= bus_wdata;
          REG_LINK: link_wide <= bus_wdata[0];
          REG_DECODE: decode_on <= bus_wdata[0];
          REG_PROG_DATA: begin
            if (!have_hi) begin
              prog_hi <= bus_wdata;
              have_hi <= 1'b1;
            end else begin
              have_hi <= 1'b0;
              if (prog_we) prog_addr <= prog_addr + 8'd1;
            end
          end
          default: ;
        endcase
      end
    end
  end

  // ---- Engines --------------------------------------------------------------

  wire [   8*ENGINES-1:0] fetch_addr;
  wire [  16*ENGINES-1:0] instr;
  wire [   8*ENGINES-1:0] core_rdata;
  wire [     ENGINES-1:0] rx_ready;
  wire [     ENGINES-1:0] tx_full;
  wire [     ENGINES-1:0] flagged;
  wire [   8*ENGINES-1:0] core_uo;
  wire [   8*ENGINES-1:0] core_uio_out;
  wire [   8*ENGINES-1:0] core_uio_oe;
  wire [          15:0] level;

  genvar e;
  generate
    for (e = 0; e < ENGINES; e = e + 1) begin : g_engine
      wire mine = engine_reg && bus_engine == e;

      pemu_core u_core (
          .clk       (clk),
          .rst_n     (rst_n),
          .run       (run[e]),
          .clear     (clear[e]),
          .wr        (bus_wr && mine),
          .rd        (bus_rd && mine),
          .reg_addr  (bus_reg[3:0]),
          .wdata     (bus_wdata),
          .rdata     (core_rdata[8*e+:8]),
          .rx_ready  (rx_ready[e]),
          .tx_full   (tx_full[e]),
          .flagged   (flagged[e]),
          .fetch_addr(fetch_addr[8*e+:8]),
          .instr     (instr[16*e+:16]),
          .pin_level (level),
          .uo_out    (core_uo[8*e+:8]),
          .uio_out   (core_uio_out[8*e+:8]),
          .uio_oe    (core_uio_oe[8*e+:8])
      );
    end
  endgenerate

  // ---- Program memory -------------------------------------------------------

  // Each block is read at the address its owner fetches.
  wire [16*BLOCKS-1:0] block_rdata;

  genvar b;
  generate
    for (b = 0; b < BLOCKS; b = b + 1) begin : g_block
      wire [1:0] own = owner[2*b+:2];

      pemu_progmem #(
          .ADDR_W(5)
      ) u_mem (
          .clk  (clk),
          .rst_n(rst_n),
          .we   (prog_we && prog_block == b),
          .waddr(prog_addr[4:0]),
          .wdata({prog_hi, bus_wdata}),
          .raddr(fetch_addr[8*own+:5]),
          .rdata(block_rdata[16*b+:16])
      );
    end
  endgenerate

  // An engine's instruction comes from the block it fetched from on the
  // previous clock: the block of its pc.
  generate
    for (e = 0; e < ENGINES; e = e + 1) begin : g_fetch
      reg [2:0] block;
      always @(posedge clk) block <= fetch_addr[8*e+5+:3];
      assign instr[16*e+:16] = block_rdata[16*block+:16];
    end
  endgenerate

  // ---- Pins -----------------------------------------------------------------

  reg [7:0] uo_any, oe_any, high_any;
  integer i;
  always @(*) begin
    uo_any   = 8'd0;
    oe_any   = 8'd0;
    high_any = 8'd0;
    for (i = 0; i < ENGINES; i = i + 1) begin
      uo_any   = uo_any | core_uo[8*i+:8];
      oe_any   = oe_any | core_uio_oe[8*i+:8];
      high_any = high_any | (core_uio_out[8*i+:8] & core_uio_oe[8*i+:8]);
    end
  end

  assign uo_out  = uo_any;
  assign uio_oe  = oe_any;
  assign uio_out = high_any;

  // While the Manchester decoder is on, what it finds takes the place of ui[2:0].
  wire decoded_data, decoded_strobe, decoded_carrier;
  pemu_manchester u_manchester (
      .clk    (clk),
      .rst_n  (rst_n),
      .on     (decode_on),
      .half   (rxd_half),
      .full   (ui_in[3]),
      .data   (decoded_data),
      .strobe (decoded_strobe),
      .carrier(decoded_carrier)
  );
  wire [2:0] ui_low = decode_on ? {decoded_carrier, decoded_strobe, decoded_data} : ui_in[2:0];

  assign level   = {(oe_any & high_any) | (~oe_any & uio_in), ui_in[7:3], ui_low};

  // ---- Register reads -------------------------------------------------------

  wire [7:0] core_sel = core_rdata[8*bus_engine+:8];

  always @(*) begin
    if (engine_reg) bus_rdata = core_sel;
    else
      case (bus_reg)
        REG_CTRL:      bus_rdata = {{(8 - ENGINES) {1'b0}}, run};
        REG_BLOCKS_LO: bus_rdata = owner[7:0];
        REG_BLOCKS_HI: bus_rdata = owner[15:8];
        REG_PROG_ADDR: bus_rdata = prog_addr;
        REG_LINK:      bus_rdata = {7'd0, link_wide};
        REG_DECODE:    bus_rdata = {7'd0, decode_on};
        REG_ID:        bus_rdata = ID;
        default:       bus_rdata = 8'h00;
      endcase
  end

  assign bus_rvalid = engine_reg && bus_reg[3:0] == REG_FIFO[3:0] && rx_ready[bus_engine];
  assign bus_room   = !tx_full[bus_engine];
  assign summary    = {flagged, rx_ready};

endmodule
