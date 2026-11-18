# SPDX-License-Identifier: Apache-2.0
"""Mutation check: break the design in known ways and confirm the tests notice.

Each mutant is a small change to the RTL or to a firmware program. Firmware
mutants are run against the bus-model tests in sw/tests, host-interface mutants
against the end-to-end tests in test/, and engine mutants against the lockstep
tests in test/engine. A mutant that survives is a gap in the tests.

Run with `make mutation`, or name the groups to run:
`python test/mutation.py firmware host engine`. Files are restored after every
mutant.
"""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# (file, original text, replacement, what the change breaks)
RTL = [
    ("pemu_engine.v", "cfg_msb_first ? osr[7] : osr[0]", "cfg_msb_first ? osr[0] : osr[7]",
     "OUT takes the wrong end of the OSR"),
    ("pemu_engine.v", "{isr[6:0], pin_level} : {pin_level, isr[7:1]}", "{pin_level, isr[7:1]} : {pin_level, isr[7:1]}",
     "IN ignores the shift direction"),
    ("pemu_engine.v", "wire side_en = exec &&", "wire side_en = done &&",
     "side-set is skipped while stalled"),
    ("pemu_engine.v", "cfg_side_pin, side == 2'd2,", "cfg_side_pin, side == 2'd1,",
     "side-set level inverted"),
    ("pemu_engine.v", "if (cond == 5'd2) x <= x - 8'd1;", "if (cond == 5'd2 && taken) x <= x - 8'd1;",
     "xdec does not decrement on fall-through"),
    ("pemu_engine.v", "if (cond == 5'd5) osr <= osr_shifted;", "",
     "jmp osr does not consume its bit"),
    ("pemu_engine.v", "delay <= (is_jmp || escape) ? 3'd0 : dly;", "delay <= escape ? 3'd0 : dly;",
     "jmp treats condition bits as a delay"),
    ("pemu_engine.v", "delay <= (is_jmp || escape) ? 3'd0 : dly;", "delay <= is_jmp ? 3'd0 : dly;",
     "an escape keeps the wait's delay"),
    ("pemu_engine.v", "                              escape ? cfg_esc_addr :\n", "",
     "an escape falls through instead of jumping"),
    ("pemu_engine.v", "waiting && arg[6] && (level[cfg_esc_pin] == arg[5]);", "waiting && arg[6] && level[cfg_esc_pin];",
     "escape ignores the level it was given"),
    ("pemu_engine.v", "4'd6:    taken = (x != y);", "4'd6:    taken = (x == y);", "xney is inverted"),
    ("pemu_engine.v", "4'd7:    taken = !tx_valid;", "4'd7:    taken = tx_valid;", "empty is inverted"),
    ("pemu_engine.v", "if (is_pull || is_peek) osr <= tx_data;", "if (is_pull) osr <= tx_data;",
     "peek does not load the OSR"),
    ("pemu_engine.v", "assign tx_pop  = done && is_pull;", "assign tx_pop  = done && (is_pull || is_peek);",
     "peek removes the byte from the FIFO"),
    ("pemu_engine.v", "(done && is_flag) ? (4'd1 << arg[1:0]) : 4'd0;", "(done && is_flag) ? 4'd1 : 4'd0;",
     "flag always sets flag 0"),
    ("pemu_engine.v", "(pc == cfg_last) ? {ADDR_W{1'b0}} : pc + 1'b1", "pc + 1'b1",
     "pc does not wrap after the last instruction"),
    ("pemu_engine.v", "{(uio_oe & uio_out) | (~uio_oe & uio_in), ui_in}", "{uio_in, ui_in}",
     "a driven pin reads the pad, not the driven level"),
    ("pemu_engine.v", "(pin_level != arg[7])", "(pin_level == arg[7])",
     "wait polarity inverted"),
    ("pemu_engine.v", "wr_value = !written[pin];", "wr_value = !level[pin];",
     "toggle flips the level read, not the level written"),
    ("pemu_engine.v", "float_en = pin[3];", "float_en = 1'b1;",
     "float on a uo index releases a uio pin"),
    ("pemu_engine.v", "f_oe[idx[2:0]]  = !value;", "f_oe[idx[2:0]]  = 1'b1;",
     "an open-drain pin never releases"),
    ("pemu_engine.v", "if (arg[7]) y <= {1'b0, arg[6:0]};", "if (arg[7]) y <= arg;",
     "set y leaks the register-select bit"),
    ("pemu_engine.v", "case (arg[3:2])", "case (arg[1:0])",
     "mov writes to its source"),
    ("pemu_engine.v", "assign fetch_addr = run ? pc_next :", "assign fetch_addr = run ? pc :",
     "fetch is one instruction late"),
    ("pemu_engine.v", "if (tick && delay != 3'd0)", "if (delay != 3'd0)",
     "delay counts clocks, not ticks"),
    ("pemu_fifo.v", "assign full  = count[2];", "assign full  = (count == 3'd3);",
     "FIFO holds three entries, not four"),
    ("pemu_fifo.v", "if (do_rd) rptr <= rptr + 2'd1;", "if (rd) rptr <= rptr + 2'd1;",
     "FIFO read pointer moves when empty"),
]

