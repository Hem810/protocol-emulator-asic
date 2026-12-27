/*
 * Manchester decoder: recovers the bits and the clock of a line too fast for a
 * program to follow: 10 Mbit/s Ethernet, at a 40 MHz clock.
 *
 * A bit is four clocks, and the line is sampled twice a clock. The decoder
 * keeps the time since the middle of the latest bit in eighths of a sample, so
 * a bit is 64. An edge at 52 or later is the middle of the next bit; an earlier
 * one is ignored. Each middle edge moves the clock by an eighth of its
 * difference. The line is quiet when none comes by 96, and the first edge after
 * that counts as a middle one.
 *
 * sw/pemu/manchester.py is the golden model and explains the numbers.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_manchester (
    input  wire clk,
    input  wire rst_n,
    input  wire on,
    input  wire half,    // the line half a clock ago, and now, both synchronised to clk
    input  wire full,
    output reg  data,    // the latest bit: the line's level after its middle edge
    output reg  strobe,  // high for two clocks from each new bit, low for one or more between
    output reg  carrier  // the line is active
);

  reg              last;     // the line's latest sample
  reg signed [7:0] count;    // the time at the end of the latest clock
  reg              bit_q;    // the latest bit found
  reg              waiting;  // it has not been shown yet: the one before was too close
  reg              shown;    // a bit was shown on the latest clock

  // This clock's samples are at count + 8 and count + 16.
  wire hit_first = (half != last) && (!carrier || count >= 8'sd44);
  wire hit_second = (full != half) && !hit_first && (!carrier || count >= 8'sd36);
  wire hit = hit_first || hit_second;
  wire found = hit ? (hit_first ? half : full) : bit_q;
  wire quiet = (count >= 8'sd80);

  // How late a middle edge is at each of them, less an eighth
  wire signed [7:0] late_first = count - 8'sd56;
  wire signed [7:0] late_second = count - 8'sd48;
  wire signed [7:0] moved_first = late_first - (late_first >>> 3) + 8'sd8;  // the clock's second half follows
  wire signed [7:0] moved_second = late_second - (late_second >>> 3);

  wire show = (hit || waiting) && !strobe;

  always @(posedge clk) begin
    if (!rst_n || !on) begin
      count   <= 8'sd0;
      bit_q   <= 1'b0;
      waiting <= 1'b0;
      shown   <= 1'b0;
      data    <= 1'b0;
      strobe  <= 1'b0;
      carrier <= 1'b0;
    end else begin
      bit_q   <= found;
      waiting <= (hit || waiting) && !show;
      shown   <= show;
      strobe  <= show || shown;
      if (show) data <= found;
      if (hit) begin
        count   <= hit_first ? (carrier ? moved_first : 8'sd8) : (carrier ? moved_second : 8'sd0);
        carrier <= 1'b1;
      end else if (carrier) begin
        count <= quiet ? 8'sd0 : count + 8'sd16;
        if (quiet) carrier <= 1'b0;
      end
    end
    last <= rst_n && full;
  end

endmodule
