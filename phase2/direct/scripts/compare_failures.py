"""Step 5: do the new agents fail like the original ones? Compares files that extract_failures.py saved. Free.

  uv run scripts/compare_failures.py <original.json> <live run.json> [<live run.json> ...]

Several live runs of one thread are averaged. The four checks are those of bridge/simulator/checks/failure_replay.py. The comparison
is only fair if SCOPE used the same model for all of them.
"""
import argparse
import json
from collections import Counter
from pathlib import Path

import common


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("original")
    ap.add_argument("runs", nargs="+")
    a = ap.parse_args()
    from simulator.checks.failure_replay import compare
    original, *runs = [json.loads(Path(p).read_text(encoding="utf-8"))["failures"] for p in (a.original, *a.runs)]
    counts = [Counter((f["code"], level) for f in r for level in ("all", f["confidence"])) for r in (original, *runs)]

    row = lambda name, cells: print(f"{name:<8}" + "".join(f"{c:>16}" for c in cells))
    row("", ["original"] + [f"run {n}" for n in range(1, len(runs) + 1)])
    for code in sorted({c for count in counts for c, _ in count}):
        row(code, [f"{c[code, 'all']} ({c[code, 'high']} high)" for c in counts])
    row("total", [f"{len(r)} ({sum(f['confidence'] == 'high' for f in r)} high)" for r in (original, *runs)])
    result = compare([original], runs)
    print()
    for check, ok in result["checks"].items():
        print(f"{'yes' if ok else 'NO ':<4} {check}")
    print("\nMATCH" if result["match"] else "\nNO MATCH")


if __name__ == "__main__":
    common.run(main)
