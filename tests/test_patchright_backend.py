import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import mwclient
import pytest
import requests

from wikiteam3.dumpgenerator.cli import get_parameters
from wikiteam3.dumpgenerator.config import Config
from wikiteam3.dumpgenerator.dump.generator import DumpGenerator
from wikiteam3.utils.monkey_patch import SessionMonkeyPatch
from wikiteam3.utils.wiki_avoid import avoid_robots_disallow


REDIRECT = {"fromid": 1, "title": "Targeté"}
ARCHIVE = b"\x28\xb5\x2f\xfd\x00\xff"


@pytest.fixture
def wiki_url():
    class Wiki(BaseHTTPRequestHandler):
        retry_count = 0

        def do_GET(self):
            url = urlsplit(self.path)
            if url.path == "/":
                origin = f"http://{self.headers['Host']}"
                script = (
                    'document.head.innerHTML = \'<meta name="generator" content="MediaWiki 1.43.0">'
                    f'<link rel="EditURI" type="application/rsd+xml" href="{origin}/w/api.php?action=rsd">\''
                )
                self.send_body(f"<script>{script}</script>".encode(), "text/html", **{"Set-Cookie": "wiki=1; Path=/"})
            elif url.path == "/static":
                origin = f"http://{self.headers['Host']}"
                body = (
                    '<meta name="generator" content="MediaWiki 1.43.0">'
                    f'<link rel="EditURI" type="application/rsd+xml" href="{origin}/static/api.php?action=rsd">'
                ).encode()
                self.send_body(body, "text/html")
            elif url.path == "/static/api.php":
                self.api(parse_qs(url.query), require_cookie=False)
            elif url.path == "/w/api.php":
                self.api(parse_qs(url.query), require_cookie=True)
            elif url.path in ("/w/index.php", "/static/index.php"):
                self.index()
            elif url.path == "/robots.txt":
                self.send_body(b"User-agent: *\nAllow: /\n", "text/plain")
            elif url.path == "/archive.zst":
                self.send_body(ARCHIVE, "application/zstd")
            elif url.path == "/redirect":
                self.send_body(b"", "text/plain", 302, Location="/archive.zst")
            elif url.path == "/busy":
                self.send_body(b"", "text/plain", 503, **{"Retry-After": "0"})
            elif url.path == "/retry":
                Wiki.retry_count += 1
                if Wiki.retry_count == 1:
                    self.send_body(b"", "text/plain", 503, **{"Retry-After": "0"})
                else:
                    self.send_body(b"retried", "text/plain")
            elif url.path == "/blocked":
                self.send_body(b"<title>Just a moment...</title>", "text/html", 403)
            elif url.path == "/interstitial":
                body = (
                    b"<script>setTimeout(() => history.replaceState(null, '', '?pending'), 250);"
                    b"setTimeout(() => location.replace('/'), 500)</script>"
                )
                self.send_body(body, "text/html", 403, **{"cf-mitigated": "challenge"})
            else:
                self.send_body(b"", "text/plain", 404)

        def do_POST(self):
            if self.path.startswith("/w/api.php"):
                params = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode())
                self.api(params, require_cookie=True)
            elif self.path.startswith("/static/api.php"):
                params = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode())
                self.api(params, require_cookie=False)
            elif self.path in ("/blocked", "/static"):
                self.do_GET()
            else:
                self.index()

        def index(self):
            self.send_body(b'<meta name="generator" content="MediaWiki 1.43.0">', "text/html")

        def api(self, params, *, require_cookie: bool):
            if require_cookie and self.headers.get("Cookie") != "wiki=1":
                self.send_body(b"", "text/plain", 403)
                return
            base = f"http://{self.headers['Host']}"
            script = "/w/index.php" if require_cookie else "/static/index.php"
            query = {
                "general": {"generator": "MediaWiki 1.43.0", "server": base, "script": script},
                "namespaces": {"0": {"id": 0, "*": ""}},
                "userinfo": {"name": "Test user"},
                "allredirects": [REDIRECT],
            }
            data = {"query": query, "params": params}
            body = json.dumps(data, ensure_ascii=False).encode("utf-8-sig")
            self.send_body(body, "application/json")

        def send_body(self, body, content_type, code=200, **headers):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Wiki) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join()


