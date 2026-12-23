from __future__ import annotations

import importlib
import sys
from collections.abc import Sequence

USAGE = "usage: python -m repo_suites._job MODULE FUNCTION [ARGUMENT]..."


def main(argv: Sequence[str]) -> int:
    if len(argv) < 2:
        print(USAGE, file=sys.stderr)
        return 2
    module, function, *arguments = argv
    code = getattr(importlib.import_module(module), function)(arguments)
    assert type(code) is int, (module, function, type(code).__name__)
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
