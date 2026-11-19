# SPDX-License-Identifier: Apache-2.0
"""Formal checks of the RTL: the properties in its `ifdef FORMAL` blocks, proved for all inputs.

Each module's properties sit at the end of its own source, where they can see
its internal state. For each check, Yosys writes the module (with FORMAL
defined) as SMT-LIB, and yosys-smtbmc with Z3 proves it in two parts:

  base       every assertion holds on every clock from reset up to `depth`
             (a bounded model check: no input sequence that short breaks one)
  induction  if the assertions hold on `k` clocks in a row, they hold on the
             next, from any state at all, reachable or not

Together the two prove the assertions on every clock, for ever. Assumptions
(`assume`) say what the rest of the chip promises the module, and each one
is explained where it is made.

Needs Yosys (with yosys-smtbmc) and Z3: `pip install z3-solver` puts z3 in the
virtualenv. Run with `make formal`, or `python formal/run.py [check ...]`.
"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# name: (source, top module, parameters, base depth, induction depth, what it proves)
CHECKS = {
    "fifo": ("pemu_fifo.v", "pemu_fifo", {}, 12, 4,
             "the FIFO behaves as a four-entry queue: same entries, level, full, empty and oldest entry"),
    "progmem": ("pemu_progmem.v", "pemu_progmem", {"ADDR_W": 5}, 8, 2,
                "program memory with held writes reads exactly as one that writes at once"),
    "host": ("pemu_host.v", "pemu_host", {}, 40, 20,
             "the SPI interface turns bytes into register accesses as documented"),
}


def smt2(source: str, top: str, params: dict, out: Path) -> None:
    chparams = " ".join(f"-set {name} {value}" for name, value in params.items())
    script = "; ".join([
        f"read_verilog -formal -sv {ROOT / 'src' / source}",
        f"chparam {chparams} {top}" if params else "",
        f"prep -top {top}",
        "async2sync",
        "dffunmap",
        f"write_smt2 -wires {out}",
    ])
    subprocess.run(["yosys", "-q", "-p", script], check=True)


def smtbmc(model: Path, depth: int, induction: bool, log: Path) -> bool:
    args = ["yosys-smtbmc", "-s", "z3", "-t", str(depth)]
    args += ["-i"] if induction else ["--presat"]
    result = subprocess.run(args + [str(model)], capture_output=True, text=True, env=_env())
    log.write_text(result.stdout + result.stderr)
    return result.returncode == 0 and "Status: PASSED" in result.stdout


def _env() -> dict:
    env = dict(os.environ)
    venv = ROOT / ".venv" / "bin"
    if venv.is_dir():
        env["PATH"] = f"{venv}{os.pathsep}{env['PATH']}"
    return env


def run(names: list[str]) -> int:
    for tool in ("yosys", "yosys-smtbmc"):
        if not shutil.which(tool):
            sys.exit(f"{tool} not found: install Yosys")
    if not shutil.which("z3", path=_env()["PATH"]):
        sys.exit("z3 not found: pip install z3-solver")
    failed = 0
    with tempfile.TemporaryDirectory() as tmp:
        for name in names or CHECKS:
            source, top, params, depth, k, what = CHECKS[name]
            model = Path(tmp) / f"{name}.smt2"
            smt2(source, top, params, model)
            logs = ROOT / "formal" / "logs"
            logs.mkdir(exist_ok=True)
            base = smtbmc(model, depth, False, logs / f"{name}_base.log")
            step = base and smtbmc(model, k, True, logs / f"{name}_induction.log")
            ok = base and step
            failed += not ok
            verdict = "proved" if ok else "FAILED (base case)" if not base else "FAILED (induction)"
            print(f"{verdict:20s} {name}: {what}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
