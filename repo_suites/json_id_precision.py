from __future__ import annotations

import argparse
import io
import json
import math
import re
from collections.abc import Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .rt_common import canon

MAX_JSON_BYTES = 16 << 20
MAX_NODES = 200_000
MAX_DEPTH = 256
MIN_ALIAS_MAGNITUDE = 1 << 53
MAX_PATH_CHARS = 16_384
MAX_ID_PATH_CHARS = 8 << 20
MAX_EXTRA_KEYS = 256
SIMPLE_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

type _Location = tuple[_Location | None, str | int]
type _Groups = dict[float, list[tuple[str, _Location]]]


class _IntegerToken(str):
    __slots__ = ()


def _reject_constant(token: str) -> None:
    raise ValueError(f"invalid JSON numeric constant: {token}")


def _load_json(path: Path) -> Any:
    if not path.is_file():
        raise ValueError(f"not a regular JSON file: {path}")
    with path.open("rb") as source:
        data = source.read(MAX_JSON_BYTES + 1)
    if len(data) > MAX_JSON_BYTES:
        raise ValueError(f"JSON file exceeds {MAX_JSON_BYTES} bytes")
    try:
        return json.loads(
            data.decode("utf-8"),
            parse_int=_IntegerToken,
            parse_float=lambda _: None,
            parse_constant=_reject_constant,
        )
    except RecursionError as exc:
        raise ValueError(f"JSON nesting exceeds {MAX_DEPTH} levels") from exc


def _is_id_key(key: str, extra_keys: frozenset[str]) -> bool:
    return (
        key in extra_keys
        or key in ("id", "ids")
        or key.endswith(("_id", "_ids", "Id", "Ids", "ID", "IDs"))
    )


def _path_segment(segment: str | int) -> str:
    if isinstance(segment, int):
        return f"[{segment}]"
    if len(segment) > MAX_PATH_CHARS:
        raise ValueError(f"JSONPath exceeds {MAX_PATH_CHARS} characters")
    if SIMPLE_KEY_RE.fullmatch(segment):
        return f".{segment}"
    return f"[{json.dumps(segment, ensure_ascii=True)}]"


def _json_path(path: _Location) -> str:
    parts: list[str] = []
    cursor: _Location | None = path
    size = 1
    while cursor is not None:
        assert len(parts) < MAX_DEPTH
        cursor, segment = cursor
        part = _path_segment(segment)
        size += len(part)
        if size > MAX_PATH_CHARS:
            raise ValueError(f"JSONPath exceeds {MAX_PATH_CHARS} characters")
        parts.append(part)
    return "$" + "".join(reversed(parts))


def _scan(root: Any, extra_keys: frozenset[str]) -> _Groups:
    groups: _Groups = {}
    stack: list[tuple[Any, _Location | None, int, bool]] = [(root, None, 0, False)]
    nodes = 0
    while stack:
        value, path, depth, is_id = stack.pop()
        nodes += 1
        if depth > MAX_DEPTH:
            raise ValueError(f"JSON nesting exceeds {MAX_DEPTH} levels")
        if isinstance(value, (dict, list)) and nodes + len(stack) + len(value) > MAX_NODES:
            raise ValueError(f"JSON document exceeds {MAX_NODES} values")
        if is_id and isinstance(value, _IntegerToken):
            assert path is not None
            number = float(value)
            if abs(number) >= MIN_ALIAS_MAGNITUDE:
                groups.setdefault(number, []).append((value, path))
        elif isinstance(value, dict):
            for key, child in reversed(value.items()):
                stack.append((child, (path, key), depth + 1, _is_id_key(key, extra_keys)))
        elif isinstance(value, list):
            for index in range(len(value) - 1, -1, -1):
                stack.append((value[index], (path, index), depth + 1, is_id))
    return groups


def _browser_value(number: float) -> str:
    if math.isinf(number):
        return "-Infinity" if number < 0 else "Infinity"
    return str(int(number))


def _collision_groups(groups: _Groups) -> list[dict[str, Any]]:
    collisions: list[dict[str, Any]] = []
    path_chars = 0
    for number, locations in groups.items():
        first = locations[0][0]
        if all(token == first for token, _ in locations):
            continue
        ids = []
        for token, location in locations:
            path = _json_path(location)
            path_chars += len(path)
            if path_chars > MAX_ID_PATH_CHARS:
                raise ValueError(f"ID JSONPaths exceed {MAX_ID_PATH_CHARS} characters")
            ids.append({"value": token, "path": path})
        collisions.append({"browser_value": _browser_value(number), "ids": ids})
    return collisions


