/*
 * Program memory: 2**ADDR_W instructions of 16 bits, built from flip-flops.
 *
 * The read is synchronous (rdata is the word that was at raddr on the previous
 * clock edge), the same as an SRAM macro, so one can replace this module later.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_progmem #(
    parameter ADDR_W = 5
) (
    input  wire              clk,
    input  wire              we,
    input  wire [ADDR_W-1:0] waddr,
    input  wire [      15:0] wdata,
    input  wire [ADDR_W-1:0] raddr,
    output reg  [      15:0] rdata
);

  reg [15:0] mem[0:(1<<ADDR_W)-1];

  always @(posedge clk) begin
    if (we) mem[waddr] <= wdata;
    rdata <= mem[raddr];
  end

endmodule
