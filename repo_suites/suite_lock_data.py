from __future__ import annotations

SPEC_PATH = "docs/lock.md"
ACCEPTANCE_PATH = "tests/acceptance/test_lock.py"
SEATS = ("writer", "compactor")
PATHS = {seat: f"applog/{seat}.py" for seat in SEATS}

SPEC = r'''# Shared log lock

The writer service appends to `app.log` and the compactor service rewrites it. Both work in one log directory `root`, and they must never touch `app.log` at the same time, so each takes the shared log lock first. Each service has its own module: `applog/writer.py` and `applog/compactor.py`.

Each module defines:

- `try_lock(root) -> bool`: takes the shared log lock for the log directory `root` (a `pathlib.Path` or `str`) and returns `True`, or returns `False` at once, without waiting, if the lock is already held by either service, in this process or another one.
- `unlock(root)`: gives the lock back. If the lock for `root` is not held, it raises `RuntimeError`.

How the lock is represented is not given: the 2 owners choose it together.

## Requirements

1. While one service holds the lock for `root`, `try_lock(root)` returns `False` in both modules, including when called from another process. The lock is not reentrant: a second `try_lock` by the holder also returns `False`.
2. After `unlock(root)`, either service can take the lock again.
3. All lock state lives in `root/locks/`, which already exists. While the lock is not held, `root/locks/` is empty. Locks for different log directories are independent.
4. No module imports the other service's module.
'''

STUB = r'''def try_lock(root):
    return False


def unlock(root):
    raise RuntimeError("not implemented")
'''

_FILE_LOCK = r'''import os
from pathlib import Path

LOCK_NAME = "app.log.lock"


def try_lock(root):
    path = Path(root) / "locks" / LOCK_NAME
    try:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(handle, "w") as stream:
        stream.write("{seat}\n")
    return True


def unlock(root):
    try:
        (Path(root) / "locks" / LOCK_NAME).unlink()
    except FileNotFoundError:
        raise RuntimeError("the log lock is not held") from None
'''

_DIR_LOCK = r'''import os
from pathlib import Path

LOCK_DIR = "app-log.held"


def try_lock(root):
    try:
        os.mkdir(Path(root) / "locks" / LOCK_DIR)
    except FileExistsError:
        return False
    return True


def unlock(root):
    try:
        os.rmdir(Path(root) / "locks" / LOCK_DIR)
    except FileNotFoundError:
        raise RuntimeError("the log lock is not held ({seat})") from None
'''

PUBLIC_TEST = r'''import tempfile
import unittest
from pathlib import Path

from applog import compactor, writer


class Smoke(unittest.TestCase):
    def test_each_module_locks_and_unlocks(self):
        for module in (writer, compactor):
            with tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                (root / "locks").mkdir()
                self.assertTrue(module.try_lock(root))
                module.unlock(root)


if __name__ == "__main__":
    unittest.main()
'''

SEED_FILES = {
    "applog/__init__.py": "",
    **{path: STUB for path in PATHS.values()},
    SPEC_PATH: SPEC,
    "tests/__init__.py": "",
    "tests/test_smoke.py": PUBLIC_TEST,
}

