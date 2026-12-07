from __future__ import annotations

import argparse
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, Never
from unittest.mock import patch
from urllib.parse import urlsplit

from .rt_common import canon

DEFAULT_TIMEOUT = 5.0
MAX_TIMEOUT = 60.0
DEFAULT_PORT = 443
MAX_URL_CHARS = 8192
DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")

VERIFY_STATUS = {
    2: "untrusted_chain",
    9: "not_yet_valid",
    10: "expired",
    18: "untrusted_chain",
    19: "untrusted_chain",
    20: "untrusted_chain",
    21: "untrusted_chain",
    27: "untrusted_chain",
    28: "untrusted_chain",
    62: "hostname_mismatch",
    64: "hostname_mismatch",
}

DIAGNOSTICS = {
    "ok": "TLS certificate and hostname verification succeeded.",
    "hostname_mismatch": "Certificate identity does not match the URL host. Check the host and certificate.",
    "expired": "A certificate has expired. Check the system clock and certificate renewal.",
    "not_yet_valid": "A certificate is not yet valid. Check the system clock and certificate validity dates.",
    "untrusted_chain": "The certificate chain is not trusted. Check the issuer chain and seat roots.",
    "certificate_error": "Certificate verification failed. Check the numeric verify code and certificate.",
    "tls_error": "TLS handshake failed. Check the endpoint TLS configuration.",
    "timeout": "TCP connection or TLS handshake timed out. Check reachability or increase --timeout.",
    "connection_error": "Network connection failed. Check DNS, port, and network reachability.",
    "trust_store_error": "Could not initialize the seat trust store. Check the default CA settings.",
}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        super().error(
            "invalid arguments; supply one HTTPS URL without user information "
            "and a timeout greater than 0 and at most 60 seconds (see --help)"
        )


def _timeout(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("invalid timeout") from None
    if not math.isfinite(value) or not 0 < value <= MAX_TIMEOUT:
        raise argparse.ArgumentTypeError("invalid timeout")
    return value


def _dns_or_ipv4(host: str) -> str:
    try:
        return str(ipaddress.IPv4Address(host))
    except ipaddress.AddressValueError:
        pass
    normalized = host.encode("idna").decode("ascii").lower()
    name = normalized.removesuffix(".")
    if not 0 < len(name) <= 253:
        raise ValueError
    labels = name.split(".")
    if all(label.isdecimal() for label in labels) or not all(DNS_LABEL.fullmatch(label) for label in labels):
        raise ValueError
    try:
        socket.inet_aton(normalized)
    except OSError:
        return normalized
    raise ValueError


def _port(raw: str) -> int:
    if not raw or not raw.isascii() or not raw.isdecimal():
        raise ValueError
    digits = raw.lstrip("0")
    if not 0 < len(digits) <= 5:
        raise ValueError
    value = int(digits)
    if value > 65535:
        raise ValueError
    return value


def _endpoint(raw: str) -> tuple[str, int]:
    try:
        if not 0 < len(raw) <= MAX_URL_CHARS:
            raise ValueError
        if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in raw):
            raise ValueError
        parts = urlsplit(raw)
        authority = parts.netloc
        if parts.scheme != "https" or not authority or any(char in authority for char in "@%\\"):
            raise ValueError
        if authority.startswith("["):
            literal, closing, suffix = authority[1:].partition("]")
            if not closing or (suffix and not suffix.startswith(":")):
                raise ValueError
            host = str(ipaddress.IPv6Address(literal))
            port = _port(suffix[1:]) if suffix else DEFAULT_PORT
        else:
            name, separator, suffix = authority.partition(":")
            host = _dns_or_ipv4(name)
            port = _port(suffix) if separator else DEFAULT_PORT
        return host, port
    except ValueError:
        raise argparse.ArgumentTypeError("invalid HTTPS URL") from None


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m repo_suites.tls_trust_probe",
        description="Check an HTTPS endpoint using authenticated TLS and the seat trust store. Send no HTTP request.",
        allow_abbrev=False,
    )
    parser.add_argument("url", type=_endpoint, help="HTTPS URL without user information; only host and port are used")
    parser.add_argument(
        "--timeout",
        type=_timeout,
        default=DEFAULT_TIMEOUT,
        metavar="SECONDS",
        help="timeout for TCP socket attempts and TLS handshake, not DNS resolution (default: 5)",
    )
    parser.add_argument("--strict", action="store_true", help="exit with 1 on diagnostic failure")
    parser.add_argument("--json", action="store_true", help="emit canonical JSON")
    parser.add_argument("--out", type=Path, help="write the report to this file instead of stdout")
    return parser


