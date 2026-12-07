from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from .rt_common import canon

SCHEMA, MATCHER = 1, "normalized-exact"
MAX_INDEX_BYTES, MAX_SEATS_BYTES = 1 << 20, 1 << 20
MAX_MANIFESTS, MAX_SEATS, MAX_COMPONENT = 256, 64, 64
MAX_MANIFEST_SIZE, MAX_MEDIA_TYPE = 32 << 20, 128
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
DOCKER_INDEX = "application/vnd.docker.distribution.manifest.list.v2+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEX_TYPES = frozenset({OCI_INDEX, DOCKER_INDEX})
IMAGE_TYPES = frozenset({OCI_MANIFEST, DOCKER_MANIFEST})
ATTESTATION = "attestation-manifest"
_SEAT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_PART = re.compile(r"[A-Za-z0-9_.-]+")
_DIGEST = re.compile(r"sha(256|384|512):[0-9a-f]+")
_HEX = {"256": 64, "384": 96, "512": 128}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.oci_platform_check",
        description="Check each seat's OS, architecture, and variant against an OCI image index before pulling layers, and list available platforms on mismatch.",
    )
    parser.add_argument("--index", required=True, type=Path, help="OCI image index or Docker manifest list JSON")
    parser.add_argument("--seats", type=Path, help="JSON seat requests")
    parser.add_argument("--seat", action="append", help="NAME=os/arch[/variant]; repeatable")
    parser.add_argument("--strict", action="store_true", help="exit 1 unless every seat matches one image")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _format_platform(os_name: str, arch: str, variant: str) -> str:
    assert os_name and arch and "/" not in os_name and "/" not in arch and "/" not in variant
    return f"{os_name}/{arch}/{variant}" if variant else f"{os_name}/{arch}"


def _component(value: str, label: str) -> str:
    text = value.strip()
    if text in {".", ".."} or _PART.fullmatch(text) is None or len(text) > MAX_COMPONENT:
        raise ValueError(f"invalid platform {label}")
    return text


def _normalize_arch(arch: str, variant: str) -> tuple[str, str]:
    if arch == "i386":
        return "386", ""
    if arch in {"x86_64", "x86-64", "amd64"}:
        return "amd64", "" if variant == "v1" else variant
    if arch in {"aarch64", "arm64"}:
        if variant in {"8", "v8", "v8.0"}:
            variant = ""
        elif variant in {"9", "9.0", "v9.0"}:
            variant = "v9"
        return "arm64", variant
    if arch == "armhf":
        return "arm", "v7"
    if arch == "armel":
        return "arm", "v6"
    if arch != "arm":
        return arch, variant
    if variant in {"", "7"}:
        return "arm", "v7"
    if variant in {"5", "6", "8"}:
        return "arm", "v" + variant
    return "arm", variant


def _normalize(os_name: str, arch: str, variant: str) -> tuple[str, str, str]:
    assert isinstance(os_name, str) and isinstance(arch, str) and isinstance(variant, str)
    os_name = _component(os_name, "os").lower()
    arch = _component(arch, "architecture").lower()
    variant = variant.strip().lower()
    if variant:
        variant = _component(variant, "variant").lower()
    if os_name == "macos":
        os_name = "darwin"
    arch, variant = _normalize_arch(arch, variant)
    assert os_name and arch and _PART.fullmatch(os_name) and _PART.fullmatch(arch)
    assert not variant or _PART.fullmatch(variant)
    return os_name, arch, variant


def _parse_specifier(text: str) -> tuple[str, str, str]:
    if not isinstance(text, str) or len(text) > 200 or "*" in text:
        raise ValueError(f"invalid platform specifier: {text!r}")
    parts = text.split("/")
    if len(parts) not in {2, 3}:
        raise ValueError(f"platform specifier needs os/arch[/variant]: {text!r}")
    return _normalize(parts[0], parts[1], parts[2] if len(parts) == 3 else "")


def _read_object(path: Path, limit: int, label: str) -> dict[str, Any]:
    assert isinstance(path, Path) and limit > 0
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"expected a regular file: {path}")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{label} exceeds {limit} bytes")
    try:
        value = json.loads(data.decode("utf-8"))
    except UnicodeError as exc:
        raise ValueError(f"{label} is not UTF-8") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{label} is invalid JSON: {exc.msg}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"{label} JSON root must be an object")
    return value


