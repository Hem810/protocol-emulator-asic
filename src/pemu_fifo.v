/*
 * Four-entry synchronous FIFO.
 *
 * A write while full and a read while empty are ignored. rdata is the oldest
 * entry and is only meaningful while empty is low.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_fifo #(
    parameter WIDTH = 8
) (
    input  wire             clk,
    input  wire             rst_n,
    input  wire             clear,  // empties the FIFO
    input  wire             wr,
    input  wire [WIDTH-1:0] wdata,
    output wire             full,
    input  wire             rd,
    output wire [WIDTH-1:0] rdata,
    output wire             empty,
    output wire [      2:0] level   // number of entries held, 0-4
);

  reg [WIDTH-1:0] mem   [0:3];
  reg [      1:0] wptr;
  reg [      1:0] rptr;
  reg [      2:0] count;

  assign full  = count[2];
  assign empty = (count == 3'd0);
  assign rdata = mem[rptr];
  assign level = count;

  wire do_wr = wr && !full;
  wire do_rd = rd && !empty;

  always @(posedge clk) begin
    if (!rst_n || clear) begin
      wptr  <= 2'd0;
      rptr  <= 2'd0;
      count <= 3'd0;
    end else begin
      if (do_wr) begin
        mem[wptr] <= wdata;
        wptr      <= wptr + 2'd1;
      end
      if (do_rd) rptr <= rptr + 2'd1;
      count <= count + {2'b00, do_wr} - {2'b00, do_rd};
    end
  end

endmodule