HOST = [
    ("pemu_host.v", "wire [7:0] status = {run, rx_level, |flags, tx_level};",
     "wire [7:0] status = {run, tx_level, |flags, rx_level};", "STATUS has the FIFO levels swapped"),
    ("pemu_host.v", "wire [7:0] status = {run, rx_level, |flags, tx_level};",
     "wire [7:0] status = {run, rx_level, 1'b0, tx_level};", "STATUS does not show that a flag is set"),
    ("pemu_host.v", "assign flags_clear = (wr && (addr == REG_FLAGS)) ? byte_in[3:0] : 4'd0;",
     "assign flags_clear = 4'd0;", "flags cannot be cleared one by one"),
    ("pemu_core.v", "if (!rst_n || fifo_clear) flags <= 4'd0;", "if (!rst_n) flags <= 4'd0;",
     "CTRL clear leaves the flags set"),
    ("pemu_host.v", "REG_ESC_ADDR: if (!run) cfg_esc_addr <= byte_in[ADDR_W-1:0];", "REG_ESC_ADDR: ;",
     "the escape address is never set"),
    ("pemu_host.v", "      if (xfer_start) sh_out <= status;\n", "", "no STATUS during the command byte"),
    ("pemu_host.v", "      if (sck_fall) begin\n        if (bit_cnt == 3'd0) begin",
     "      if (sck_rise) begin\n        if (bit_cnt == 3'd0) begin", "MISO changes on the rising edge"),
    ("pemu_host.v", "    end else if (!selected) begin\n      bit_cnt  <= 3'd0;\n",
     "    end else if (!selected) begin\n", "an aborted transaction misaligns the next one"),
    ("pemu_host.v", "end else if (addr < REG_PROG_DATA) begin", "end else if (1'b0) begin",
     "the register number never advances"),
    ("pemu_host.v", "assign prog_wdata = {prog_hi, byte_in};", "assign prog_wdata = {byte_in, prog_hi};",
     "instruction bytes swapped"),
    ("pemu_host.v", "have_hi <= 1'b0;\n              if (!run) prog_addr <= prog_addr + 1'b1;", "have_hi <= 1'b0;",
     "the program address never advances"),
    ("pemu_host.v", "&& have_hi && !run;", "&& have_hi;", "the program can change while running"),
    ("pemu_host.v", "REG_CLKDIV_L: if (!run) cfg_clkdiv[7:0] <= byte_in;", "REG_CLKDIV_L: cfg_clkdiv[7:0] <= byte_in;",
     "a setting can change while running"),
    ("pemu_host.v", "REG_CTRL: run <= byte_in[0];", "REG_CTRL: run <= 1'b1;", "the engine cannot be halted"),
    ("pemu_host.v", "&& (addr == REG_CTRL) && byte_in[1];", "&& (addr == REG_CTRL) && 1'b0;",
     "the FIFO clear bit does nothing"),
    ("pemu_core.v", ".clear(fifo_clear),\n      .wr   (tx_wr),", ".clear(1'b0),\n      .wr   (tx_wr),",
     "the TX FIFO ignores clear"),
    ("pemu_host.v", "&& (addr == REG_FIFO) && rd_valid;", "&& (addr == REG_FIFO);",
     "takes an RX byte the host never saw"),
    ("pemu_host.v", "REG_FIFO:      rdata = rx_has_data ? rx_rdata : 8'h00;", "REG_FIFO:      rdata = rx_rdata;",
     "an empty RX FIFO returns stale data"),
]

