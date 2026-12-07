from __future__ import annotations

import argparse
import io
import os
import random
import sys
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable, Sequence
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import NoReturn, TypedDict
from unittest.mock import patch

from .rt_common import canon

MAX_URL_CHARS = 65_536
_bypass_environment: Callable[[str, dict[str, str]], bool] = vars(urllib.request)["proxy_bypass_environment"]


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, f"{self.prog}: error: invalid command-line arguments; use --help for usage\n")


class RouteReport(TypedDict):
    ok: bool
    scheme: str
    route: str
    reason: str


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(
        prog="python -m repo_suites.proxy_bypass_check",
        allow_abbrev=False,
        description="Predict urllib's HTTP(S) environment proxy selection without network access.",
        epilog=(
            "Only environment proxy selection is checked. OS proxy settings, DNS and "
            "reachability are not tested. A host rule matches the host or a subdomain. "
            "A rule with a port requires that port explicitly in the URL. "
            "Reports and errors omit the URL, proxy addresses and bypass rules."
        ),
    )
    parser.add_argument("--url", required=True, help=f"absolute HTTP(S) URL, up to {MAX_URL_CHARS} characters")
    parser.add_argument(
        "--no-proxy",
        metavar="RULES",
        help="replace the environment NO_PROXY rules; an empty value disables all bypass rules",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 when a proxy is selected; otherwise exit 0",
    )
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="also write the report to this file")
    return parser


def _request(raw: str) -> urllib.request.Request:
    if not 0 < len(raw) <= MAX_URL_CHARS or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in raw):
        raise ValueError("invalid URL")
    try:
        parsed = urllib.parse.urlsplit(raw)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError
        if parsed.port is None and parsed.netloc.endswith(":"):
            raise ValueError
        return urllib.request.Request(raw)
    except ValueError:
        raise ValueError("invalid URL") from None


def build_report(raw_url: str, no_proxy: str | None = None) -> RouteReport:
    request = _request(raw_url)
    proxies = urllib.request.getproxies_environment()
    if no_proxy is not None:
        proxies["no"] = no_proxy
    if request.type not in proxies:
        route, reason = "direct", "no-scheme-proxy"
    elif _bypass_environment(request.host, proxies):
        route, reason = "direct", "bypass-rule-match"
    else:
        route, reason = "proxy", "scheme-proxy"
    return {"ok": route == "direct", "scheme": request.type, "route": route, "reason": reason}


def format_text(report: RouteReport) -> str:
    ok = "true" if report["ok"] else "false"
    return (
        f"ok={ok} scheme={report['scheme']} route={report['route']} "
        f"reason={report['reason']}"
    )


def _emit(args: argparse.Namespace, report: RouteReport) -> None:
    rendered = canon(report) if args.json else format_text(report)
    output = rendered + "\n"
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(output, encoding="utf-8")
    sys.stdout.write(output)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = build_report(args.url, args.no_proxy)
    except ValueError:
        print(
            "error: invalid URL: use an absolute HTTP(S) URL with a valid host and port",
            file=sys.stderr,
        )
        return 2
    try:
        _emit(args, report)
    except (OSError, ValueError):
        print("error: could not write the report", file=sys.stderr)
        return 2
    return int(args.strict and not report["ok"])


_CANARY = "private-dst-value"
_PROXY = f"http://{_CANARY}-user:{_CANARY}-password@{_CANARY}-proxy.invalid:3128"


def _invoke(argv: tuple[str, ...], env: dict[str, str]) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with patch.dict(os.environ, env, clear=True), redirect_stdout(output), redirect_stderr(errors):
        try:
            code = main(argv)
        except SystemExit as exc:
            assert type(exc.code) is int
            code = exc.code
    stdout, stderr = output.getvalue(), errors.getvalue()
    assert _CANARY not in stdout and _CANARY not in stderr
    return code, stdout, stderr


