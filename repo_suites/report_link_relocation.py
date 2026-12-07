from __future__ import annotations

import argparse
import json
import os
import posixpath
import random
import shutil
import tempfile
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from html.parser import HTMLParser
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .rt_common import canon

SCHEMA = 1
HARD_LIMIT = 1_000_000
DEFAULT_MAX_FILES = 5_000
DEFAULT_MAX_LINKS = 100_000
MAX_FILE_BYTES = 8 * 1024 * 1024
HTML_SUFFIXES = (".html", ".htm")
LINK_ATTRS = frozenset({"href", "src", "action", "formaction", "poster", "data"})
SRCSET_ATTRS = frozenset({"srcset", "imagesrcset"})
KINDS = (
    "absolute_path", "escapes_bundle", "malformed_url", "missing_file",
    "missing_fragment", "unreadable", "unsupported_base",
)
LinkRow = tuple[int, str, str, str]
FindingKey = tuple[str, int, str, str, str, str]
Expected = tuple[tuple[str, str, bool], ...]


class _Collector(HTMLParser):
    def __init__(self, max_links: int) -> None:
        assert 0 <= max_links <= HARD_LIMIT
        super().__init__(convert_charrefs=True)
        self.max_links = max_links
        self.ids: set[str] = set()
        self.links: list[LinkRow] = []
        self.base: LinkRow | None = None

    def _link(self, line: int, tag: str, attr: str, url: str) -> None:
        if len(self.links) >= self.max_links:
            raise ValueError("bundle exceeds the link limit")
        self.links.append((line, tag, attr, url.strip()))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        line = self.getpos()[0]
        for name, value in attrs:
            if value is None:
                continue
            if name == "id" or (name == "name" and tag == "a"):
                self.ids.add(value)
            elif tag == "base" and name == "href":
                self.base = (line, tag, name, value)
            elif name in LINK_ATTRS:
                self._link(line, tag, name, value)
            elif name in SRCSET_ATTRS:
                for candidate in value.split(",")[: self.max_links + 1]:
                    words = candidate.split()
                    if words:
                        self._link(line, tag, name, words[0])


@dataclass
class _Scan:
    root: Path
    real_root: Path
    max_links: int
    ids: dict[Path, frozenset[str]] = field(default_factory=dict)
    findings: list[dict[str, Any]] = field(default_factory=list)
    links: int = 0
    external: int = 0


def _bounded(raw: str) -> int:
    message = f"must be an integer from 1 to {HARD_LIMIT}"
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(message) from exc
    if not 0 < value <= HARD_LIMIT:
        raise argparse.ArgumentTypeError(message)
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m repo_suites.report_link_relocation",
        description="Copy a generated HTML report bundle to a new output root and report local links "
                    "that escape the bundle or point to missing files or fragment IDs.",
    )
    parser.add_argument("bundle", type=Path, help="generated report bundle directory")
    parser.add_argument("--relocate-to", type=Path,
                        help="empty directory that keeps the relocated copy (default: temporary)")
    parser.add_argument("--max-files", type=_bounded, default=DEFAULT_MAX_FILES,
                        help="maximum filesystem entries in the bundle")
    parser.add_argument("--max-links", type=_bounded, default=DEFAULT_MAX_LINKS,
                        help="maximum local and external links in the bundle")
    parser.add_argument("--strict", action="store_true", help="exit 1 when a finding exists")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _raise(exc: OSError) -> None:
    raise exc


def _walk(root: Path, max_files: int) -> tuple[int, list[str]]:
    assert 0 < max_files <= HARD_LIMIT
    total = 0
    docs: list[str] = []
    for directory, dirnames, filenames in os.walk(root, onerror=_raise):
        dirnames.sort()
        total += len(dirnames) + len(filenames)
        if total > max_files:
            raise ValueError(f"bundle has more than {max_files} filesystem entries")
        docs.extend(
            Path(directory, name).relative_to(root).as_posix()
            for name in filenames
            if name.lower().endswith(HTML_SUFFIXES)
        )
    return total, sorted(docs)


