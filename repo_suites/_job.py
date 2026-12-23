from __future__ import annotations

import importlib
import os
import sys
from collections.abc import Sequence

from . import _supervisor

USAGE = "usage: python -m repo_suites._job MODULE FUNCTION [ARGUMENT]... RECORD"


def main(argv: Sequence[str]) -> int:
    if len(argv) < 3:
        print(USAGE, file=sys.stderr)
        return 2
    module, function, *arguments, last = argv
    record = _supervisor.take_record(last, (sys.argv, sys.orig_argv), os.environ)
    code = getattr(importlib.import_module(module), function)(arguments)
    assert type(code) is int, (module, function, type(code).__name__)
    if code == 0:
        sys.stdout.flush()
        sys.stderr.flush()
        _supervisor.complete(record)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
