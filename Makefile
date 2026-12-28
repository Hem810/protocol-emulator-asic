# Convenience targets. Create the venv first:
#   python3 -m venv .venv && .venv/bin/pip install -r test/requirements.txt

VENV := $(CURDIR)/.venv/bin

SOURCES := project.v pemu_host.v pemu_cluster.v pemu_core.v pemu_engine.v pemu_fifo.v pemu_progmem.v pemu_manchester.v

.PHONY: demo test test-sw test-rtl coverage formal mutation sigrok lint synth clean

test: test-sw test-rtl

# Assembler + emulator unit tests
test-sw:
	cd sw && $(VENV)/python -m pytest -q tests

# Four engines debugging a bus, on the chip model
demo:
	cd sw && $(VENV)/python demo.py

# cocotb RTL simulation (Icarus Verilog): the chip top level, then the four
# engines in lockstep with the chip model
test-rtl:
	PATH="$(VENV):$$PATH" $(MAKE) -C test -B
	cd test && $(VENV)/python -m cocotb_tools.check_results results.xml
	PATH="$(VENV):$$PATH" $(MAKE) -C test/engine -B
	cd test/engine && $(VENV)/python -m cocotb_tools.check_results results.xml

# The end-to-end and lockstep tests again, under Verilator with coverage on: what of the RTL
# they reach (lines, branches, condition terms and toggles)
coverage:
	$(VENV)/python test/coverage.py

# Prove the properties in the RTL's `ifdef FORMAL` blocks with Yosys and Z3
formal:
	$(VENV)/python formal/run.py

# Break the RTL and the firmware on purpose and check that the tests notice
mutation:
	$(VENV)/python test/mutation.py

# Record the chip's pins in the end-to-end tests and check every bus with sigrok's protocol
# decoders. Needs sigrok-cli; see test/sigrok.py to run it from a container
sigrok:
	$(VENV)/python test/sigrok.py

# Verilator lint. The template names the top-level file project.v, which is
# what -Wno-DECLFILENAME is for.
lint:
	cd src && verilator --lint-only -Wall -Wno-DECLFILENAME --top-module tt_um_hem810_protocol_emulator $(SOURCES)

# Rough size: map the chip to generic gates with Yosys, then print the longest
# path and the cell counts. This is not the Tiny Tapeout flow: it uses no IHP
# cells and does no placement, routing or timing.
synth:
	mkdir -p runs
	cd src && yosys -q -l ../runs/synth.log -p "read_verilog $(SOURCES); synth -top tt_um_hem810_protocol_emulator -flatten; abc -g AND,NAND,OR,NOR,XOR,XNOR,ANDNOT,ORNOT,MUX; opt_clean; ltp -noff; stat"
	@grep "Longest topological path" runs/synth.log
	@awk '/Printing statistics/ {out = ""} {out = out $$0 "\n"} END {printf "%s", out}' runs/synth.log | grep -E 'cells$$|[$$]_'

clean:
	rm -rf test/sim_build test/results.xml test/tb.fst test/pins.vcd test/__pycache__
	rm -rf test/engine/sim_build test/engine/results.xml test/engine/tb_cluster.fst
	rm -rf test/engine/sim_build_coverage test/coverage.dat test/engine/coverage.dat
	rm -rf formal/logs