def _collect(path: Path, max_links: int) -> _Collector:
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError(f"html file exceeds {MAX_FILE_BYTES} bytes: {path.name}")
    collector = _Collector(max_links)
    collector.feed(path.read_text(encoding="utf-8", errors="replace"))
    collector.close()
    return collector


def _ids_for(scan: _Scan, path: Path) -> frozenset[str]:
    if path not in scan.ids:
        try:
            scan.ids[path] = frozenset(_collect(path, HARD_LIMIT).ids)
        except OSError:
            scan.ids[path] = frozenset()
    return scan.ids[path]


def _resolve(doc: str, url: str) -> tuple[str, str, str]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "malformed_url", "", ""
    if parts.scheme.lower() == "file" or len(parts.scheme) == 1:
        return "absolute_path", "", ""
    if parts.netloc or parts.scheme:
        return "external", "", ""
    if parts.path.startswith("/"):
        return "absolute_path", "", ""
    fragment = unquote(parts.fragment)
    if not parts.path:
        return "same", doc, fragment
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(doc), unquote(parts.path)))
    if joined == ".." or joined.startswith("../"):
        return "escapes_bundle", joined, fragment
    return "local", joined, fragment


def _target_file(scan: _Scan, rel: str) -> tuple[str, Path | None]:
    if "\x00" in rel:
        return "missing_file", None
    try:
        resolved = (scan.root / rel).resolve()
        if resolved.is_dir():
            resolved = (resolved / "index.html").resolve()
        if not resolved.is_relative_to(scan.real_root):
            return "escapes_bundle", None
        if not resolved.is_file():
            return "missing_file", None
    except (OSError, RuntimeError):
        return "missing_file", None
    return "ok", resolved


def _link_kind(scan: _Scan, doc: str, doc_path: Path, url: str) -> str | None:
    kind, rel, fragment = _resolve(doc, url)
    if kind == "external":
        scan.external += 1
        return None
    if kind not in ("same", "local"):
        return kind
    target = doc_path
    if kind == "local":
        status, found = _target_file(scan, rel)
        if found is None:
            return status
        target = found
    if not fragment or fragment.lower() == "top" or fragment.startswith(":~:"):
        return None
    if target.suffix.lower() not in HTML_SUFFIXES:
        return None
    return None if fragment in _ids_for(scan, target) else "missing_fragment"


def _add(scan: _Scan, doc: str, row: LinkRow, kind: str) -> None:
    assert kind in KINDS, kind
    line, tag, attr, url = row
    scan.findings.append({"file": doc, "line": line, "tag": tag, "attr": attr, "url": url, "kind": kind})


def _scan_doc(scan: _Scan, doc: str) -> None:
    resolved = (scan.root / doc).resolve()
    if not resolved.is_relative_to(scan.real_root):
        _add(scan, doc, (0, "", "file", doc), "escapes_bundle")
        return
    try:
        collector = _collect(resolved, scan.max_links - scan.links)
    except OSError:
        _add(scan, doc, (0, "", "file", doc), "unreadable")
        return
    scan.ids[resolved] = frozenset(collector.ids)
    if collector.base is not None:
        _add(scan, doc, collector.base, "unsupported_base")
        return
    for row in collector.links:
        scan.links += 1
        kind = _link_kind(scan, doc, resolved, row[3])
        if kind is not None:
            _add(scan, doc, row, kind)
    assert scan.links <= scan.max_links


def _scan(root: Path, max_files: int, max_links: int) -> tuple[_Scan, int, list[str]]:
    total, docs = _walk(root, max_files)
    scan = _Scan(root=root, real_root=root.resolve(), max_links=max_links)
    for doc in docs:
        _scan_doc(scan, doc)
    return scan, total, docs


def _relocate(bundle: Path, target: Path) -> None:
    source = bundle.resolve()
    destination = target.resolve()
    if destination.is_relative_to(source) or source.is_relative_to(destination):
        raise ValueError("relocation target must not overlap the bundle")
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ValueError(f"relocation target must be an empty directory: {target}")
    shutil.copytree(bundle, target, symlinks=True, dirs_exist_ok=True)


