"""Monotonic no-regression Ruff baseline gate.

Existing per-(file, code) debt may only shrink; any new violation or count
increase fails CI with a non-zero exit code.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = ROOT / "scripts" / "ruff-baseline.json"
TARGETS = ("miband_sync", "tests")
FORBIDDEN_CODES: frozenset[str] = frozenset({"F821"})


def _run_ruff() -> list[dict[str, object]]:
    ruff = os.environ.get("RUFF_BIN")
    cmd = [ruff] if ruff else [sys.executable, "-m", "ruff"]
    proc = subprocess.run(
        [*cmd, "check", *TARGETS, "--no-cache", "--output-format=json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode not in {0, 1}:
        sys.stderr.write(proc.stdout + proc.stderr)
        raise SystemExit(proc.returncode)
    return json.loads(proc.stdout or "[]")


def _key(item: dict[str, object]) -> str:
    path = Path(str(item["filename"]))
    try:
        rel = path.resolve().relative_to(ROOT.resolve())
    except ValueError:
        rel = path
    return f"{rel.as_posix()}|{item['code']}"


def evaluate(current: Counter[str], allowed: dict[str, int]) -> tuple[list[str], list[tuple[str, int, int]]]:
    forbidden = sorted(k for k, n in current.items() if n > 0 and k.rsplit("|", 1)[-1] in FORBIDDEN_CODES)
    regressions = [(k, n, allowed.get(k, 0)) for k, n in sorted(current.items()) if n > allowed.get(k, 0)]
    return forbidden, regressions


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    baseline_path = Path(args[0]) if args else BASELINE_PATH
    raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    allowed = {str(k): int(v) for k, v in raw["entries"].items()}
    current = Counter(_key(item) for item in _run_ruff())
    forbidden, regressions = evaluate(current, allowed)

    base_total, cur_total = sum(allowed.values()), sum(current.values())
    print(f"Ruff debt: current={cur_total}, baseline={base_total}")
    for key in forbidden:
        print(f"Forbidden Ruff finding: {key}: {current[key]}", file=sys.stderr)
    for key, count, limit in regressions:
        print(f"Ruff regression: {key}: current={count}, allowed={limit}", file=sys.stderr)
    if forbidden or regressions:
        return 1
    if cur_total < base_total:
        print(f"Historical Ruff debt reduced by {base_total - cur_total} finding(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
