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

`ifdef FORMAL
  // The FIFO is a queue (formal/run.py proves it): next to it, a queue of up
  // to four entries kept as a shift register, oldest first, written from the
  // description at the top and nothing else. Whatever the inputs do, the two
  // hold the same entries and agree on full, empty, the level and the oldest
  // entry.
  reg [WIDTH-1:0] f_q[0:3];
  reg [2:0] f_n;
  reg f_past_valid = 1'b0;
  wire f_push = wr && f_n != 3'd4;
  wire f_pop = rd && f_n != 3'd0;

  initial assume (!rst_n);

  always @(posedge clk) begin
    f_past_valid <= 1'b1;
    if (!rst_n || clear) begin
      f_n <= 3'd0;
    end else begin
      if (f_pop) begin
        f_q[0] <= f_q[1];
        f_q[1] <= f_q[2];
        f_q[2] <= f_q[3];
      end
      if (f_push) f_q[f_n-{2'b00, f_pop}] <= wdata;
      f_n <= f_n + {2'b00, f_push} - {2'b00, f_pop};
    end
  end

  genvar f_i;
  generate
    for (f_i = 0; f_i < 4; f_i = f_i + 1) begin : g_f_entry
      wire [1:0] f_at = rptr + f_i;
      always @(*) if (f_past_valid && f_i < f_n) assert (mem[f_at] == f_q[f_i]);
    end
  endgenerate

  always @(*) begin
    if (f_past_valid) begin
      assert (f_n <= 3'd4);
      assert (level == f_n);
      assert (full == (f_n == 3'd4));
      assert (empty == (f_n == 3'd0));
      if (f_n != 3'd0) assert (rdata == f_q[0]);
      assert (wptr == rptr + f_n[1:0]);  // (how the pointers relate; needed for the proof)
    end
  end
`endif

endmodule
