from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

COMMAND = ("handoff-audit", "--demo")
RECEIPTS = "runs=1 completions=2 unchanged=0 stale=0 restored=2 no_later_push=0 unresolved=0"


def run_dst(root: Path) -> None:
    real, link = root / "real", root / "link"
    real.mkdir(parents=True)
    link.symlink_to(real, target_is_directory=True)
    done = subprocess.run(
        [sys.executable, "-m", "repo_suites", *COMMAND], env={**os.environ, "TMPDIR": str(link)},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120.0, check=False,
    )
    assert done.returncode == 0 and RECEIPTS in done.stdout.splitlines(), (COMMAND, done.returncode, done.stderr[-600:])
    assert not list(real.iterdir()), sorted(real.iterdir())
