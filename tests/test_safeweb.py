"""The client for users other than the owner: public addresses only, and never for long. Real sockets on this
machine: 127.0.0.2 plays the internet, 127.0.0.1 the home network."""
import gzip
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from newsnest import safeweb
from newsnest.config import Source
from newsnest.fetchers.base import FetchContext, FetchFailed, get_page, make_client
from newsnest.safeweb import SafeClient, is_public
from newsnest.users import User, acting_as

ANA = User("ana1")


@pytest.mark.parametrize("address, public", [
    ("93.184.215.14", True), ("2606:4700::1111", True), ("127.0.0.1", False), ("10.0.0.5", False), ("192.168.1.1", False),
    ("169.254.169.254", False), ("100.64.0.1", False), ("0.0.0.0", False), ("224.0.0.1", False), ("::1", False),
    ("fd00::1", False), ("fe80::1%eth0", False), ("::ffff:192.168.1.1", False), ("64:ff9b::c0a8:101", False),
    ("64:ff9b:1::c0a8:101", False), ("2002:c0a8:101::1", False)])
def test_what_counts_as_public(address, public):
    assert is_public(address) is public


class Site(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.split("?")[0]
        send = getattr(self, "at_" + path.strip("/").replace("-", "_"), None)
        try:
            send() if send else self.page(b"<html><title>Hello</title></html>")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def page(self, body, status=200, **headers):
        self.send_response(status)
        headers.setdefault("content_type", "text/html")
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        self.wfile.write(body)

    def at_to_home(self):
        self.page(b"", 302, location=f"http://home.example:{self.server.home}/")

    def at_big(self):
        self.page(b"")
        for _ in range(100):
            self.wfile.write(b"x" * 1_000_000)

    def at_bomb(self):
        self.page(gzip.compress(b"x" * 50_000_000), content_encoding="gzip")

    def at_big_redirect(self):
        self.page(gzip.compress(b"x" * 50_000_000), 302, location="/", content_encoding="gzip")

    def at_drip(self):
        self.page(b"")
        self.drip()

    def at_drip_headers(self):
        self.wfile.write(b"HTTP/1.1 200 OK\r\nx-slow: ")
        self.drip()

    def drip(self):
        for _ in range(100):
            self.wfile.write(b"x")
            self.wfile.flush()
            time.sleep(0.1)

    def at_tags(self):
        self.page(b"<p>a" * 60_000, content_type="text/plain")   # whatever it says it is

    def log_message(self, *args):
        pass


@pytest.fixture
def net(monkeypatch):
    """base: a site on "the internet"; home: the port of a home device; hits: connections it got."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    hits, looked = [], []
    home = socket.create_server(("127.0.0.1", 0))

    def listen():
        while True:
            try:
                conn, _ = home.accept()
            except OSError:
                return
            hits.append(1)
            conn.close()
    threading.Thread(target=listen, daemon=True).start()
    site = ThreadingHTTPServer(("127.0.0.2", 0), Site)
    site.daemon_threads = True
    site.home = home.getsockname()[1]
    threading.Thread(target=site.serve_forever, daemon=True).start()

    real_lookup, real_public = socket.getaddrinfo, safeweb.is_public

    def lookup(host, port, *args, **kwargs):
        host = host.decode() if isinstance(host, bytes) else host
        if host == "flip.example":   # the internet when asked first, home from then on
            looked.append(1)
            host = "127.0.0.2" if len(looked) == 1 else "127.0.0.1"
        return real_lookup({"site.example": "127.0.0.2", "home.example": "127.0.0.1"}.get(host, host), port, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(safeweb, "is_public", lambda a: a == "127.0.0.2" or real_public(a))

    class Net:
        base = f"http://site.example:{site.server_port}"
        home_port = site.home
        connections = hits
        lookups = looked
    yield Net
    site.shutdown()
    site.server_close()
    home.close()


def test_a_public_page_works_and_home_is_never_reached(net):
    with SafeClient(follow_redirects=True) as c:
        assert "Hello" in c.get(net.base + "/").text
        assert c.get(net.base + "/").status_code == 200   # the same connection again
        for url in (f"http://home.example:{net.home_port}/", f"http://127.0.0.1:{net.home_port}/", net.base + "/to-home"):
            with pytest.raises(httpx.ConnectError, match="not on the public internet"):
                c.get(url)
        with pytest.raises(httpx.ConnectError, match="doesn't exist"):
            c.get("http://nothing.invalid/")
    assert not net.connections


def test_a_name_that_changes_its_address_after_a_check_is_refused(net):
    assert safeweb.resolves_public("flip.example", net.home_port)
    with SafeClient() as c, pytest.raises(httpx.ConnectError, match="not on the public internet"):
        c.get(f"http://flip.example:{net.home_port}/")
    assert len(net.lookups) == 2 and not net.connections


@pytest.mark.parametrize("path", ["/drip", "/drip-headers"])
def test_a_page_that_never_ends_is_stopped(net, monkeypatch, path):
    monkeypatch.setattr(safeweb, "TOTAL_SECONDS", 0.6)
    start = time.monotonic()
    with SafeClient(timeout=5) as c, pytest.raises(httpx.ReadTimeout):
        c.get(net.base + path)
    assert time.monotonic() - start < 2


def test_size_limits(net):
    with SafeClient(follow_redirects=True) as c:
        for path in ("/big", "/bomb"):
            with pytest.raises(safeweb.TooLarge):
                c.get(net.base + path)
        assert "Hello" in c.get(net.base + "/big-redirect").text   # what came with the redirect isn't read


def test_behind_an_outgoing_proxy_names_are_still_checked(net, monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", net.base.replace("site.example", "127.0.0.2"))
    with SafeClient() as c:
        assert "Hello" in c.get("http://site.example/").text   # answered by the proxy: nothing listens on port 80
        with pytest.raises(httpx.ConnectError, match="not on the public internet"):
            c.get(f"http://home.example:{net.home_port}/")
    assert not net.connections


def test_an_unknown_kind_of_connection_is_refused():
    with pytest.raises(RuntimeError):
        SafeClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))


def test_the_owner_keeps_todays_client(net, cfg):
    assert type(make_client(cfg)) is httpx.Client
    with acting_as(ANA):
        assert type(make_client(cfg)) is SafeClient


def test_everything_a_user_can_start_stays_out_of_the_home_network(net, conn, cfg, monkeypatch):
    from newsnest import discovery, icons
    from newsnest.feedfinder import FinderError, capped_get, finder_client
    from newsnest.fetchers import build_registry
    from newsnest.fetchers.base import run_fetch
    from newsnest.missed import handle_missed
    from newsnest.models import FeedMeta
    from newsnest.summaries import extract_article
    monkeypatch.setattr(discovery, "HOST_SPACING", 0)
    with acting_as(ANA):
        for home in (f"http://home.example:{net.home_port}/", net.base + "/to-home"):
            net.lookups.clear()
            with make_client(cfg) as client:
                ctx = FetchContext(cfg, client)
                feed = run_fetch(build_registry()["rss"], Source("x", "rss", "world", "X", home), ctx)
                assert "public internet" in feed.error
                assert "public internet" in extract_article(ctx, home).error
                assert icons.discover(client, FeedMeta(home, [home]), home) is None
        # Ana has no database in this test: these two use the test's own
        monkeypatch.setattr(discovery, "session", _the_same(conn))
        handle_missed(conn, cfg, f"http://home.example:{net.home_port}/", None)
        assert "public internet" in conn.execute("SELECT error FROM misses").fetchone()[0]
        discovery.add_candidates(conn, cfg, [discovery.OpmlFeed(f"https://home.example:{net.home_port}/f", "F", "world")], "x")
        assert discovery.check_pending(cfg)["rejected"] == 1
        with finder_client(cfg) as client:
            for host in ("home.example", "flip.example"):
                net.lookups.clear()
                with pytest.raises(FinderError):
                    capped_get(client, f"https://{host}:{net.home_port}/")
    assert not net.connections


def _the_same(conn):
    from contextlib import contextmanager

    @contextmanager
    def session():
        yield conn
    return session


def test_a_page_that_takes_minutes_to_read_is_left_out(net, cfg):
    with acting_as(ANA), make_client(cfg) as client:
        with pytest.raises(FetchFailed, match="too complicated"):
            get_page(FetchContext(cfg, client), net.base + "/tags")
    with make_client(cfg) as client:
        assert get_page(FetchContext(cfg, client), net.base + "/tags")   # the owner's pages as before


def test_no_other_web_client_in_the_app():
    """A new way out must go through fetchers.base.web_client, or home devices are open to every user."""
    allowed = {"safeweb.py": 0, "fetchers/base.py": 1, "catalog.py": 1}   # catalog: the check run while curating
    root = Path(safeweb.__file__).parent
    ways = re.compile(r"httpx\.(?:Client|AsyncClient|get|post|stream|request)\(|urllib\.request|import requests|fetch_url\(|urlopen\(")
    found = {}
    for file in root.rglob("*.py"):
        if n := len(ways.findall(file.read_text(encoding="utf-8"))):
            found[str(file.relative_to(root))] = n
    assert found == {k: v for k, v in allowed.items() if v}
