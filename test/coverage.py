"""RTL coverage: run the end-to-end and lockstep tests under Verilator with coverage on, and
report what of the RTL they reached.

    python3 test/coverage.py          (or: make coverage)

The two suites instantiate the RTL under different testbenches, so their points are joined by
where they are in the design (file, line, column, signal, and the hierarchy from the chip's top
or the cluster down), and a point counts if either suite reached it. Verilator counts lines
(statements), branches (each arm of an if or case), expressions (each term of a condition) and
toggles (each bit of each signal going 0 to 1 and 1 to 0). Generate loops are folded: the four
engines' points are one set, reached if any engine reached them.

It fails if anything is missed that is not in EXPECTED, which says why each one cannot be.
"""

import collections
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SUITES = [  # directory, its build directory for Verilator
    (ROOT / "test", "sim_build/coverage"),
    (ROOT / "test" / "engine", "sim_build_coverage"),
]
VERILATOR_ARGS = "--coverage --timing -Wno-fatal -Wno-lint -Wno-style"

# (file, kind, what): points no test can reach, and why.
EXPECTED = {
    ("project.v", "toggle", "ena"): "Tiny Tapeout's enable, which the design does not use; the tests hold it high",
    ("project.v", "toggle", "cluster_uo[7]"): "the cluster's uo[7], replaced by MISO; no program may drive it",
    ("project.v", "expr", "_unused"): "a lint sink for unused signals, constant 0",
    ("pemu_core.v", "expr", "_unused"): "a lint sink for unused signals, constant 0",
}
# The upper halves of the CRC's polynomial and check value are fixed, and only CRC-32 uses them.
EXPECTED.update({
    ("pemu_engine.v", "toggle", f"{name}[{bit}]"): "this bit of CRC-32's constant is 0"
    for name, value in (("crc_poly", 0xEDB88320), ("crc_check", 0xDEBB20E3))
    for bit in range(16, 32) if not (value >> bit) & 1
})


def run_suite(directory: Path, build: str) -> Path:
    data = directory / "coverage.dat"
    data.unlink(missing_ok=True)
    env = dict(os.environ, PATH=f"{Path(sys.executable).parent}:{os.environ['PATH']}")
    subprocess.run(["make", "-B", "SIM=verilator", f"SIM_BUILD={build}", f"EXTRA_ARGS={VERILATOR_ARGS}"],
                   cwd=directory, env=env, check=True, stdout=subprocess.DEVNULL)
    subprocess.run([sys.executable, "-m", "cocotb_tools.check_results", "results.xml"], cwd=directory, check=True)
    return data


def points(path: Path):
    for line in path.read_text(encoding="latin-1").splitlines():
        if not line.startswith("C '"):
            continue
        body, count = line.rsplit(" ", 1)
        fields = dict(kv.split("\x02", 1) for kv in body[3:-1].split("\x01")[1:] if "\x02" in kv)
        yield fields, int(count)


def position(fields: dict) -> tuple:
    hier = fields.get("h", "")
    for top in ("u_cluster", "user_project"):
        if top in hier:
            hier = hier[hier.index(top):]
            break
    return (fields["f"].rsplit("/", 1)[-1], int(fields["l"]), fields.get("n"), fields["page"].split("/")[0][2:],
            fields.get("o", ""), hier)


def expected(file: str, kind: str, what: str) -> bool:
    name = what.split(":")[0] if kind == "toggle" else ("_unused" if "_unused" in what or "{32'h1" in what else what)
    return (file, kind, name) in EXPECTED


def percent(hit: int, total: int) -> str:
    """Rounded down, so that nothing short of every point shows as 100%."""
    return f"{int(1000 * hit / total) / 10:5.1f}%"


def main() -> int:
    reached: dict = {}
    for directory, build in SUITES:
        for fields, count in points(run_suite(directory, build)):
            key = position(fields)
            reached[key] = reached.get(key, 0) + count
    table = collections.defaultdict(lambda: [0, 0])
    missed = []
    for (file, line, _, kind, what, _), count in sorted(reached.items()):
        if not (file.startswith("pemu_") or file == "project.v"):
            continue
        table[(file, kind)][0] += 1
        table[(file, kind)][1] += count > 0
        if not count:
            missed.append((file, line, kind, what))
    kinds = ["line", "branch", "expr", "toggle"]
    print(f"{'':18}" + "".join(f"{k:>16}" for k in kinds))
    totals = {k: [0, 0] for k in kinds}
    for file in sorted({f for f, _ in table}):
        row = []
        for kind in kinds:
            total, hit = table.get((file, kind), (0, 0))
            totals[kind][0] += total
            totals[kind][1] += hit
            row.append(f"{hit:>7}/{total:<5}" + (percent(hit, total) if total else "      "))
        print(f"{file:18}" + "".join(f"{cell:>16}" for cell in row))
    print(f"{'all':18}" + "".join(f"{f'{h:>7}/{t:<5}{percent(h, t)}':>16}" for t, h in totals.values()))
    unexpected = [m for m in missed if not expected(m[0], m[2], m[3])]
    print(f"\n{len(missed) - len(unexpected)} points missed that no test can reach:")
    for (file, kind, name), why in EXPECTED.items():
        lines = sorted({line for f, line, k, what in missed if (f, k) == (file, kind) and expected(f, k, what)
                        and (what.split(":")[0] == name or kind == "expr")})
        if lines:
            print(f"  {file}:{','.join(map(str, lines))} {kind} {name}: {why}")
    if unexpected:
        print(f"\n{len(unexpected)} points missed that a test should reach:")
        for file, line, kind, what in unexpected:
            print(f"  {file}:{line} {kind} {what}")
    return 1 if unexpected else 0


if __name__ == "__main__":
    sys.exit(main())