def _digest(value: Any) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ValueError("invalid manifest digest")
    algo, hexpart = value.split(":", 1)
    if len(hexpart) != _HEX[algo[3:]]:
        raise ValueError("invalid manifest digest")
    return value


def _size(value: Any) -> int:
    if type(value) is not int or not 1 <= value <= MAX_MANIFEST_SIZE:
        raise ValueError("invalid manifest size")
    return value


def _media(item: Mapping[str, Any]) -> str:
    raw = item.get("mediaType")
    if not isinstance(raw, str) or not 1 <= len(raw) <= MAX_MEDIA_TYPE or "/" not in raw:
        raise ValueError("manifest mediaType must be a string")
    return raw


def _kind(item: Mapping[str, Any]) -> str:
    raw = item.get("annotations", {})
    if not isinstance(raw, dict):
        raise ValueError("manifest annotations must be an object")
    kind = raw.get("vnd.docker.reference.type", "")
    if not isinstance(kind, str) or len(kind) > MAX_COMPONENT:
        raise ValueError("invalid attestation annotation")
    return kind


def _skip(digest: str, media: str, size: int, reason: str) -> dict[str, Any]:
    assert reason
    return {"digest": digest, "media_type": media, "size": size, "reason": reason}


def _image_record(platform: Mapping[str, Any], digest: str, media: str, size: int) -> dict[str, Any]:
    os_raw, arch_raw = platform.get("os"), platform.get("architecture")
    variant_raw = platform.get("variant", "")
    if not isinstance(os_raw, str) or not isinstance(arch_raw, str) or not isinstance(variant_raw, str):
        raise ValueError("platform os, architecture, and variant must be strings")
    if not os_raw.strip() or not arch_raw.strip():
        return _skip(digest, media, size, "platform-incomplete")
    if os_raw.strip().lower() == "unknown" and arch_raw.strip().lower() == "unknown":
        return _skip(digest, media, size, "unknown-platform")
    if not isinstance(platform.get("os.version", ""), str):
        raise ValueError("invalid platform os.version")
    os_name, arch, variant = _normalize(os_raw, arch_raw, variant_raw)
    return {
        "os": os_name, "architecture": arch, "variant": variant,
        "platform": _format_platform(os_name, arch, variant),
        "declared": _format_platform(os_raw.strip(), arch_raw.strip(), variant_raw.strip()),
        "digest": digest, "media_type": media, "size": size,
    }


def _descriptor(item: Any) -> dict[str, Any]:
    if not isinstance(item, dict):
        raise ValueError("manifest descriptor must be an object")
    digest, size, media = _digest(item.get("digest")), _size(item.get("size")), _media(item)
    if media in INDEX_TYPES:
        return _skip(digest, media, size, "nested-index")
    if media not in IMAGE_TYPES:
        return _skip(digest, media, size, "not-image")
    if _kind(item) == ATTESTATION:
        return _skip(digest, media, size, "attestation")
    platform = item.get("platform")
    if platform is None:
        return _skip(digest, media, size, "platform-missing")
    if not isinstance(platform, dict):
        raise ValueError("platform must be an object")
    return _image_record(platform, digest, media, size)


def _refuse_layers(value: Mapping[str, Any]) -> None:
    if "layers" not in value and "config" not in value:
        return
    layers = value.get("layers")
    count = min(len(layers), MAX_MANIFESTS) if isinstance(layers, list) else 0
    count += "config" in value
    raise ValueError(f"expected an OCI image index; refusing to inspect {count} config or layer descriptors")


