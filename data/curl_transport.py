"""curl サブプロセスで通信する httpx のトランスポート。

JRA 公式サイト（Akamai の背後）は Python の TLS フィンガープリントを 403 で拒否するが、
curl は同じ回線から通る。そこで実際の通信だけを curl に任せ、間隔制限・キャッシュ・デコードは
呼び出し側（`JraFetcher`）のまま使う。

- シェルは介さない（引数はリストで渡す）。`-q` で ~/.curlrc を読まない
- プロキシは curl 自身が環境変数（HTTPS_PROXY / NO_PROXY 等）から読む
- User-Agent などのヘッダは httpx のリクエストのものをそのまま渡す（ブラウザへの偽装はしない）
- 自動で再試行しない。リダイレクトも追わない（httpx の既定と同じ）
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Callable, Sequence

import httpx

# curl に渡さないヘッダ（curl が自分で付ける・付け方を決めるもの）
_SKIP_REQUEST_HEADERS = {"host", "content-length", "accept-encoding", "connection", "transfer-encoding"}
# 応答から外すヘッダ（本文は curl が展開済みで、長さも変わっているため）
_SKIP_RESPONSE_HEADERS = {"content-encoding", "content-length", "transfer-encoding"}

# curl の終了コード → httpx の例外
_CONNECT_ERRORS = {5, 6, 7, 35, 51, 53, 54, 58, 59, 60, 66, 77, 83, 90, 91, 97}
_TIMEOUT = 28


@dataclass
class CurlResult:
    returncode: int
    stdout: bytes
    stderr: bytes


Runner = Callable[[Sequence[str], bytes, float], CurlResult]


def _default_runner(argv: Sequence[str], stdin: bytes, timeout: float) -> CurlResult:
    p = subprocess.run(list(argv), input=stdin, capture_output=True, timeout=timeout, check=False)
    return CurlResult(p.returncode, p.stdout, p.stderr)


def parse_header_dump(raw: bytes) -> tuple[int, list[tuple[str, str]]]:
    """--dump-header の内容から、最後の応答のステータスとヘッダを取り出す。

    CONNECT（プロキシ）や 100 Continue の応答が前に入ることがあるので、最後の `HTTP/` ブロックだけを使う。
    """
    text = raw.decode("iso-8859-1")
    blocks: list[list[str]] = []
    for line in text.splitlines():
        line = line.rstrip("\r")
        if line.startswith("HTTP/"):
            blocks.append([line])
        elif blocks and line:
            blocks[-1].append(line)
    if not blocks:
        raise httpx.RemoteProtocolError("curl の応答ヘッダを読めませんでした")
    status_line, *header_lines = blocks[-1]
    parts = status_line.split(None, 2)
    try:
        status = int(parts[1])
    except (IndexError, ValueError):
        raise httpx.RemoteProtocolError("curl の応答のステータス行を読めませんでした") from None
    headers: list[tuple[str, str]] = []
    for h in header_lines:
        name, sep, value = h.partition(":")
        if sep and name.strip().lower() not in _SKIP_RESPONSE_HEADERS:
            headers.append((name.strip(), value.strip()))
    return status, headers


class CurlTransport(httpx.BaseTransport):
    def __init__(self, *, curl: str = "curl", runner: Runner | None = None, default_timeout: float = 30.0):
        self.curl = curl
        self._run = runner or _default_runner
        self.default_timeout = default_timeout

    def _max_time(self, request: httpx.Request) -> float:
        t = request.extensions.get("timeout") or {}
        values = [v for v in (t.get("connect"), t.get("read"), t.get("write")) if v is not None]
        return max(values) if values else self.default_timeout

    def build_argv(self, request: httpx.Request, header_file: str, max_time: float) -> list[str]:
        argv = [
            self.curl,
            "-q",
            "--silent",
            "--show-error",
            "--compressed",
            "--proto", "=http,https",
            "--suppress-connect-headers",
            "--dump-header", header_file,
            "--output", "-",
            "--max-time", f"{max_time:g}",
        ]
        method = request.method.upper()
        if method == "HEAD":
            argv.append("--head")
        elif method not in ("GET", "POST"):
            argv += ["--request", method]
        for raw_name, raw_value in request.headers.raw:  # 元の大文字・小文字のまま渡す
            name, value = raw_name.decode("latin-1"), raw_value.decode("latin-1")
            if name.lower() in _SKIP_REQUEST_HEADERS:
                continue
            argv += ["-H", f"{name}: {value}"]
        if method not in ("GET", "HEAD"):
            argv += ["--data-binary", "@-"]
        argv += ["--url", str(request.url)]
        return argv

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        max_time = self._max_time(request)
        fd, header_file = tempfile.mkstemp(prefix="keiba-curl-", suffix=".hdr")
        os.close(fd)
        try:
            argv = self.build_argv(request, header_file, max_time)
            try:
                result = self._run(argv, body, max_time + 10)
            except subprocess.TimeoutExpired:
                raise httpx.ReadTimeout("curl が時間内に終わりませんでした", request=request) from None
            except FileNotFoundError:
                raise httpx.ConnectError("curl が見つかりません", request=request) from None
            if result.returncode != 0:
                msg = f"curl の終了コード {result.returncode}: {result.stderr.decode(errors='replace').strip()[:200]}"
                if result.returncode == _TIMEOUT:
                    raise httpx.ReadTimeout(msg, request=request)
                if result.returncode in _CONNECT_ERRORS:
                    raise httpx.ConnectError(msg, request=request)
                raise httpx.TransportError(msg, request=request)
            with open(header_file, "rb") as fh:
                status, headers = parse_header_dump(fh.read())
        finally:
            try:
                os.unlink(header_file)
            except OSError:
                pass
        return httpx.Response(status, headers=headers, content=result.stdout, request=request)