FIRMWARE = [
    ("uart_rx.s", "set x, 7        [6]", "set x, 7        [2]", "samples each bit too early"),
    ("uart_rx.s", "in RX           [6]", "in RX           [5]", "samples every 7 ticks"),
    ("uart_rx.s", "jmp pin RX, good        ; the stop bit must be high", "jmp good", "ignores framing errors"),
    ("uart_rx.s", "jmp pin RX, start       ; high again already: noise, not a start bit", "mov x, x",
     "takes a glitch for a start bit"),
    ("uart_rx.s", "        flag 0                  ; framing error: tell the host and drop the byte\n", "",
     "no flag on a framing error"),
    ("spi_target.s", ".order msb\n", "", "LSB first on the wire"),
    ("spi_target.s", "wait SAMPLE, SCK escape high ; sample edge", "wait SAMPLE, SCK             ; sample edge",
     "does not notice CS rising"),
    ("spi_target.s", ".define SHIFT  low\n", ".define SHIFT  high\n", "the source as written is not mode 0"),
    ("spi_target.s", "peek                    ; the byte to send stays queued for now", "pull",
     "a byte that is cut short is lost"),
    ("spi_target.s", "desel:  pin float, MISO", "desel:  mov x, x", "MISO stays driven when not selected"),
    ("spi_target.s", "        jmp empty, none\n", "", "stalls when nothing is queued"),
    ("spi_target.s", "        flag 0                  ; nothing was queued for it\n", "",
     "no flag when it had nothing to send"),
    ("i2c_target.s", "        jmp xney, idle          ; not ours: wait for the next START\n", "",
     "answers every address"),
    ("i2c_target.s", "        mov isr, x              ; clear, so only the address ends up in it\n", "",
     "stale bits get into the address"),
    ("i2c_target.s", "ack:    pin low, SDA      [7]", "ack:    pin low, SDA", "ACK set up too late"),
    ("i2c_target.s", "wait 0, SCL escape high ; SDA rising while SCL is high is a STOP", "wait 0, SCL",
     "misses a STOP"),
    ("i2c_target.s", "        jmp addr                ; it fell: repeated START", "        jmp idle",
     "misses a repeated START"),
    ("i2c_target.s", "        pin low, SCL            ; hold the clock until the host has room\n", "",
     "does not stretch when the host is slow to read"),
    ("i2c_target.s", "rbyte:  pin low, SCL            ; hold the clock until the host has given us a byte",
     "rbyte:  mov x, x", "does not stretch when the host is slow to write"),
    ("i2c_target.s", "jmp pin SDA, idle       ; NACK: it wants no more", "mov x, x", "keeps sending after a NACK"),
    ("i2c_controller.s", "wait 1, SCL     side high [3]   ; SCL high, once any stretching ends",
     "wait 1, SCL     side high [1]", "SCL high too short"),
    ("i2c_controller.s", "wait 1, SCL     side high [3]   ; SCL high, once any stretching ends",
     "pin high, SCL             [4]", "ignores clock stretching on data bits"),
    ("i2c_controller.s", "pin low, SDA              [3]   ; START", "pin low, SDA              [1]",
     "START hold too short"),
    ("i2c_controller.s", "in SDA          side low  [1]   ; sample, then SCL low", "in SDA          side low",
     "SCL low too short"),
    ("i2c_controller.s", "stop:   pin low, SDA              [1]\n        wait 1, SCL     side high [3]",
     "stop:   pin low, SDA              [1]\n        pin high, SCL             [4]",
     "ignores clock stretching before STOP"),
    ("i2c_controller.s", "        wait 1, SCL     side high [4]", "        pin high, SCL             [5]",
     "ignores clock stretching before a repeated START"),
    ("i2c_controller.s", ".opendrain SCL SDA\n", "", "drives the bus high"),
    ("i2c_controller.s", ".order msb\n", "", "LSB first on the wire"),
    ("i2c_controller.s", "        set x, 7\n", "        set x, 6\n", "7 bits per byte"),
    ("i2c_controller.s", "start:  pin high, SDA             [1]", "start:  pin low, SDA              [1]",
     "no repeated START"),
    ("spi_controller.s", "out MOSI        side SHIFT  [1]", "out MOSI        side SAMPLE [1]",
     "no clock edge as MOSI changes"),
    ("spi_controller.s", "in MISO         side SAMPLE", "in MISO         side SHIFT ", "no clock"),
    ("spi_controller.s", "push            side IDLE ", "push                     ",
     "SCK left away from idle between bytes"),
    ("spi_controller.s", ".define IDLE   low\n", ".define IDLE   high\n", "the source as written is not mode 0"),
    ("spi_controller.s", ".order msb\n", "", "LSB first on the wire"),
    ("spi_controller.s", "        set x, 7\n", "        set x, 6\n", "7 bits per byte"),
    ("spi_controller.s", "        mov y, osr\n", "", "ignores the length byte"),
    ("jtag.s", ".order lsb\n", ".order msb\n", "MSB first on the wire"),
    ("jtag.s", "jmp osr, cycles", "jmp xdec, cycles", "every command taken as bytes"),
    ("jtag.s", "        mov y, osr                  ; bytes: number of bytes, minus one\n", "",
     "ignores the byte count"),
    ("jtag.s", "byte:   pull\n        set x, 7", "byte:   pull\n        set x, 6", "7 bits per byte"),
    ("jtag.s", "in TDO          side high   ; rising edge: the TAP", "in TDO          side low    ; rising edge: the TAP",
     "no clock in a bytes command"),
    ("jtag.s", "        push            side low\n        jmp ydec", "        push\n        jmp ydec",
     "TCK left high after a byte"),
    ("jtag.s", "cycles: set y, 1", "cycles: set y, 0", "misses the end marker"),
    ("jtag.s", "        push            side low\n        jmp next\nmore:", "        jmp next\nmore:",
     "no reply to a cycles command"),
    ("jtag.s", "more:   out TMS         side low\n        out TDI\n",
     "more:   out TDI         side low\n        out TMS\n", "TMS and TDI swapped"),
    ("jtag.s", "        out TDI\n        in TDO          side high   ; rising edge\n",
     "        out TDI         side high\n        in TDO          side high   ; rising edge\n",
     "TDI changes on the rising edge"),
    ("ws2812.s", "bit:    pin high, DOUT    [2]", "bit:    pin high, DOUT    [1]", "a 0 is too short"),
    ("ws2812.s", "        out DOUT          [3]   ; 4 ticks of the bit", "        out DOUT          [2]   ; 4 ticks of the bit",
     "bits are 9 ticks"),
    ("ws2812.s", "        pin low, DOUT     [1]   ; 3 ticks low", "        pin low, DOUT           ; 3 ticks low",
     "low after a 1 too short"),
    ("ws2812.s", "        set x, 6", "        set x, 7", "9 bits per byte"),
    ("ws2812.s", ".order msb\n", "", "LSB first"),
    ("ws2812.s", "        pin low, DOUT           ; then pull", "        pin low, DOUT     [2]   ; then pull",
     "the eighth bit is longer than the rest"),
    ("onewire.s", "        out DQ            [3]   ; 6 us", "        out DQ            [4]   ; 6 us",
     "reads at 16 us, after a fast device has let go"),
    ("onewire.s", "bit:    pin low, DQ       [2]", "bit:    pin low, DQ       [0]", "a 0 is low for 58 us"),
    ("onewire.s", "        set x, 29", "        set x, 25", "reset pulse too short"),
    ("onewire.s", "        mov y, y          [2]\n        in DQ", "        mov y, y          [7]\n        in DQ",
     "looks for a presence pulse too late"),
    ("onewire.s", "        set x, 22", "        set x, 20", "first slot too soon after a reset"),
    ("onewire.s", ".order lsb\n", ".order msb\n", "MSB first"),
    ("onewire.s", "        push\n        jmp next\nreset:", "        jmp next\nreset:", "no reply to a touch"),
    ("ps2_host.s", "        set x, 8                ; the start bit", "        set x, 7                ; the start bit",
     "the start bit is taken for data"),
    ("ps2_host.s", "        set y, 1                ; ends up shifted", "        set y, 0                ; ends up shifted",
     "receive parity inverted"),
    ("ps2_host.s", "        set x, 7\n        set y, 1\nsbit:", "        set x, 7\n        set y, 0\nsbit:",
     "send parity inverted"),
    ("ps2_host.s", "        pin low, CLK            ; hold the device off until the FIFO has room\n", "",
     "loses bytes when the host is slow"),
    ("ps2_host.s", "        set x, 11", "        set x, 9", "inhibits for less than 100 us"),
    ("ps2_host.s", "        pin high, CLK           ; let the device clock the rest\n        wait 1, CLK\n",
     "        pin high, CLK           ; let the device clock the rest\n", "reads the clock it has just released"),
    ("ps2_host.s", "        jmp pin DATA, rstop\n        flag 0\n", "        jmp pin DATA, rstop\n",
     "a missing stop bit is not flagged"),
    ("ps2_host.s", "        jmp pin DATA, noack\n", "", "a missing acknowledge is not flagged"),
    ("ps2_host.s", "rstop:  jmp osr, rbad", "rstop:  mov y, y", "parity not checked"),
    ("swd.s", ".order lsb\n", ".order msb\n", "MSB first"),
    ("swd.s", "        pin float, SWDIO\n", "", "keeps driving SWDIO while the target answers"),
    ("swd.s", "        in SWDIO        side high", "        in SWDIO        side low ", "no clock while reading"),
    ("swd.s", "        mov y, y        side high       ; rising edge: the target",
     "        mov y, y        side low        ; rising edge: the target", "no clock while driving"),
    ("swd.s", "dbit:   out SWDIO       side low  [1]", "dbit:   out SWDIO       side high [1]",
     "SWDIO changes with SWCLK high"),
    ("swd.s", "        push                            ; the last byte\n", "", "no reply for the last byte"),
    ("swd.s", "rbyte:  set x, 7", "rbyte:  set x, 6", "7 bits per reply byte"),
    ("swd.s", "dbyte:  pull\n        set x, 7", "dbyte:  pull\n        set x, 6", "7 bits per byte driven"),
    ("uart_tx.s", "out TX          [6]", "out TX          [5]", "data bits too short"),
    ("uart_tx.s", "pin low, TX     [7]", "pin high, TX    [7]", "no start bit"),
]


