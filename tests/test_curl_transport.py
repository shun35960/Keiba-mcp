"""curl トランスポートのテスト。curl は起動しない（runner を差し替える）。ネットワークにも出ない。"""

from __future__ import annotations

import httpx
import pytest

from data.curl_transport import CurlResult, CurlTransport, parse_header_dump
from data.scraper import JraFetcher

SJIS_PAGE = "<html><title>出馬表</title></html>".encode("cp932")


class FakeCurl:
    """argv を記録し、--dump-header のファイルにヘッダを書いて、決まった結果を返す。"""

    def __init__(self, headers: bytes = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n\r\n",
                 stdout: bytes = SJIS_PAGE, returncode: int = 0, stderr: bytes = b"", exc: Exception | None = None):
        self.headers, self.stdout, self.returncode, self.stderr, self.exc = headers, stdout, returncode, stderr, exc
        self.calls: list[tuple[list[str], bytes, float]] = []

    def __call__(self, argv, stdin, timeout):
        self.calls.append((list(argv), stdin, timeout))
        if self.exc is not None:
            raise self.exc
        path = argv[argv.index("--dump-header") + 1]
        with open(path, "wb") as fh:
            fh.write(self.headers)
        return CurlResult(self.returncode, self.stdout, self.stderr)


def client(fake: FakeCurl) -> httpx.Client:
    return httpx.Client(
        base_url="https://www.jra.go.jp",
        headers={"User-Agent": "keiba-mcp (personal use)"},
        timeout=30.0,
        transport=CurlTransport(runner=fake),
        trust_env=False,
    )


def header_values(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, a in enumerate(argv) if a == "-H"]


def test_post_builds_safe_command():
    fake = FakeCurl()
    resp = client(fake).post("/JRADB/accessD.html", data={"cname": "pw01dli00/F3"})
    assert resp.status_code == 200
    argv, stdin, _ = fake.calls[0]
    assert argv[0] == "curl" and argv[1] == "-q"
    for opt in ("--silent", "--show-error", "--compressed", "--suppress-connect-headers"):
        assert opt in argv
    assert argv[argv.index("--proto") + 1] == "=http,https"
    assert argv[argv.index("--output") + 1] == "-"
    assert argv[argv.index("--max-time") + 1] == "30"
    assert argv[argv.index("--url") + 1] == "https://www.jra.go.jp/JRADB/accessD.html"
    # 本文は標準入力から渡す（引数に載せない）
    assert argv[argv.index("--data-binary") + 1] == "@-"
    assert stdin == b"cname=pw01dli00%2FF3"
    assert all("pw01dli00" not in a for a in argv)
    hs = header_values(argv)
    assert "User-Agent: keiba-mcp (personal use)" in hs
    assert any(h.lower() == "content-type: application/x-www-form-urlencoded" for h in hs)
    lowered = [h.split(":", 1)[0].lower() for h in hs]
    for skipped in ("accept-encoding", "host", "content-length", "connection"):
        assert skipped not in lowered


def test_get_has_no_body_option():
    fake = FakeCurl()
    client(fake).get("/")
    argv, stdin, _ = fake.calls[0]
    assert "--data-binary" not in argv and "--request" not in argv
    assert stdin == b""


def test_response_body_and_headers():
    fake = FakeCurl(
        headers=b"HTTP/2 200\r\ncontent-type: text/html\r\ncontent-encoding: gzip\r\ncontent-length: 12\r\n\r\n"
    )
    resp = client(fake).post("/JRADB/accessD.html", data={"cname": "x"})
    # curl が展開済みなので content-encoding / content-length は外す
    assert "content-encoding" not in resp.headers and resp.headers["content-type"] == "text/html"
    assert resp.content == SJIS_PAGE
    # JraFetcher と同じデコードで既存パーサの前提の文字列が得られる
    assert resp.content.decode(resp.charset_encoding or "cp932") == "<html><title>出馬表</title></html>"


def test_parse_uses_last_block_after_connect_and_continue():
    raw = (
        b"HTTP/1.1 200 Connection established\r\n\r\n"
        b"HTTP/1.1 100 Continue\r\n\r\n"
        b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/html; charset=Shift_JIS\r\nServer: AkamaiGHost\r\n\r\n"
    )
    status, headers = parse_header_dump(raw)
    assert status == 403
    assert ("Content-Type", "text/html; charset=Shift_JIS") in headers
    assert ("Server", "AkamaiGHost") in headers


def test_parse_rejects_empty():
    with pytest.raises(httpx.RemoteProtocolError):
        parse_header_dump(b"")


def test_http_error_status_is_returned_not_raised():
    fake = FakeCurl(headers=b"HTTP/1.1 403 Forbidden\r\n\r\n", stdout=b"Access Denied")
    resp = client(fake).post("/JRADB/accessD.html", data={"cname": "x"})
    assert resp.status_code == 403


@pytest.mark.parametrize(
    "code,exc",
    [(28, httpx.ReadTimeout), (7, httpx.ConnectError), (6, httpx.ConnectError), (35, httpx.ConnectError),
     (5, httpx.ConnectError), (56, httpx.TransportError), (52, httpx.TransportError)],
)
def test_exit_code_to_exception(code, exc):
    fake = FakeCurl(returncode=code, stderr=b"curl: (x) failed")
    with pytest.raises(exc):
        client(fake).post("/JRADB/accessD.html", data={"cname": "x"})
    assert len(fake.calls) == 1  # 再試行しない


def test_subprocess_timeout_and_missing_curl():
    import subprocess

    with pytest.raises(httpx.ReadTimeout):
        client(FakeCurl(exc=subprocess.TimeoutExpired("curl", 40))).get("/")
    with pytest.raises(httpx.ConnectError):
        client(FakeCurl(exc=FileNotFoundError())).get("/")


def test_header_file_is_removed():
    import os

    fake = FakeCurl()
    client(fake).get("/")
    path = fake.calls[0][0][fake.calls[0][0].index("--dump-header") + 1]
    assert not os.path.exists(path)


def test_fetcher_defaults_to_curl_without_env_proxy(tmp_path, monkeypatch):
    # NO_PROXY に括弧つき IPv6 があっても httpx が環境変数を読まないので壊れない
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18888")
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1,[::1]")
    f = JraFetcher(tmp_path / "c.sqlite")
    try:
        assert f._client._trust_env is False
        assert isinstance(f._client._transport, CurlTransport)
        # 環境変数のプロキシ用の別経路（mount）ができていない＝すべて curl を通る
        assert f._client._mounts == {}
    finally:
        f.close()


def test_fetcher_uses_curl_and_decodes(tmp_path):
    fake = FakeCurl()
    f = JraFetcher(tmp_path / "c.sqlite", transport=CurlTransport(runner=fake), sleep=lambda s: None)
    try:
        assert f.get("/JRADB/accessD.html", "pw01dli00/F3", ttl=600) == "<html><title>出馬表</title></html>"
        assert f.get("/JRADB/accessD.html", "pw01dli00/F3", ttl=600)  # キャッシュ
        assert len(fake.calls) == 1
    finally:
        f.close()