def _collect(manifests: Sequence[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    images: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    seen: dict[str, tuple[str, int]] = {}
    for item in manifests:
        record = _descriptor(item)
        digest = record["digest"]
        identity = (str(record["platform"] if "reason" not in record else record["reason"]), int(record["size"]))
        if digest in seen and seen[digest] != identity:
            raise ValueError("manifest digest is not stable")
        seen[digest] = identity
        assert len(seen) <= MAX_MANIFESTS
        if "reason" in record:
            skipped.append(record)
        else:
            assert "layers" not in record and "urls" not in record
            images.append(record)
    return images, skipped


def _load_index(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    value = _read_object(path, MAX_INDEX_BYTES, "index")
    _refuse_layers(value)
    media = value.get("mediaType")
    if media not in INDEX_TYPES:
        raise ValueError("index mediaType must be an OCI image index or Docker manifest list")
    if type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 2:
        raise ValueError("index schemaVersion must be 2")
    manifests = value.get("manifests")
    if not isinstance(manifests, list):
        raise ValueError("index manifests must be a list")
    if len(manifests) > MAX_MANIFESTS:
        raise ValueError(f"index exceeds {MAX_MANIFESTS} manifests")
    images, skipped = _collect(manifests)
    meta = {
        "media_type": media, "schema_version": 2, "manifest_count": len(manifests),
        "image_count": len(images), "skipped": skipped,
    }
    assert meta["image_count"] + len(skipped) == meta["manifest_count"] <= MAX_MANIFESTS
    return images, meta


def _seat_name(value: Any) -> str:
    if not isinstance(value, str) or _SEAT.fullmatch(value) is None:
        raise ValueError(f"invalid seat name: {value!r}")
    return value


def _seat_platform(value: Mapping[str, Any]) -> tuple[str, str, str]:
    platform = value.get("platform")
    has_parts = any(key in value for key in ("os", "architecture", "variant"))
    parsed = _parse_specifier(platform) if isinstance(platform, str) else None
    if platform is not None and parsed is None:
        raise ValueError("seat platform must be a string")
    if parsed is not None and not has_parts:
        return parsed
    os_name, arch, variant = value.get("os"), value.get("architecture"), value.get("variant", "")
    if not isinstance(os_name, str) or not isinstance(arch, str) or not isinstance(variant, str):
        raise ValueError("seat requires platform or os and architecture")
    explicit = _normalize(os_name, arch, variant)
    if parsed is not None and parsed != explicit:
        raise ValueError("seat platform fields disagree")
    return explicit


def _named_seat(value: Any, fallback: str | None) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("seat request must be an object")
    if "name" in value and "seat" in value and value["name"] != value["seat"]:
        raise ValueError("seat name fields disagree")
    name = value.get("name", value.get("seat", fallback))
    if fallback is not None and name != fallback and ("name" in value or "seat" in value):
        raise ValueError(f"seat file name {fallback!r} disagrees with {name!r}")
    os_name, arch, variant = _seat_platform(value)
    return {
        "seat": _seat_name(name), "os": os_name, "architecture": arch, "variant": variant,
        "platform": _format_platform(os_name, arch, variant),
    }


def load_seats(path: Path) -> list[dict[str, str]]:
    assert isinstance(path, Path)
    value = _read_object(path, MAX_SEATS_BYTES, "seats")
    if "seats" in value:
        rows = value["seats"]
        if not isinstance(rows, list) or len(rows) > MAX_SEATS:
            raise ValueError(f"seats must be a list of at most {MAX_SEATS}")
        return [_named_seat(row, None) for row in rows]
    if len(value) > MAX_SEATS:
        raise ValueError(f"seats exceed {MAX_SEATS}")
    loaded: list[dict[str, str]] = []
    for name, spec in value.items():
        body = {"name": name, "platform": spec} if isinstance(spec, str) else spec
        loaded.append(_named_seat(body, name))
        assert len(loaded) <= MAX_SEATS
    return loaded


def collect_seats(path: Path | None, flags: Sequence[str]) -> list[dict[str, str]]:
    if len(flags) > MAX_SEATS:
        raise ValueError(f"expected at most {MAX_SEATS} --seat flags")
    seats = load_seats(path) if path is not None else []
    for flag in flags:
        name, sep, spec = flag.partition("=")
        if not sep or "=" in spec:
            raise ValueError(f"seat flag must be NAME=os/arch[/variant]: {flag!r}")
        seats.append(_named_seat({"name": name, "platform": spec}, None))
    if not 1 <= len(seats) <= MAX_SEATS:
        raise ValueError(f"expected 1 to {MAX_SEATS} seats")
    if len({row["seat"] for row in seats}) != len(seats):
        raise ValueError("duplicate seat name")
    return seats


def _platforms(images: Sequence[Mapping[str, Any]]) -> list[str]:
    seen: list[str] = []
    for image in images:
        platform = image["platform"]
        assert isinstance(platform, str)
        if platform not in seen:
            seen.append(platform)
        assert len(seen) <= MAX_MANIFESTS
    return seen


def _seat_row(seat: Mapping[str, str], images: Sequence[Mapping[str, Any]], available: Sequence[str]) -> dict[str, Any]:
    key = (seat["os"], seat["architecture"], seat["variant"])
    digests: list[str] = []
    for image in images:
        if (image["os"], image["architecture"], image["variant"]) != key:
            continue
        digest = image["digest"]
        assert isinstance(digest, str)
        if digest not in digests:
            digests.append(digest)
        assert len(digests) <= MAX_MANIFESTS
    status = "match" if len(digests) == 1 else "ambiguous" if digests else "mismatch"
    assert status in {"match", "mismatch", "ambiguous"}
    return {
        "seat": seat["seat"],
        "requested": {field: seat[field] for field in ("os", "architecture", "variant", "platform")},
        "status": status, "digest": digests[0] if status == "match" else None,
        "matches": digests, "available": list(available),
    }


def check_index(index: Path, seats: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    assert isinstance(index, Path) and 1 <= len(seats) <= MAX_SEATS
    images, meta = _load_index(index)
    available = _platforms(images)
    rows = [_seat_row(seat, images, available) for seat in seats]
    mismatch = sum(row["status"] == "mismatch" for row in rows)
    ambiguous = sum(row["status"] == "ambiguous" for row in rows)
    report = {
        "schema": SCHEMA, "ok": mismatch == 0 and ambiguous == 0, "layers_pulled": False,
        "matcher": MATCHER, "index": meta, "images": images, "available": available,
        "seats": rows, "mismatch_count": mismatch, "ambiguous_count": ambiguous,
    }
    assert report["layers_pulled"] is False and "layers" not in report
    return report


def format_text(report: Mapping[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} ok={str(report['ok']).lower()} layers_pulled=false "
        f"matcher={report['matcher']} mismatches={report['mismatch_count']} "
        f"ambiguous={report['ambiguous_count']}"
    ]
    lines.append("available: " + (", ".join(report["available"]) or "none"))
    for row in report["seats"]:
        line = (
            f"seat={row['seat']} requested={row['requested']['platform']} "
            f"status={row['status']} digest={row['digest'] or '-'}"
        )
        if row["status"] != "match":
            line += " available=" + (",".join(row["available"]) or "none")
        if row["status"] == "ambiguous":
            line += " matches=" + ",".join(row["matches"])
        lines.append(line)
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check_index(args.index, collect_seats(args.seats, args.seat or ()))
        text = (canon(report) if args.json else format_text(report)) + "\n"
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        sys.stdout.write(text)
        return int(args.strict and not report["ok"])
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    raise AssertionError("unreachable")


def _capture(argv: Sequence[str]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _sha(number: int) -> str:
    assert 0 <= number <= MAX_MANIFESTS
    return "sha256:" + f"{number:064x}"


def _manifest(digest: str, os_name: str, arch: str, variant: str | None = None, **extra: Any) -> dict[str, Any]:
    platform: dict[str, Any] = {"os": os_name, "architecture": arch}
    if variant is not None:
        platform["variant"] = variant
    if "os.version" in extra:
        platform["os.version"] = extra.pop("os.version")
    body: dict[str, Any] = {
        "mediaType": OCI_MANIFEST, "digest": digest, "size": extra.pop("size", 128), "platform": platform,
    }
    body.update(extra)
    return body


def _wrap(manifests: list[dict[str, Any]], media: str = OCI_INDEX) -> dict[str, Any]:
    return {"schemaVersion": 2, "mediaType": media, "manifests": manifests}


def _dump(path: Path, value: Mapping[str, Any]) -> None:
    path.write_text(json.dumps(value), encoding="utf-8")


def _raises(action: Callable[[], Any], text: str) -> str:
    try:
        action()
    except ValueError as exc:
        message = str(exc)
    else:
        raise AssertionError(f"expected failure: {text}")
    assert text in message
    return message


def _seat(name: str, platform: str) -> dict[str, str]:
    return _named_seat({"name": name, "platform": platform}, None)


def _only_opens(path: Path, action: Callable[[], Any]) -> Any:
    real_open = Path.open

    def tracing_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self != path:
            raise AssertionError(f"unexpected open: {self}")
        return real_open(self, *args, **kwargs)

    with patch.object(Path, "open", tracing_open):
        return action()


def _dst_rules() -> None:
    pairs = (
        ("linux/amd64", "linux/x86_64"), ("linux/amd64", "Linux/AMD64"), ("linux/amd64", "linux/x86-64/v1"),
        ("linux/arm64", "linux/aarch64/v8"), ("linux/arm64", "linux/arm64/v8.0"),
        ("linux/arm", "linux/arm/v7"), ("linux/arm", "linux/armhf"),
        ("linux/arm/v6", "linux/armel"), ("linux/arm/v6", "linux/arm/6"), ("macos/amd64", "darwin/amd64"),
    )
    for left, right in pairs:
        assert _parse_specifier(left) == _parse_specifier(right)
    assert _parse_specifier("linux/arm64") == ("linux", "arm64", "")
    assert _parse_specifier("linux/arm64/v9") == _parse_specifier("linux/arm64/v9.0") == ("linux", "arm64", "v9")
    assert _parse_specifier("linux/amd64/v2") == ("linux", "amd64", "v2")
    assert _parse_specifier("linux/i386/v1") == ("linux", "386", "")
    assert _parse_specifier("linux/arm/v6") != _parse_specifier("linux/arm/v7")
    for bad in ("linux", "amd64", "linux/amd64/*", "linux/amd64/v8/extra"):
        _raises(lambda bad=bad: _parse_specifier(bad), "platform")


def _dst_match(root: Path) -> None:
    index = root / "index.json"
    manifests = [
        _manifest(_sha(1), "Linux", "AMD64", urls=["file:///absent-layer"]),
        _manifest(_sha(2), "linux", "arm64", "v8"),
        _manifest(_sha(3), "linux", "arm", "v7"),
        _manifest(_sha(4), "linux", "arm", "v6"),
        _manifest(_sha(5), "windows", "amd64"),
        _manifest(_sha(6), "unknown", "unknown", annotations={"vnd.docker.reference.type": ATTESTATION}),
        {"mediaType": OCI_INDEX, "digest": _sha(7), "size": 40, "annotations": {"org.opencontainers.image.ref.name": "nested.json"}},
    ]
    _dump(index, _wrap(manifests))
    seats = (
        _seat("alpha", "linux/x86_64"), _seat("beta", "linux/arm64/v8"), _seat("gamma", "linux/arm/v6"),
        _seat("delta", "linux/ppc64le"), _seat("epsilon", "linux/armhf"), _seat("zeta", "linux/386"),
    )
    report = _only_opens(index, lambda: check_index(index, seats))
    assert canon(report) == canon(check_index(index, seats)) and report["layers_pulled"] is False
    assert [row["status"] for row in report["seats"]] == ["match", "match", "match", "mismatch", "match", "mismatch"]
    assert report["seats"][0]["digest"] == _sha(1) and report["images"][0]["declared"] == "Linux/AMD64"
    available = ["linux/amd64", "linux/arm64", "linux/arm/v7", "linux/arm/v6", "windows/amd64"]
    assert report["available"] == report["seats"][3]["available"] == available
    assert [row["reason"] for row in report["index"]["skipped"]] == ["attestation", "nested-index"]
    assert not (root / "nested.json").exists() and not report["ok"]
    text = format_text(report)
    assert "layers_pulled=false" in text and "available=linux/amd64,linux/arm64,linux/arm/v7,linux/arm/v6,windows/amd64" in text


def _dst_faults(root: Path) -> None:
    index, seat = root / "fault.json", (_seat("alpha", "linux/amd64"),)
    decoy = root / "blobs" / "sha256" / "layer"
    decoy.parent.mkdir(parents=True)
    decoy.write_text("layer-bytes", encoding="utf-8")
    _dump(index, {
        "schemaVersion": 2, "mediaType": OCI_MANIFEST,
        "config": {"digest": _sha(1), "size": 3}, "layers": [{"digest": _sha(2), "size": 9}],
    })
    message = _raises(lambda: _only_opens(index, lambda: check_index(index, seat)), "refusing to inspect")
    assert "sha256" not in message and decoy.read_text(encoding="utf-8") == "layer-bytes"
    link = root / "link.json"
    _dump(root / "real.json", _wrap([_manifest(_sha(1), "linux", "amd64")]))
    link.symlink_to(root / "real.json")
    _raises(lambda: check_index(link, seat), "regular file")
    cases: tuple[tuple[dict[str, Any], str], ...] = (
        ({"schemaVersion": 1, "mediaType": OCI_INDEX, "manifests": []}, "schemaVersion"),
        (_wrap([{"mediaType": OCI_MANIFEST, "digest": "sha256:abcd", "size": 1, "platform": {}}]), "digest"),
        (_wrap([_manifest(_sha(1), "linux", "amd64", size=True)]), "size"),
        (_wrap([_manifest(_sha(n), "linux", "amd64") for n in range(MAX_MANIFESTS + 1)]), "256"),
        (_wrap([_manifest(_sha(1), "linux", "amd64"), _manifest(_sha(1), "linux", "arm64")]), "not stable"),
    )
    for payload, text in cases:
        _dump(index, payload)
        _raises(lambda: check_index(index, seat), text)
    index.write_bytes(b"{" + b" " * MAX_INDEX_BYTES)
    _raises(lambda: check_index(index, seat), "exceeds")
    index.write_text("{", encoding="utf-8")
    _raises(lambda: check_index(index, seat), "invalid JSON")
    index.write_text("[]", encoding="utf-8")
    _raises(lambda: check_index(index, seat), "object")
    _raises(lambda: collect_seats(None, ("alpha=linux",)), "os/arch")
    _raises(lambda: collect_seats(None, ("alpha=linux/amd64", "alpha=linux/arm64")), "duplicate")
    _raises(lambda: collect_seats(None, ()), "expected 1")
    _raises(lambda: _named_seat({"name": "alpha", "platform": "linux/amd64", "os": "linux", "architecture": "arm64"}, None), "disagree")
    _dump(index, _wrap([
        _manifest(_sha(8), "windows", "amd64", **{"os.version": "10.0.17763"}),
        _manifest(_sha(9), "windows", "amd64", **{"os.version": "10.0.20348"}),
    ], DOCKER_INDEX))
    report = check_index(index, (_seat("win", "windows/amd64"),))
    assert report["index"]["media_type"] == DOCKER_INDEX and report["ambiguous_count"] == 1
    assert report["seats"][0]["matches"] == [_sha(8), _sha(9)] and report["layers_pulled"] is False


def _dst_cli(root: Path) -> None:
    index, seats = root / "cli-index.json", root / "cli-seats.json"
    _dump(index, _wrap([_manifest(_sha(1), "linux", "amd64"), _manifest(_sha(2), "linux", "arm64", "")]))
    _dump(seats, {"alpha": "linux/amd64", "beta": {"os": "linux", "architecture": "arm64"}})
    assert [row["platform"] for row in load_seats(seats)] == ["linux/amd64", "linux/arm64"]
    assert check_index(index, load_seats(seats))["ok"]
    code, output, errors = _capture(("--help",))
    assert code == 0 and errors == "" and all(flag in output for flag in ("--json", "--strict", "--out", "--index"))
    code, output, errors = _capture(())
    assert code == 2 and output == "" and "error:" in errors
    selected = ("--index", str(index), "--seats", str(seats), "--json", "--strict")
    target = root / "nested" / "report.json"
    code, output, errors = _capture((*selected, "--out", str(target)))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n" == target.read_text(encoding="utf-8")
    mismatch = (*selected, "--seat", "gamma=linux/ppc64le")
    code, output, errors = _capture(mismatch)
    report = json.loads(output)
    assert code == 1 and errors == "" and report["seats"][2]["status"] == "mismatch"
    assert report["seats"][2]["available"] == ["linux/amd64", "linux/arm64"] and report["layers_pulled"] is False
    plain = tuple(arg for arg in mismatch if arg not in {"--json", "--strict"})
    code, text, errors = _capture(plain)
    assert code == 0 and errors == "" and "status=mismatch" in text and "available=linux/amd64,linux/arm64" in text
    code, output, errors = _capture(("--index", str(index), "--seat", "alpha"))
    assert code == 2 and output == "" and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    _dst_rules()
    _dst_match(root)
    _dst_faults(root)
    _dst_cli(root)


if __name__ == "__main__":
    raise SystemExit(main())