def cocotb_tests_pass(directory: Path) -> bool:
    env = dict(os.environ, PATH=f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    result = subprocess.run(["make", "-C", str(directory), "-B"], capture_output=True, text=True, env=env)
    return result.returncode == 0 and " FAIL=0 " in result.stdout


def rtl_tests_pass() -> bool:
    return cocotb_tests_pass(ROOT / "test" / "engine")


def host_tests_pass() -> bool:
    return cocotb_tests_pass(ROOT / "test")


def firmware_tests_pass() -> bool:
    result = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "tests"], cwd=ROOT / "sw", capture_output=True)
    return result.returncode == 0


def run_group(name: str, directory: Path, mutants: list, tests_pass) -> int:
    if not tests_pass():
        sys.exit(f"{name}: the tests fail before any mutation; fix that first")
    survivors = 0
    for filename, original, replacement, what in mutants:
        path = directory / filename
        source = path.read_text()
        if source.count(original) != 1:
            sys.exit(f"{filename}: expected exactly one match for {original!r}; update test/mutation.py")
        path.write_text(source.replace(original, replacement))
        try:
            caught = not tests_pass()
        finally:
            path.write_text(source)
        survivors += not caught
        print(f"{'caught  ' if caught else 'SURVIVED'}  {filename}: {what}", flush=True)
    print(f"{name}: {len(mutants) - survivors} of {len(mutants)} mutants caught\n", flush=True)
    return survivors


GROUPS = {
    "firmware": ("firmware", ROOT / "sw" / "programs", FIRMWARE, firmware_tests_pass),
    "host": ("host interface", ROOT / "src", HOST, host_tests_pass),
    "engine": ("engine", ROOT / "src", RTL, rtl_tests_pass),
}


def main(names: list[str]) -> int:
    unknown = [name for name in names if name not in GROUPS]
    if unknown:
        sys.exit(f"unknown group {unknown[0]!r}; the groups are: {', '.join(GROUPS)}")
    return 1 if sum(run_group(*GROUPS[name]) for name in names or GROUPS) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