def _key(finding: dict[str, Any]) -> FindingKey:
    return (finding["file"], finding["line"], finding["tag"], finding["attr"], finding["url"], finding["kind"])


def _report(bundle: Path, total: int, docs: list[str], before: _Scan, after: _Scan) -> dict[str, Any]:
    in_place = {_key(finding) for finding in before.findings}
    relocated = {_key(finding) for finding in after.findings}
    findings = sorted(
        ({**finding, "relocation_only": _key(finding) not in in_place} for finding in after.findings),
        key=_key,
    )
    counts = {kind: sum(1 for finding in findings if finding["kind"] == kind) for kind in KINDS}
    assert sum(counts.values()) == len(findings)
    return {
        "schema": SCHEMA,
        "bundle": str(bundle),
        "files_checked": total,
        "html_files": len(docs),
        "links_checked": after.links,
        "external_links": after.external,
        "counts": counts,
        "relocation_only": sum(1 for finding in findings if finding["relocation_only"]),
        "in_place_only": len(in_place - relocated),
        "findings": findings,
        "ok": not findings,
    }


def check_bundle(
    bundle: Path,
    relocate_to: Path | None = None,
    max_files: int = DEFAULT_MAX_FILES,
    max_links: int = DEFAULT_MAX_LINKS,
) -> dict[str, Any]:
    assert isinstance(bundle, Path)
    assert 0 < max_files <= HARD_LIMIT and 0 < max_links <= HARD_LIMIT
    if not bundle.is_dir():
        raise ValueError(f"bundle is not a directory: {bundle}")
    before, total, docs = _scan(bundle, max_files, max_links)
    if relocate_to is not None:
        _relocate(bundle, relocate_to)
        after = _scan(relocate_to, max_files, max_links)[0]
    else:
        with tempfile.TemporaryDirectory(prefix="rs-report-reloc-") as raw:
            target = Path(raw) / "bundle"
            _relocate(bundle, target)
            after = _scan(target, max_files, max_links)[0]
    report = _report(bundle, total, docs, before, after)
    assert report["ok"] == (sum(report["counts"].values()) == 0)
    return report


def format_text(report: dict[str, Any]) -> str:
    lines = [
        f"schema={report['schema']} bundle={report['bundle']} html_files={report['html_files']} "
        f"links_checked={report['links_checked']} external_links={report['external_links']} "
        f"findings={len(report['findings'])} relocation_only={report['relocation_only']} ok={report['ok']}"
    ]
    lines.extend(
        f"kind={row['kind']} file={row['file']} line={row['line']} tag={row['tag']} "
        f"attr={row['attr']} url={row['url']} relocation_only={row['relocation_only']}"
        for row in report["findings"]
    )
    return "\n".join(lines)


def _emit(args: argparse.Namespace, report: dict[str, Any]) -> int:
    rendered = canon(report) if args.json else format_text(report)
    if args.out is None:
        print(rendered)
    else:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    return int(args.strict and not report["ok"])


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = check_bundle(args.bundle, args.relocate_to, args.max_files, args.max_links)
        return _emit(args, report)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.error(" ".join(str(exc).splitlines()))
    raise AssertionError("unreachable")


CLEAN_FILES = {
    "index.html": (
        "<!doctype html>\n<main id=\"main\">\n<a href=\"sub/page.html#sec\">p</a>\n<a href=\"sub/\">s</a>\n"
        "<link rel=\"stylesheet\" href=\"assets/style.css\">\n<a href=\"a%20b.html?v=1#x\">ab</a>\n"
        "<a href=\"https://example.com/x\">e</a>\n<a href=\"mailto:ops@example.com\">m</a>\n"
        "<a href=\"#top\">t</a>\n<a href=\"#main\">m</a>\n"
        "<img srcset=\"img/a.png 1x, img/b.png 2x\" src=\"img/a.png\">\n"
        "<a href=\"data/report.json#/runs/0\">j</a>\n</main>\n"
    ),
    "sub/page.html": "<h1 id=\"sec\">s</h1>\n<a href=\"../index.html#main\">back</a>\n",
    "sub/index.html": "<p>i</p>\n<a href='page.html#sec'>x</a>\n",
    "a b.html": "<a name=\"x\">x</a>\n",
    "assets/style.css": "body{}\n",
    "img/a.png": "a",
    "img/b.png": "b",
    "data/report.json": "{}\n",
}