def _expect_route(url: str, env: dict[str, str], reason: str, *options: str) -> None:
    code, output, errors = _invoke(("--url", url, "--strict", "--json", *options), env)
    direct = reason != "scheme-proxy"
    expected = {
        "ok": direct,
        "scheme": url.partition(":")[0].lower(),
        "route": "direct" if direct else "proxy",
        "reason": reason,
    }
    assert code == int(not direct) and not errors
    assert output == canon(expected) + "\n"


def _dst_bypass_rules(seed: int) -> None:
    rng = random.Random(seed)
    host = f"svc{rng.randrange(100_000)}.internal"
    port = rng.randrange(1024, 65535)
    cases = (
        (host, host, True),
        (f"api.{host}", f"ignore.invalid, .{host.upper()} ", True),
        (f"not{host}", host, False),
        (f"{host}.outside.invalid", host, False),
        (f"{host}:{port}", host, True),
        (f"{host}:{port}", f"{host}:{port}", True),
        (f"api.{host}:{port}", f"{host}:{port}", True),
        (f"{host}:{port + 1}", f"{host}:{port}", False),
        (f"{host}:80", f"{host}:80", True),
        (host, f"{host}:80", False),
        (host, "*", True),
    )
    for authority, rule, bypass in cases:
        env = {"HTTP_PROXY": _PROXY, "NO_PROXY": rule}
        _expect_route(f"http://{authority}/", env, "bypass-rule-match" if bypass else "scheme-proxy")


def _dst_environment() -> None:
    url = "http://api.internal/"
    for env in (
        {},
        {"HTTPS_PROXY": _PROXY, "NO_PROXY": "*"},
        {"ALL_PROXY": _PROXY},
        {"HTTP_PROXY": _PROXY, "REQUEST_METHOD": "GET"},
        {"HTTP_PROXY": _PROXY, "http_proxy": ""},
    ):
        _expect_route(url, env, "no-scheme-proxy")
    _expect_route(url, {"http_proxy": _PROXY, "REQUEST_METHOD": "GET"}, "scheme-proxy")
    _expect_route(url, {"HTTP_PROXY": _PROXY, "NO_PROXY": "*", "no_proxy": ""}, "scheme-proxy")
    env = {"HTTPS_PROXY": _PROXY, "NO_PROXY": f"api.internal:443,{_CANARY}"}
    _expect_route("https://api.internal/", env, "scheme-proxy")
    _expect_route("https://api.internal:443/", env, "bypass-rule-match")
    _expect_route("https://api.internal:443/", env, "scheme-proxy", "--no-proxy", "")
    _expect_route("https://api.internal/", env, "bypass-rule-match", "--no-proxy", ".internal")


def _dst_io(root: Path) -> None:
    url = f"https://{_CANARY}-user:{_CANARY}-password@{_CANARY}.invalid/{_CANARY}?token={_CANARY}"
    env = {"https_proxy": _PROXY, "no_proxy": f"{_CANARY}-unmatched.invalid"}
    path = root / "reports" / "route"
    args = ("--url", url, "--out", str(path))
    for options in ((), ("--json", "--strict")):
        code, output, errors = _invoke((*args, *options), env)
        assert code == int("--strict" in options) and not errors
        assert "scheme-proxy" in output and path.read_text(encoding="utf-8") == output
    code, output, errors = _invoke(("--help",), {})
    assert code == 0 and not errors
    for option in ("--url", "--no-proxy", "--strict", "--json", "--out"):
        assert option in output
    for invalid in (
        (),
        ("--url", url, f"--{_CANARY}"),
        ("--url", f"ftp://{_CANARY}.invalid/"),
        ("--url", f"http://{_CANARY}.invalid:bad/"),
        ("--url", f"http://[{_CANARY}/"),
        ("--url", url, "--out", str(path / _CANARY)),
    ):
        code, output, errors = _invoke(invalid, env)
        assert code == 2 and not output and "error:" in errors


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    with (
        patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS lookup")),
        patch("socket.socket", side_effect=AssertionError("unexpected socket")),
        tempfile.TemporaryDirectory(dir=root) as directory,
    ):
        _dst_bypass_rules(2026)
        _dst_environment()
        _dst_io(Path(directory))


if __name__ == "__main__":
    raise SystemExit(main())
