# Lockstep tests: the RTL core (src/pemu_core.v) against the emulator (sw/pemu).
# See https://docs.cocotb.org/en/stable/quickstart.html for more info

SIM ?= icarus
FST ?= -fst
TOPLEVEL_LANG ?= verilog
SRC_DIR = $(CURDIR)/../../src

VERILOG_SOURCES += $(addprefix $(SRC_DIR)/,pemu_core.v pemu_engine.v pemu_fifo.v pemu_progmem.v)
VERILOG_SOURCES += $(CURDIR)/tb_core.v
COMPILE_ARGS    += -Wall -Wno-timescale
SIM_BUILD        = sim_build
TOPLEVEL         = tb_core

COCOTB_TEST_MODULES = test_engine

include $(shell cocotb-config --makefiles)/Makefile.sim
