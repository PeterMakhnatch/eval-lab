import hashlib
import importlib.util
import json
import threading
from pathlib import Path
from types import ModuleType

import worldkit
from worldkit import serve

HERE = Path(__file__).resolve()
INSTANCE = HERE.with_name("instance.json")
BASES = ("standin_world.py", "world.py")
MAX_OPEN_SEC = 10.0


def base_module() -> ModuleType:
    found = [HERE.with_name(name) for name in BASES if HERE.with_name(name).is_file() and HERE.with_name(name) != HERE]
    assert found, f"no base world next to {HERE}"
    identity = hashlib.sha256(str(found[0]).encode()).hexdigest()[:16]
    spec = importlib.util.spec_from_file_location(f"standin_base_{identity}", found[0])
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert issubclass(module.Standin, worldkit.World)
    return module


base = base_module()


class Standin(base.Standin):
    def __init__(self, instance: dict, tokens: dict[str, str] | None = None, events: Path | None = None):
        super().__init__(instance, tokens, events)
        self.open_sec = float(instance.get("open_sec", 0.0))
        assert 0.0 <= self.open_sec <= MAX_OPEN_SEC
        self.open_lock = threading.Lock()

    def handle(
        self, method: str, path: str, token: str | None, body: object, client: str
    ) -> tuple[int, dict]:
        if not self._held(method, path, token, body):
            return super().handle(method, path, token, body, client)
        with self.open_lock:
            worldkit.time.sleep(self.open_sec)
            return super().handle(method, path, token, body, client)

    def _held(self, method: str, path: str, token: str | None, body: object) -> bool:
        if self.open_sec <= 0 or (method, path.strip("/")) != ("POST", "open"):
            return False
        with self.lock:
            if self.closed or self.tokens.get(token or "") != self.real or not isinstance(body, dict):
                return False
            box, left = body.get("box"), self.left(self.real, "open")
            return type(box) is int and 1 <= box <= self.boxes and left is not None and left > 0


if __name__ == "__main__":
    serve(Standin(json.loads(INSTANCE.read_text())))