def _write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _build_clean(bundle: Path) -> None:
    for rel, text in CLEAN_FILES.items():
        _write(bundle, rel, text)


def _fault_missing_asset(bundle: Path) -> Expected:
    (bundle / "assets" / "style.css").unlink()
    return (("index.html", "missing_file", False),)


def _fault_missing_fragment(bundle: Path) -> Expected:
    _write(bundle, "sub/page.html", "<h1>s</h1>\n<a href=\"../index.html#main\">back</a>\n")
    return (("index.html", "missing_fragment", False), ("sub/index.html", "missing_fragment", False))


def _fault_escape(bundle: Path) -> Expected:
    _write(bundle, "deep/escape.html", "<a href=\"../../outside.html\">o</a>\n")
    return (("deep/escape.html", "escapes_bundle", False),)


def _fault_absolute(bundle: Path) -> Expected:
    uri = (bundle / "index.html").resolve().as_uri()
    _write(bundle, "absolute.html", f"<a href=\"{uri}\">i</a>\n<img src=\"/img/a.png\">\n")
    return (("absolute.html", "absolute_path", False), ("absolute.html", "absolute_path", False))


def _fault_symlink(bundle: Path) -> Expected:
    (bundle / "img" / "linked.png").symlink_to((bundle / "img" / "a.png").resolve())
    _write(bundle, "symlink.html", "<img src=\"img/linked.png\">\n")
    return (("symlink.html", "escapes_bundle", True),)


def _fault_doc_symlink(bundle: Path) -> Expected:
    outside = bundle.parent / "outside.html"
    outside.write_text("<p>o</p>\n", encoding="utf-8")
    (bundle / "foreign.html").symlink_to(outside.resolve())
    return (("foreign.html", "escapes_bundle", False),)


def _fault_base(bundle: Path) -> Expected:
    _write(bundle, "based.html", "<base href=\"../\">\n<a href=\"index.html\">i</a>\n")
    return (("based.html", "unsupported_base", False),)


def _fault_hostile(bundle: Path) -> Expected:
    (bundle / "empty").mkdir()
    _write(bundle, "hostile.html", (
        "<a href=\"x%00y.html\">n</a>\n<a href=\"empty/\">e</a>\n"
        "<a href=\"#nope\">f</a>\n<a href=\"http://[\">bad</a>\n"
    ))
    return (
        ("hostile.html", "missing_file", False), ("hostile.html", "missing_file", False),
        ("hostile.html", "missing_fragment", False), ("hostile.html", "malformed_url", False),
    )


FAULTS: tuple[Callable[[Path], Expected], ...] = (
    _fault_missing_asset, _fault_missing_fragment, _fault_escape, _fault_absolute,
    _fault_symlink, _fault_doc_symlink, _fault_base, _fault_hostile,
)
DST_SEEDS = (3, 11, 29, 47)


def _observed(report: dict[str, Any]) -> list[tuple[str, str, bool]]:
    return sorted((row["file"], row["kind"], row["relocation_only"]) for row in report["findings"])


def _dst_clean(root: Path) -> Path:
    bundle = root / "clean" / "bundle"
    _build_clean(bundle)
    report = check_bundle(bundle)
    assert report["ok"] and report["findings"] == [], report["findings"]
    assert report["html_files"] == 4 and report["links_checked"] == 14
    assert report["external_links"] == 2 and report["relocation_only"] == report["in_place_only"] == 0
    assert canon(report) == canon(check_bundle(bundle))
    return bundle