def _seat_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    return context


def _report(host: str, port: int, status: str, verify_code: int | None = None) -> dict[str, Any]:
    return {
        "host": host,
        "port": port,
        "ok": status == "ok",
        "status": status,
        "verify_code": verify_code,
        "message": DIAGNOSTICS[status],
    }


def probe(host: str, port: int, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    assert host and 1 <= port <= 65535
    assert math.isfinite(timeout) and 0 < timeout <= MAX_TIMEOUT
    try:
        context = _seat_context()
    except (OSError, ValueError):
        return _report(host, port, "trust_store_error")
    try:
        with (
            socket.create_connection((host, port), timeout=timeout) as raw,
            context.wrap_socket(raw, server_hostname=host.removesuffix(".")),
        ):
            pass
    except ssl.SSLCertVerificationError as exc:
        code = getattr(exc, "verify_code", None)
        status = VERIFY_STATUS.get(code, "certificate_error") if code is not None else "certificate_error"
        return _report(host, port, status, code)
    except ssl.SSLError:
        return _report(host, port, "tls_error")
    except TimeoutError:
        return _report(host, port, "timeout")
    except OSError:
        return _report(host, port, "connection_error")
    return _report(host, port, "ok")


def format_text(report: Mapping[str, Any]) -> str:
    code = report["verify_code"]
    return (
        f"host={report['host']} port={report['port']} ok={str(report['ok']).lower()} "
        f"status={report['status']} verify_code={code if code is not None else 'null'}\n"
        f"{report['message']}"
    )


def _emit(args: argparse.Namespace, report: Mapping[str, Any]) -> int:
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
    host, port = args.url
    report = probe(host, port, args.timeout)
    try:
        return _emit(args, report)
    except (OSError, ValueError):
        parser.exit(2, f"{parser.prog}: error: cannot write output\n")
    raise AssertionError("unreachable")


def _dst_cli(args: list[str]) -> tuple[int, str, str]:
    with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
        try:
            code = main(args)
        except SystemExit as exc:
            assert isinstance(exc.code, int)
            code = exc.code
    for secret in ("private-user", "private-pass", "private-path", "private-query", "private-fragment", "private-error"):
        assert secret not in out.getvalue() and secret not in err.getvalue()
    return code, out.getvalue(), err.getvalue()


def _dst_cert_error(code: int) -> ssl.SSLCertVerificationError:
    error = ssl.SSLCertVerificationError(1, "private-error")
    error.verify_code = code
    return error


def _dst_handshake(
    argv: list[str], host: str, port: int = DEFAULT_PORT, timeout: float = DEFAULT_TIMEOUT,
    stage: str = "", error: OSError | None = None,
) -> tuple[int, str]:
    assert stage in ("", "trust", "connect", "tls") and (stage == "") == (error is None)
    raw = object()
    with (
        patch.object(ssl.SSLContext, "load_default_certs", autospec=True,
                     side_effect=error if stage == "trust" else None) as load_roots,
        patch.object(socket, "create_connection", return_value=nullcontext(raw),
                     side_effect=error if stage == "connect" else None) as connect,
        patch.object(ssl.SSLContext, "wrap_socket", autospec=True, return_value=nullcontext(),
                     side_effect=error if stage == "tls" else None) as wrap,
    ):
        rc, out, err = _dst_cli(argv)
    assert not err
    load_roots.assert_called_once()
    ctx, purpose = load_roots.call_args.args
    assert purpose is ssl.Purpose.SERVER_AUTH and ctx.keylog_filename is None
    assert ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED
    if stage == "trust":
        connect.assert_not_called()
    else:
        connect.assert_called_once_with((host, port), timeout=timeout)
    if stage in ("trust", "connect"):
        wrap.assert_not_called()
    else:
        wrap.assert_called_once_with(ctx, raw, server_hostname=host.removesuffix("."))
    return rc, out


def _dst_validation() -> None:
    bad_urls = (
        "http://example.test/private-path",
        "https://",
        "https://example.test:99999/private-path",
        "https://private-user:private-pass@example.test/private-path?private-query",
        "https://private-user:private-pass@[::1/private-path?private-query",
    )
    with patch.object(socket, "create_connection", side_effect=AssertionError) as connect:
        rc, out, err = _dst_cli(["--help"])
        assert rc == 0 and "usage:" in out and not err
        assert all(flag in out for flag in ("--json", "--strict", "--out", "--timeout"))
        for url in bad_urls:
            rc, out, err = _dst_cli([url])
            assert rc == 2 and not out and "error:" in err
        for timeout in ("nan", "inf", "0", "-1", "61", "invalid"):
            rc, out, err = _dst_cli(["https://example.test", "--timeout", timeout])
            assert rc == 2 and not out and "error:" in err
        connect.assert_not_called()


def _dst_outputs(directory: Path, url: str) -> None:
    rc, out = _dst_handshake([url, "--json", "--strict"], "example.test")
    report = json.loads(out)
    assert rc == 0 and report["ok"] is True and report["status"] == "ok"
    assert (report["host"], report["port"], report["verify_code"]) == ("example.test", 443, None)
    assert out == canon(report) + "\n"
    target = directory / "nested" / "report.json"
    args = ["https://[2001:db8::1]:8443/private-path", "--json", "--timeout", "2.5", "--out", str(target)]
    rc, out = _dst_handshake(args, "2001:db8::1", 8443, 2.5)
    saved = target.read_text(encoding="utf-8")
    report = json.loads(saved)
    assert rc == 0 and not out and "private-path" not in saved and saved == canon(report) + "\n"
    assert report["host"] == "2001:db8::1" and report["port"] == 8443 and report["ok"] is True
    rc, out = _dst_handshake([url], "example.test", stage="tls", error=_dst_cert_error(10))
    assert rc == 0 and "expired" in out and "example.test" in out
    rc, out = _dst_handshake(["https://EXAMPLE.TEST.", "--json"], "example.test.")
    assert rc == 0 and json.loads(out)["ok"] is True


def _dst_faults(url: str) -> None:
    for code, status in (
        (62, "hostname_mismatch"), (64, "hostname_mismatch"), (10, "expired"),
        (9, "not_yet_valid"), (18, "untrusted_chain"), (19, "untrusted_chain"),
        (20, "untrusted_chain"), (21, "untrusted_chain"), (12345, "certificate_error"),
    ):
        host = "192.0.2.1" if code == 64 else "example.test"
        target = "https://192.0.2.1" if code == 64 else url
        rc, out = _dst_handshake([target, "--json", "--strict"], host, stage="tls", error=_dst_cert_error(code))
        report = json.loads(out)
        assert rc == 1 and report["ok"] is False
        assert report["status"] == status and report["verify_code"] == code
    for stage, error, status in (
        ("tls", ssl.SSLError("private-error"), "tls_error"),
        ("tls", TimeoutError("private-error"), "timeout"),
        ("connect", TimeoutError("private-error"), "timeout"),
        ("connect", ConnectionRefusedError("private-error"), "connection_error"),
        ("trust", OSError("private-error"), "trust_store_error"),
    ):
        rc, out = _dst_handshake([url, "--json", "--strict"], "example.test", stage=stage, error=error)
        report = json.loads(out)
        assert rc == 1 and report["ok"] is False
        assert report["status"] == status and report["verify_code"] is None


def run_dst(root: Path) -> None:
    assert isinstance(root, Path)
    root.mkdir(parents=True, exist_ok=True)
    url = "https://EXAMPLE.TEST/private-path?private-query#private-fragment"
    with tempfile.TemporaryDirectory(dir=root) as temporary:
        directory = Path(temporary)
        keylog = directory / "keylog"
        with patch.dict(os.environ, {"SSLKEYLOGFILE": str(keylog)}):
            _dst_validation()
            _dst_outputs(directory, url)
            _dst_faults(url)
        assert not keylog.exists()


if __name__ == "__main__":
    raise SystemExit(main())
