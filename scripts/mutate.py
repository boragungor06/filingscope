#!/usr/bin/env python
"""Mutation harness: break something on purpose, confirm a test notices.

    uv run python scripts/mutate.py <file> <tests> "<find>=><replace>" ...

Clears `__pycache__` around every run. Python validates a cached `.pyc` on
(mtime, size), so restoring a mutant of the *same byte length* — `2.0` for `0.0`
— can leave the stale bytecode in place and report a gate as covered when the
run never used the real source at all. That is not hypothetical: it happened
here and briefly made a passing suite look broken.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def clear_bytecode() -> None:
    for cache in ROOT.rglob("__pycache__"):
        if ".venv" not in cache.parts:
            shutil.rmtree(cache, ignore_errors=True)


def run(tests: str) -> bool:
    """True when the suite fails — which is what a killed mutant looks like."""
    clear_bytecode()
    proc = subprocess.run(
        ["uv", "run", "pytest", tests, "-q", "-p", "no:cacheprovider", "-x"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    return proc.returncode != 0


def main(argv: list[str]) -> int:
    if len(argv) < 4:
        print(__doc__)
        return 2
    target = ROOT / argv[1]
    tests = argv[2]
    original = target.read_text()
    digest = hashlib.sha256(original.encode()).hexdigest()

    if not run(tests):
        pass
    else:
        print("the suite already fails before any mutation; fix that first")
        return 1

    survived = 0
    try:
        for spec in argv[3:]:
            find, _, replace = spec.partition("=>")
            if find not in original:
                print(f"  MISSING   {find!r} is not in {target.name}")
                continue
            target.write_text(original.replace(find, replace, 1))
            killed = run(tests)
            survived += 0 if killed else 1
            print(f"  {'KILLED  ' if killed else 'SURVIVED'}  {find} => {replace}")
            target.write_text(original)
    finally:
        target.write_text(original)
        clear_bytecode()
        assert hashlib.sha256(target.read_text().encode()).hexdigest() == digest

    print(f"\n{len(argv) - 3} mutant(s), {survived} survived. Source restored and verified.")
    return 1 if survived else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
