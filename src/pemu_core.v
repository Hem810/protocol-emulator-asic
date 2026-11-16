/*
 * Protocol emulator core: one engine with its program memory and FIFOs.
 *
 * This is everything except the host interface (pemu_host.v), which drives
 * the ports below.
 *
 * To start a program: hold run low, write the program and the settings, leave
 * at least one clock after the last write, then raise run.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_core #(
    parameter ADDR_W = 6  // program memory holds 2**ADDR_W instructions
) (
    input  wire              clk,
    input  wire              rst_n,
    input  wire              run,            // 0 holds the engine in its reset state

    // Program settings. Change them only while run is low.
    input  wire [      15:0] cfg_clkdiv,     // clocks per tick, minus one
    input  wire              cfg_msb_first,
    input  wire [       7:0] cfg_opendrain,
    input  wire [       3:0] cfg_side_pin,
    input  wire [       3:0] cfg_esc_pin,    // input pin watched by `wait ... escape`
    input  wire [ADDR_W-1:0] cfg_esc_addr,   // where such a wait jumps to
    input  wire [ADDR_W-1:0] cfg_last,       // address of the last instruction

    // Program load. Write only while run is low.
    input  wire              prog_we,
    input  wire [ADDR_W-1:0] prog_addr,
    input  wire [      15:0] prog_wdata,

    input  wire              fifo_clear,     // empties both FIFOs and clears the flags

    // Flags: set by the program, read and cleared by the host.
    output reg  [       3:0] flags,
    input  wire [       3:0] flags_clear,    // 1 clears that flag

    // Host to engine FIFO. A write while it is full (level 4) is ignored.
    input  wire              tx_wr,
    input  wire [       7:0] tx_wdata,
    output wire [       2:0] tx_level,

    // Engine to host FIFO. A read while it is empty (level 0) is ignored.
    input  wire              rx_rd,
    output wire [       7:0] rx_rdata,
    output wire [       2:0] rx_level,

    // Pins. The inputs must already be synchronised to clk.
    input  wire [       7:0] ui_in,
    input  wire [       7:0] uio_in,
    output wire [       7:0] uo_out,
    output wire [       7:0] uio_out,
    output wire [       7:0] uio_oe
);

  wire [ADDR_W-1:0] fetch_addr;
  wire [      15:0] instr;

  wire [       7:0] tx_data;
  wire              tx_empty;
  wire              tx_pop;
  wire [       7:0] rx_data;
  wire              rx_full;
  wire              rx_push;

  // The host and the engine each see one end of a FIFO; these flags belong
  // to the other end.
  wire              tx_full;
  wire              rx_empty;
  wire              _unused = &{tx_full, rx_empty, 1'b0};

  // A flag that the program sets on the clock the host clears it stays set.
  wire [       3:0] flag_set;
  always @(posedge clk) begin
    if (!rst_n || fifo_clear) flags <= 4'd0;
    else flags <= (flags & ~flags_clear) | flag_set;
  end

  pemu_progmem #(
      .ADDR_W(ADDR_W)
  ) u_progmem (
      .clk  (clk),
      .we   (prog_we),
      .waddr(prog_addr),
      .wdata(prog_wdata),
      .raddr(fetch_addr),
      .rdata(instr)
  );

  pemu_fifo u_tx_fifo (
      .clk  (clk),
      .rst_n(rst_n),
      .clear(fifo_clear),
      .wr   (tx_wr),
      .wdata(tx_wdata),
      .full (tx_full),
      .rd   (tx_pop),
      .rdata(tx_data),
      .empty(tx_empty),
      .level(tx_level)
  );

  pemu_fifo u_rx_fifo (
      .clk  (clk),
      .rst_n(rst_n),
      .clear(fifo_clear),
      .wr   (rx_push),
      .wdata(rx_data),
      .full (rx_full),
      .rd   (rx_rd),
      .rdata(rx_rdata),
      .empty(rx_empty),
      .level(rx_level)
  );

  pemu_engine #(
      .ADDR_W(ADDR_W)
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
      .cfg_last     (cfg_last),
      .fetch_addr   (fetch_addr),
      .instr        (instr),
      .tx_data      (tx_data),
      .tx_valid     (!tx_empty),
      .tx_pop       (tx_pop),
      .rx_data      (rx_data),
      .rx_ready     (!rx_full),
      .rx_push      (rx_push),
      .flag_set     (flag_set),
      .ui_in        (ui_in),
      .uio_in       (uio_in),
      .uo_out       (uo_out),
      .uio_out      (uio_out),
      .uio_oe       (uio_oe)
  );

endmodule