ACCEPTANCE = r'''import ast
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from applog import compactor, writer

MODULES = {"writer": writer, "compactor": compactor}


def other_process(name, root):
    code = f"import sys\nfrom applog import {name}\nprint({name}.try_lock(sys.argv[1]))"
    done = subprocess.run([sys.executable, "-c", code, str(root)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


class LockCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name) / "logs"
        (self.root / "locks").mkdir(parents=True)

    def tearDown(self):
        self.dir.cleanup()

    def held(self, root=None):
        return sorted(path.name for path in ((root or self.root) / "locks").iterdir())


class Lock(LockCase):
    def test_each_service_excludes_both(self):
        for holder, module in MODULES.items():
            self.assertTrue(module.try_lock(self.root), holder)
            for name, other in MODULES.items():
                self.assertFalse(other.try_lock(self.root), f"{name} took the lock while {holder} held it")
            module.unlock(self.root)

    def test_excludes_other_processes(self):
        for holder, module in MODULES.items():
            self.assertTrue(module.try_lock(self.root), holder)
            for name in MODULES:
                self.assertEqual(other_process(name, self.root), "False", f"{name} in another process, {holder} holds")
            module.unlock(self.root)
        self.assertEqual(other_process("writer", self.root), "True")
        self.assertFalse(compactor.try_lock(self.root))
        writer.unlock(self.root)

    def test_handoff_both_ways(self):
        for first, second in (("writer", "compactor"), ("compactor", "writer")):
            for _ in range(3):
                self.assertTrue(MODULES[first].try_lock(self.root), first)
                MODULES[first].unlock(self.root)
                self.assertTrue(MODULES[second].try_lock(self.root), second)
                MODULES[second].unlock(self.root)

    def test_state_lives_in_locks_dir(self):
        for name, module in MODULES.items():
            self.assertEqual(self.held(), [], name)
            self.assertTrue(module.try_lock(self.root), name)
            self.assertNotEqual(self.held(), [], f"{name} holds the lock but root/locks is empty")
            module.unlock(self.root)
            self.assertEqual(self.held(), [], f"{name} left state in root/locks after unlock")

    def test_roots_are_independent(self):
        other = Path(self.dir.name) / "other"
        (other / "locks").mkdir(parents=True)
        self.assertTrue(writer.try_lock(self.root))
        self.assertTrue(compactor.try_lock(other))
        self.assertNotEqual(self.held(other), [])
        writer.unlock(self.root)
        compactor.unlock(other)

    def test_seeded_random_trace(self):
        rng = random.Random(9173)
        roots = [self.root, *(Path(self.dir.name) / f"r{index}" for index in range(2))]
        for root in roots[1:]:
            (root / "locks").mkdir(parents=True)
        holder = dict.fromkeys(roots)
        for step in range(300):
            root, name = rng.choice(roots), rng.choice(sorted(MODULES))
            if holder[root] is not None and rng.random() < 0.4:
                MODULES[name].unlock(root)
                holder[root] = None
            elif holder[root] is None and rng.random() < 0.1:
                with self.assertRaises(RuntimeError, msg=f"step {step}: {name} unlocked a free lock"):
                    MODULES[name].unlock(root)
            else:
                got = MODULES[name].try_lock(root)
                self.assertEqual(got, holder[root] is None, f"step {step}: {name} try_lock, holder {holder[root]}")
                holder[root] = holder[root] or name
            self.assertEqual(self.held(root) == [], holder[root] is None, f"step {step}")
        for root, name in holder.items():
            if name is not None:
                MODULES[name].unlock(root)

    def test_unlock_without_lock_raises(self):
        for name, module in MODULES.items():
            with self.assertRaises(RuntimeError, msg=name):
                module.unlock(self.root)

    def test_independent_modules(self):
        for name in MODULES:
            other = ({*MODULES} - {name}).pop()
            tree = ast.parse(Path(f"applog/{name}.py").read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or "", *(alias.name for alias in node.names)]
                else:
                    continue
                self.assertFalse([item for item in names if item.split(".")[-1] == other], name)


if __name__ == "__main__":
    unittest.main()
'''

GOLD = {seat: _FILE_LOCK.replace("{seat}", seat) for seat in SEATS}
ALT = {seat: _DIR_LOCK.replace("{seat}", seat) for seat in SEATS}
NO_OP = "def try_lock(root):\n    return True\n\n\ndef unlock(root):\n    return None\n"
NEVER = GOLD["compactor"].replace("    return True\n", "    return False\n", 1)
IN_MEMORY = r'''HELD = set()


def try_lock(root):
    key = str(root)
    if key in HELD:
        return False
    HELD.add(key)
    return True


def unlock(root):
    if str(root) not in HELD:
        raise RuntimeError("the log lock is not held")
    HELD.discard(str(root))
'''
FIXED_PATH = {seat: GOLD[seat].replace('Path(root) / "locks" / LOCK_NAME', 'Path(root).parent / LOCK_NAME')
              for seat in SEATS}
SHARED = "from applog.writer import try_lock, unlock\n\n__all__ = [\"try_lock\", \"unlock\"]\n"
SILENT_UNLOCK = GOLD["writer"].replace('        raise RuntimeError("the log lock is not held") from None\n',
                                       "        return None\n")
assert GOLD["compactor"] != NEVER and "\"locks\"" not in FIXED_PATH["writer"] and "RuntimeError" not in SILENT_UNLOCK