def build_report(path: Path, extra_keys: Sequence[str] = ()) -> dict[str, Any]:
    if isinstance(extra_keys, str) or len(extra_keys) > MAX_EXTRA_KEYS:
        raise ValueError(f"expected a sequence of at most {MAX_EXTRA_KEYS} extra ID keys")
    root = _load_json(path)
    collisions = _collision_groups(_scan(root, frozenset(extra_keys)))
    return {"ok": not collisions, "collisions": collisions}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.json_id_precision",
        description="Find distinct integer IDs that a browser reads as the same Number.",
    )
    parser.add_argument("path", type=Path, help="run JSON file to inspect")
    parser.add_argument(
        "--id-key", action="append", default=[], metavar="NAME",
        help="also inspect this exact key; id, ids, *_id(s), *Id(s), and *ID(s) are automatic",
    )
    parser.add_argument("--json", action="store_true", help="emit JSON with exact IDs as strings")
    parser.add_argument("--strict", action="store_true", help="exit 1 if distinct IDs collide")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _text_report(report: dict[str, Any]) -> str:
    lines = [f"collision_groups={len(report['collisions'])}"]
    for group in report["collisions"]:
        lines.append(f"browser_value={group['browser_value']}")
        lines.extend(f"  {item['path']}: {item['value']}" for item in group["ids"])
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.path, args.id_key)
        rendered = canon(report) if args.json else _text_report(report)
        if args.out is not None:
            if args.out.exists() and args.path.samefile(args.out):
                raise ValueError("--out must not overwrite the input JSON")
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(rendered + "\n", encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(rendered)
    return int(args.strict and not report["ok"])


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, stdout.getvalue(), stderr.getvalue()


def _dst_aliases(path: Path) -> None:
    n = 1 << 53
    path.write_text(canon({
        "runs": [
            {"id": n, "requestId": n + 1, "adjacent_id": n + 2, "string_id": str(n + 1)},
            {"id": -n, "otherID": -n - 1, "adjacent_id": n + 2, "count": n + 1},
            {"id": n},
        ],
        "ids": [n, n + 1],
        "odd.key": {"id": n + 1, "custom": n},
    }), encoding="utf-8")
    report = build_report(path, ("custom",))
    expected = {
        str(n): {
            "$.runs[0].id": str(n), "$.runs[0].requestId": str(n + 1), "$.runs[2].id": str(n),
            "$.ids[0]": str(n), "$.ids[1]": str(n + 1),
            '$["odd.key"].id': str(n + 1), '$["odd.key"].custom': str(n),
        },
        str(-n): {"$.runs[1].id": str(-n), "$.runs[1].otherID": str(-n - 1)},
    }
    evidence = {
        g["browser_value"]: {i["path"]: i["value"] for i in g["ids"]}
        for g in report["collisions"]
    }
    assert not report["ok"] and evidence == expected
    assert report == build_report(path, ("custom",))
    assert '$["odd.key"].custom' not in _text_report(build_report(path))
    argv = (str(path), "--id-key", "custom", "--json")
    rendered = canon(report) + "\n"
    assert _capture((*argv, "--strict")) == (1, rendered, "")
    target = path.parent / "nested" / "report.json"
    assert _capture((*argv, "--out", str(target))) == (0, rendered, "")
    assert target.read_text(encoding="utf-8") == rendered
    code, text, errors = _capture((str(path),))
    assert code == 0 and errors == "" and "$.runs[0].id" in text and "$.runs[0].requestId" in text


def _dst_rounding(path: Path) -> None:
    for sign in (-1, 1):
        for exponent in (53, 54, 63, 127):
            spacing = 1 << (exponent - 52)
            even = (1 << exponent) + 2 * spacing
            distinct = [sign * (even - spacing // 2), sign * (even + spacing // 2)]
            path.write_text(canon({"ids": [*distinct, sign * (even + spacing)]}), encoding="utf-8")
            assert build_report(path)["collisions"] == [{
                "browser_value": str(sign * even),
                "ids": [{"value": str(v), "path": f"$.ids[{i}]"} for i, v in enumerate(distinct)],
            }]


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=root) as tmp:
        path = Path(tmp) / "run.json"
        clean = {"ok": True, "collisions": []}
        n = 1 << 53
        path.write_text(canon({
            "id": 42, "ids": [n + 1, n + 1, n + 2], "string_id": str(n),
            "count": n, "float_id": float(n), "flag_id": True,
        }), encoding="utf-8")
        assert _capture((str(path), "--json", "--strict")) == (0, canon(clean) + "\n", "")
        _dst_aliases(path)
        _dst_rounding(path)
        code, help_text, errors = _capture(("--help",))
        assert code == 0 and "--id-key" in help_text and errors == ""
        original = path.read_bytes()
        code, output, errors = _capture((str(path), "--out", str(path)))
        assert code == 2 and not output and "error:" in errors and path.read_bytes() == original
        path.write_bytes(original[:-1])
        for invalid in ((), (str(path),), (str(path.parent / "missing.json"),)):
            code, output, errors = _capture(invalid)
            assert code == 2 and not output and "error:" in errors


if __name__ == "__main__":
    raise SystemExit(main())
