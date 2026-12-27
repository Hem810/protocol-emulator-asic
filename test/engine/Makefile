# Lockstep tests: the cluster (four engines, program memory, pins and the
# host's registers) beside the chip model in sw/pemu/chip.py.

SIM ?= icarus
FST ?= -fst
TOPLEVEL_LANG ?= verilog
SRC_DIR = $(CURDIR)/../../src

VERILOG_SOURCES += $(addprefix $(SRC_DIR)/,pemu_cluster.v pemu_core.v pemu_engine.v pemu_fifo.v pemu_progmem.v pemu_manchester.v)
VERILOG_SOURCES += $(CURDIR)/tb_cluster.v
ifeq ($(SIM),icarus)
COMPILE_ARGS    += -Wall -Wno-timescale
endif
SIM_BUILD        = sim_build
TOPLEVEL         = tb_cluster

COCOTB_TEST_MODULES = test_engine

include $(shell cocotb-config --makefiles)/Makefile.sim
