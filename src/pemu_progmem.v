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

endmodule