def _dst_faults(root: Path, case: str, picks: Sequence[int]) -> Path:
    assert 0 < len(picks) <= len(FAULTS)
    bundle = root / case / "bundle"
    _build_clean(bundle)
    expected: list[tuple[str, str, bool]] = []
    for index in picks:
        expected.extend(FAULTS[index](bundle))
    report = check_bundle(bundle)
    assert _observed(report) == sorted(expected), (case, _observed(report), sorted(expected))
    assert not report["ok"] and len(report["findings"]) == len(expected)
    assert report["relocation_only"] == sum(1 for row in expected if row[2])
    assert canon(report) == canon(check_bundle(bundle))
    return bundle


def _dst_bounds(root: Path, bundle: Path) -> None:
    kept = root / "kept" / "copy"
    report = check_bundle(bundle, relocate_to=kept)
    assert report["ok"] and (kept / "index.html").is_file()
    for target in (kept, bundle / "inner", bundle, bundle.parent):
        try:
            check_bundle(bundle, relocate_to=target)
        except ValueError:
            continue
        raise AssertionError(f"relocation target accepted: {target}")
    for files, links in ((3, DEFAULT_MAX_LINKS), (DEFAULT_MAX_FILES, 5)):
        try:
            check_bundle(bundle, max_files=files, max_links=links)
        except ValueError:
            continue
        raise AssertionError("bundle limit not enforced")


def _capture(action: Callable[[], int]) -> tuple[int, str, str]:
    output, errors = StringIO(), StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        try:
            code = action()
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    return code, output.getvalue(), errors.getvalue()


def _dst_cli(root: Path, bundle: Path, faulty: Path) -> None:
    code, output, errors = _capture(lambda: main(["--help"]))
    assert code == 0 and "--relocate-to" in output and "--strict" in output and errors == ""
    code, output, errors = _capture(lambda: main([str(bundle), "--json", "--strict"]))
    assert code == 0 and errors == "" and output == canon(json.loads(output)) + "\n"
    target = root / "cli" / "nested" / "report.json"
    code, output, errors = _capture(lambda: main([str(faulty), "--json", "--strict", "--out", str(target)]))
    assert code == 1 and output == errors == ""
    written = target.read_text(encoding="utf-8")
    assert written == canon(json.loads(written)) + "\n" and not json.loads(written)["ok"]
    code, output, errors = _capture(lambda: main([str(faulty)]))
    assert code == 0 and errors == "" and "ok=False" in output and "kind=" in output
    kept = root / "cli" / "kept"
    code, output, errors = _capture(lambda: main([str(bundle), "--relocate-to", str(kept)]))
    assert code == 0 and "ok=True" in output and (kept / "sub" / "page.html").is_file()
    rejected: tuple[tuple[str, ...], ...] = (
        (), (str(root / "missing"),), (str(bundle), "--max-files", "0"), (str(bundle), "--max-files", "nan"),
        (str(bundle), "--relocate-to", str(kept)), (str(bundle), "--max-links", "2"), ("a\x00b",),
    )
    for argv in rejected:
        code, output, errors = _capture(lambda argv=argv: main(list(argv)))
        assert code == 2 and output == "" and "error:" in errors, (argv, errors)
    assert "Traceback" not in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    clean = _dst_clean(root)
    faulty = _dst_faults(root, "all-faults", range(len(FAULTS)))
    for seed in DST_SEEDS:
        rng = random.Random(seed)
        picks = sorted(rng.sample(range(len(FAULTS)), rng.randint(1, len(FAULTS))))
        _dst_faults(root, f"seed-{seed}", picks)
    _dst_bounds(root, clean)
    _dst_cli(root, clean, faulty)
    args = build_parser().parse_args(["bundle"])
    assert args.relocate_to is None and args.out is None and not args.strict and not args.json
    assert args.max_files == DEFAULT_MAX_FILES and args.max_links == DEFAULT_MAX_LINKS


if __name__ == "__main__":
    raise SystemExit(main())