def test_default_cli_uses_requests_session(wiki_url, tmp_path):
    dump = tmp_path / "dump"
    config, other = get_parameters([
        f"{wiki_url}/static", "--redirects", "--force", "--retries", "0", "--delay", "0", "--path", str(dump),
    ])
    try:
        assert type(other.session) is requests.Session
        assert not getattr(other.session, "is_patchright", False)
        assert config.api == f"{wiki_url}/static/api.php"
    finally:
        other.session.close()


def test_patchright_flag_reports_install_hint_when_missing(capsys):
    with patch(
        "wikiteam3.utils.patchright_session._load_patchright",
        side_effect=ImportError("Patchright backend requires the optional 'patchright' dependency"),
    ):
        with pytest.raises(SystemExit) as error:
            get_parameters(["https://example.org", "--patchright", "--xml"])

    assert error.value.code == 1
    assert "optional 'patchright' dependency" in capsys.readouterr().err


def test_avoid_robots_uses_patchright_session():
    config = Config(api="http://example.com/w/api.php")
    session = MagicMock()
    session.is_patchright = True
    response = MagicMock(status_code=200, text="User-agent: *\nAllow: /")
    session.get_no_retry.return_value = response
    other = MagicMock(session=session)

    with patch("wikiteam3.utils.wiki_avoid.requests.get") as mock_requests_get:
        avoid_robots_disallow(config, other)

    session.get_no_retry.assert_called_once_with("http://example.com/robots.txt")
    mock_requests_get.assert_not_called()


def test_patchright_cli_discovers_wiki_and_reuses_browser_cookies(wiki_url, tmp_path):
    pytest.importorskip("patchright")
    dump = tmp_path / "dump"
    DumpGenerator([
        f"{wiki_url}/interstitial",
        "--patchright",
        "--redirects",
        "--force",
        "--retries",
        "0",
        "--delay",
        "0",
        "--path",
        str(dump),
    ])

    [redirects] = dump.glob("*-redirects.jsonl")
    assert json.loads(redirects.read_text(encoding="utf-8")) == REDIRECT
    assert (dump / "all_dumped.mark").exists()


def test_patchright_cli_reports_http_forbidden_on_discovery(wiki_url, tmp_path, capsys):
    pytest.importorskip("patchright")
    url = f"{wiki_url}/blocked"
    dump = tmp_path / "dump"
    with pytest.raises(SystemExit) as error:
        DumpGenerator([url, "--patchright", "--redirects", "--force", "--path", str(dump)])

    assert error.value.code == 1
    assert "403" in capsys.readouterr().err
    assert not dump.exists()


def test_patchright_session_mwclient_redirects_retries_and_single_tab(wiki_url):
    pytest.importorskip("patchright")
    from wikiteam3.utils.patchright_session import PatchrightSession

    with PatchrightSession(retries=1) as session:
        assert session.render_html(wiki_url) is not None
        [tab] = session._browser_ctx.pages

        site = mwclient.Site(urlsplit(wiki_url).netloc, "/w/", scheme="http", pool=session)
        result = site.api("query", http_method="POST", titles="Café")
        assert result["params"]["titles"] == ["Café"]

        monkey = SessionMonkeyPatch(session=session, hard_retries=0)
        monkey.hijack()
        try:
            assert session.get(wiki_url + "/redirect", allow_redirects=False).status_code == 302
            streamed = session.get(wiki_url + "/redirect", stream=True)
            assert streamed.content == ARCHIVE
            assert streamed.raw.read() == ARCHIVE
            assert session.get(wiki_url + "/retry").text == "retried"
            with pytest.raises(requests.exceptions.RetryError) as error:
                session.get(wiki_url + "/busy")
            assert error.value.response.status_code == 503
            assert session.get_no_retry(wiki_url + "/busy").status_code == 503
        finally:
            monkey.release()

        assert session._browser_ctx.pages == [tab]
