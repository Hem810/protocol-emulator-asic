/*
 * Program memory: 2**ADDR_W instructions of 16 bits, built from flip-flops.
 *
 * The read is synchronous (rdata is the word that was at raddr on the previous
 * clock edge), the same as an SRAM macro, so one can replace this module later.
 *
 * A write is held in a register here and goes into the memory on the next
 * clock. The cluster has one of these per block, so each bit of a write drives
 * the 32 words of one block rather than all 256 words of the chip; without it
 * the place-and-route flow had to spread every write bit across the whole die
 * through long buffer trees, which broke slew, capacitance and antenna limits.
 * A read on the clock the held write goes in returns the new word, so from
 * outside the memory behaves exactly as if the write had gone in at once.
 *
 * That read is matched against the write a clock early, when the write
 * arrives, which keeps the comparison off the fetch path. It relies on the
 * read address staying the same from the write to the next clock. In the
 * cluster it does: a block can only be written while the engine that reads it
 * is halted, and a halted engine reads at its START, which only a register
 * access can change, and the write was that clock's access.
 *
 * SPDX-License-Identifier: Apache-2.0
 */

`default_nettype none

module pemu_progmem #(
    parameter ADDR_W = 6
) (
    input  wire              clk,
    input  wire              rst_n,
    input  wire              we,
    input  wire [ADDR_W-1:0] waddr,
    input  wire [      15:0] wdata,
    input  wire [ADDR_W-1:0] raddr,
    output reg  [      15:0] rdata
);

  reg [15:0] mem[0:(1<<ADDR_W)-1];

  // The held write. The address and data load only on this memory's own
  // writes, which also keeps synthesis from merging the copies in each block.
  reg              held_we;
  reg              held_hit;  // the held write is to the word being read
  reg [ADDR_W-1:0] held_addr;
  reg [      15:0] held_data;

  always @(posedge clk) begin
    if (!rst_n) begin
      held_we  <= 1'b0;
      held_hit <= 1'b0;
    end else begin
      held_we  <= we;
      held_hit <= we && waddr == raddr;
    end
    if (we) begin
      held_addr <= waddr;
      held_data <= wdata;
    end
  end

  always @(posedge clk) begin
    if (held_we) mem[held_addr] <= held_data;
    rdata <= held_hit ? held_data : mem[raddr];
  end

`ifdef FORMAL
  // Held writes change nothing outside (formal/run.py proves it): beside this
  // memory runs a plain one that writes at once, as this module did before
  // writes were held, and the two always read the same. It takes two promises
  // from the cluster, made here as assumptions:
  //  - the read address does not change from a write to the next clock (the
  //    comment at the top says why that holds);
  //  - nothing is written during reset (pemu_host makes no register accesses
  //    while it is in reset).
  reg [15:0] f_mem[0:(1<<ADDR_W)-1];
  reg [15:0] f_rdata;
  reg f_past_valid = 1'b0;
  reg f_we_q;
  reg [ADDR_W-1:0] f_raddr_q;

  always @(posedge clk) begin
    f_past_valid <= 1'b1;
    f_we_q <= we;
    f_raddr_q <= raddr;
    if (we) f_mem[waddr] <= wdata;
    f_rdata <= f_mem[raddr];
  end

  always @(*) begin
    if (f_past_valid && f_we_q) assume (raddr == f_raddr_q);
    if (!rst_n) assume (!we);
  end

  // Whatever the two start with, they start the same; from then on it is proved.
  wire f_hit = held_we && held_addr == raddr;
  always @(*) begin
    if (f_past_valid) begin
      assert (rdata == f_rdata);
      assert (held_hit == f_hit);
    end else begin
      assume (rdata == f_rdata);
      assume (held_hit == f_hit);
    end
  end

  // Each word of the plain memory is this memory's word, or the held write to it.
  genvar f_a;
  generate
    for (f_a = 0; f_a < (1 << ADDR_W); f_a = f_a + 1) begin : g_f_word
      wire [15:0] f_word = (held_we && held_addr == f_a) ? held_data : mem[f_a];
      always @(*) begin
        if (f_past_valid) assert (f_mem[f_a] == f_word);
        else assume (f_mem[f_a] == f_word);
      end
    end
  endgenerate
`endif

endmodule
