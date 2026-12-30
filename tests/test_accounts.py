"""Users other than the owner: logging in, their own files, their own AI key, and what only the owner may do."""
import hashlib
import json
import re
import shutil
import sqlite3
import stat
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from newsnest import accounts, ai, users
from newsnest.bootstrap import config_dir, data_dir
from newsnest.config import load_config
from newsnest.db import MIGRATIONS, get_meta, iso, session, set_meta, utcnow
from newsnest.users import OWNER, acting_as

pytestmark = pytest.mark.auth
PW = {"Ana": "ana-password", "Ben": "ben-password"}


@pytest.fixture
def app(env, conn, monkeypatch):
    monkeypatch.setenv("NEWSNEST_SCHEDULER", "off")
    monkeypatch.setenv("NEWSNEST_PASSWORD", "owner-password")
    monkeypatch.setattr(accounts, "_N", 2 ** 4)   # quick hashes; the real setting has its own test

    async def no_wait(seconds):
        pass
    from newsnest import web
    monkeypatch.setattr(web, "asyncio", SimpleNamespace(sleep=no_wait, to_thread=web.asyncio.to_thread))
    return web.app


@pytest.fixture
def two(app):
    return {name: accounts.add_user(name, password) for name, password in PW.items()}


@pytest.fixture
def visit(app):
    """visit("Ana") is a browser with Ana logged in; visit() has the owner."""
    opened = []

    def browser(name="", password=None):
        c = TestClient(app)
        c.__enter__()
        opened.append(c)
        r = c.post("/login", data={"name": name or "admin", "password": password or PW.get(name, "owner-password")}, follow_redirects=False)
        assert r.status_code == 303, r.text
        return c
    yield browser
    for c in opened:
        c.__exit__(None, None, None)


# ---------- no users: as before ----------

def test_without_users_nothing_shows(app, env):
    with TestClient(app) as c:
        page = c.get("/login").text
        assert 'name="name"' not in page and "<script" not in page
        # a name nobody asked for (a password manager filling one in) doesn't get in the way
        r = c.post("/login", data={"password": "owner-password", "name": "me"}, follow_redirects=False)
        assert r.status_code == 303 and "newsnest_user" not in r.headers["set-cookie"]
        assert "data-user" not in c.get("/").text
    assert not (env.data / "accounts.db").exists()


# ---------- logging in ----------

def test_logging_in_and_out(two, visit, app):
    ana, owner = visit("Ana"), visit()
    assert f'data-user="{two["Ana"].id}"' in ana.get("/").text and "data-user" not in owner.get("/").text
    assert ana.cookies["newsnest_user"] == two["Ana"].id and owner.cookies["newsnest_user"] == "owner"
    visit("  ANA ", "ana-password")   # as people type it
    with TestClient(app) as c:
        page = c.get("/login").text
        assert 'name="name"' in page and "newsnest-pages" in page
        wrong = [c.post("/login", data={"name": n, "password": p}) for n, p in
                 (("Ana", "no"), ("Nobody", "no"), ("Ana", "ben-password"), ("Ana", "owner-password"), ("Ben", ""), ("admin", "ana-password"))]
        assert {r.status_code for r in wrong} == {401}
        assert all("Wrong name or password." in r.text for r in wrong)
        assert c.get("/", follow_redirects=False).status_code == 303
        assert "<b>" not in c.post("/login", data={"name": "<b>x", "password": "no"}).text
    token = ana.cookies["newsnest_session"]
    ana.get("/logout")
    ana.cookies.set("newsnest_session", token)   # the cookie is worth nothing any more
    assert ana.get("/", follow_redirects=False).status_code == 303
    assert owner.get("/").status_code == 200


def test_the_owner_is_admin_once_there_are_others(app, visit):
    with TestClient(app) as c:   # alone: the password is enough
        assert c.post("/login", data={"password": "owner-password"}, follow_redirects=False).status_code == 303
        accounts.add_user("Ana", "ana-password")
        assert c.get("/").status_code == 200   # stays logged in
        assert "strong>admin<" in c.get("/settings/users").text
    with TestClient(app) as c:
        for name in ("", "  "):
            r = c.post("/login", data={"name": name, "password": "owner-password"})
            assert r.status_code == 401 and "Type your name" in r.text
        assert 'value="admin"' in c.post("/login", data={"name": "admin", "password": "no"}).text
        assert c.post("/login", data={"name": " Admin ", "password": "owner-password"}, follow_redirects=False).status_code == 303
        assert "sources" in c.get("/health").json()
    for taken in ("admin", " ADMIN "):
        with pytest.raises(accounts.AccountError, match="your own name"):
            accounts.add_user(taken, "x" * 9)


def test_login_clears_the_last_persons_cookies(two, app):
    with TestClient(app) as c:
        c.post("/login", data={"name": "admin", "password": "owner-password"})
        c.get("/?f=tech")
        assert "newsnest_filter" in c.cookies
        c.post("/login", data={"name": "Ana", "password": "ana-password"}, follow_redirects=False)
        assert "newsnest_filter" not in c.cookies and "newsnest_feed" not in c.cookies


def test_the_next_person_starts_on_their_first_page(two, app):
    with TestClient(app) as c:
        def log_in(name, password):
            return c.post("/login", data={"name": name, "password": password, "next": "/settings/feeds"},
                          follow_redirects=False).headers["location"]
        assert log_in("admin", "owner-password") == "/"   # nobody known on this device yet
        c.get("/logout")
        assert log_in("admin", "owner-password") == "/settings/feeds"   # the same person goes on
        c.get("/logout")
        assert log_in("Ana", "ana-password") == "/"


def test_too_many_tries_pause_that_name_there_and_nobody_else(two, monkeypatch):
    for _ in range(accounts.TRIES):
        assert accounts.log_in("Ana", "no", "1.1.1.1") is None
    with pytest.raises(accounts.Busy):
        accounts.log_in("Ana", "ana-password", "1.1.1.1")
    assert accounts.log_in("Ana", "ana-password", "2.2.2.2") and accounts.log_in("Ben", "ben-password", "1.1.1.1")
    monkeypatch.setattr(accounts, "PAUSE_SECONDS", 0)
    assert accounts.log_in("Ana", "ana-password", "1.1.1.1")   # the wait is over


def test_many_tries_at_once_count_and_do_not_pile_up(two, monkeypatch):
    working, most = [], []
    real = hashlib.scrypt

    def scrypt(*a, **k):
        working.append(1)
        most.append(len(working))
        time.sleep(0.02)
        working.pop()
        return real(*a, **k)
    monkeypatch.setattr(accounts.hashlib, "scrypt", scrypt)
    out = []

    def attempt():
        try:
            out.append(accounts.log_in("Ana", "no", "1.1.1.1"))
        except accounts.Busy:
            out.append("busy")
    threads = [threading.Thread(target=attempt) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert out.count(None) <= accounts.TRIES and out.count("busy") >= 15 and max(most) == 1


def test_the_real_password_setting_works():
    stored = accounts._hash_password("šifra žaba")
    assert accounts._password_matches("šifra žaba", stored) and not accounts._password_matches("x", stored)
    assert (accounts._N, accounts._R, accounts._P) == (32768, 8, 3)


def test_nothing_in_the_file_logs_anyone_in(two, visit, env):
    ana = visit("Ana")
    raw = (env.data / "accounts.db").read_bytes()
    assert ana.cookies["newsnest_session"].encode() not in raw and b"ana-password" not in raw
    assert stat.S_IMODE((env.data / "accounts.db").stat().st_mode) == 0o600


def test_a_broken_accounts_file_stops_the_others_only(two, visit, env, app, monkeypatch):
    from newsnest import runner
    monkeypatch.setattr(runner, "fetch_sources", lambda *a, **k: {})
    ana, owner = visit("Ana"), visit()
    good = (env.data / "accounts.db").read_bytes()
    newer = sqlite3.connect(env.data / "accounts.db")
    newer.execute("PRAGMA user_version = 99")
    newer.close()
    for content in ((env.data / "accounts.db").read_bytes(), b"not a database, really" * 200):
        (env.data / "accounts.db").write_bytes(content)
        assert ana.get("/").status_code == 503 and ana.post("/api/read", data={"ids": "1"}).status_code == 503
        for page in ("/", "/settings", "/settings/users", "/settings/app"):
            assert owner.get(page).status_code == 200, page
        with TestClient(app) as c:
            assert c.post("/login", data={"name": "admin", "password": "owner-password"}, follow_redirects=False).status_code == 303
            assert c.post("/login", data={"name": "Ana", "password": "ana-password"}).status_code == 503
        assert "error" not in runner.owner_tick()
        runner.others_tick()   # says so in the log and goes on
    (env.data / "accounts.db").write_bytes(good)
    assert ana.get("/").status_code == 200


def test_a_broken_database_locks_out_its_user_only(two, visit, monkeypatch):
    with acting_as(two["Ana"]):
        (data_dir() / "newsnest.db").write_bytes(b"not a database, really" * 200)
        for left in data_dir().glob("*-*"):
            left.unlink()
    accounts._prepared.clear()   # as after a restart
    ana, ben, owner = visit("Ana"), visit("Ben"), visit()
    assert ana.get("/").status_code == 503 and "be opened" in ana.get("/").text
    assert "<style>" in ana.get("/").text and "{" + "{" not in ana.get("/").text and "/logout" in ana.get("/").text
    assert ben.get("/").status_code == 200 and owner.get("/").status_code == 200


def test_an_older_database_is_updated_when_first_needed(two, visit):
    with acting_as(two["Ana"]), session() as conn:
        conn.execute("ALTER TABLE feedback DROP COLUMN prev_weight")
        conn.execute("UPDATE schema_version SET version = ?", (len(MIGRATIONS) - 1,))
    accounts._prepared.clear()
    assert visit("Ana").get("/").status_code == 200
    with acting_as(two["Ana"]), session() as conn:
        assert conn.execute("SELECT version FROM schema_version").fetchone()[0] == len(MIGRATIONS)
        assert len(list((data_dir() / "backups").glob("*.db"))) == 1


def test_an_empty_accounts_file_does_not_stay(app, visit, monkeypatch, env):
    """Nobody was added after all, or everyone was removed: as before the first user."""
    def full():
        raise accounts.NotReady("disk full")
    with monkeypatch.context() as m:
        m.setattr(accounts, "prepare", full)
        with pytest.raises(accounts.AccountError, match="disk full"):
            accounts.add_user("Ana", "ana-password")
    assert not accounts.in_use() and not list((env.config / "users").iterdir())
    ana, ben = accounts.add_user("Ana", "ana-password"), accounts.add_user("Ben", "ben-password")
    accounts.remove_user(ana)
    assert accounts.in_use()
    accounts.remove_user(ben)
    assert not accounts.in_use()
    with TestClient(app) as c:
        assert 'name="name"' not in c.get("/login").text


def test_names_and_passwords_match_however_a_device_writes_them(app):
    import unicodedata
    accounts.add_user("Žiga", "šifra-šifra")
    apart = [unicodedata.normalize("NFD", s) for s in ("Žiga", "šifra-šifra")]
    assert accounts.log_in(*apart, "x") and accounts.log_in("ŽIGA", "šifra-šifra", "y")
    with pytest.raises(accounts.AccountError, match="already"):
        accounts.add_user(apart[0], "x" * 9)
    accounts.add_user("ß" * 40, "long-password")   # longer once compared: "ss"
    assert accounts.log_in("ß" * 40, "long-password", "x")


def test_a_leftover_cookie_of_someone_else_is_put_right(two, visit):
    """After a while on an older release, which doesn't know that cookie. The page would reload over and over."""
    owner = visit()
    owner.cookies.delete("newsnest_user")
    owner.cookies.set("newsnest_user", two["Ana"].id)
    assert "newsnest_user=owner" in owner.get("/settings").headers["set-cookie"]
    ana = visit("Ana")
    assert "newsnest_user" not in ana.get("/settings").headers.get("set-cookie", "")


def test_old_logins_are_cleared_away(two):
    with accounts._open() as conn:
        conn.execute("INSERT INTO sessions VALUES ('old', '2020-01-01T00:00:00+00:00', ?)", (two["Ana"].id,))
    accounts.log_in("Ana", "ana-password", "x")
    with accounts._open() as conn:
        assert [r[0] for r in conn.execute("SELECT token FROM sessions WHERE token = 'old'")] == []


# ---------- who may do what ----------

PUBLIC = {"/login", "/logout", "/manifest.webmanifest", "/sw.js", "/offline", "/health", "/static"}
OWNERS = {"/settings/users", "/settings/users/{user_id}", "/settings/users/{rest:path}", "/docs", "/docs/oauth2-redirect",
          "/redoc", "/openapi.json"}
# These read and change only the files of whoever asks
EVERYONES = {
    "/", "/icon/{source_id}", "/feed/more", "/swipe", "/read", "/saved", "/search", "/day/{day}", "/more", "/archive", "/go/{item_id}",
    "/api/items/{item_id}/rate", "/api/items/{item_id}/summarize", "/api/items/{item_id}/expanded", "/api/read", "/api/saved",
    "/api/seen", "/api/attention", "/api/feedback", "/api/weights/reset", "/api/run", "/status", "/calibration", "/missed",
    "/profile", "/profile/level", "/profile/interest/add", "/profile/interest/edit", "/profile/interest/remove", "/profile/reading",
    "/profile/save/{name}", "/profile/draft", "/profile/proposals/{pid}", "/profile/proposals/{pid}/apply",
    "/profile/proposals/{pid}/reject", "/settings", "/settings/backup/database", "/settings/account/password",
    "/settings/account/logout", "/settings/ai", "/settings/ai/{action}", "/settings/discover/catalog",
    "/settings/discover/catalog/icons", "/settings/feeds/{key}", "/settings/feeds/{key}/{feed_id}", "/settings/feed_check",
    "/settings/{page}", "/settings/feed_find", "/settings/pack/lifestyle", "/settings/pack/local/{code}", "/settings/{action}",
    "/discovery/catalog", "/discovery/import", "/discovery/{source_id}/section", "/discovery/{source_id}/{action}"}


def test_every_route_has_been_thought_about(app):
    """A new route fails here until it is in one of the three lists. The server's own things are the owner's:
    those also go into web.OWNER_PATHS."""
    from newsnest.web import PUBLIC_PATHS, owner_only
    assert {r.path for r in app.routes} == PUBLIC | OWNERS | EVERYONES
    assert PUBLIC_PATHS | {"/static"} == PUBLIC
    assert all(owner_only(p) for p in OWNERS) and not any(owner_only(p) for p in EVERYONES)


def test_the_owners_pages_are_closed_to_others(two, visit, app):
    ana, owner = visit("Ana"), visit()
    ben = two["Ben"].id
    for path in ("/settings/users", f"/settings/users/{ben}", "/docs", "/redoc", "/openapi.json"):
        away = ana.get(path, follow_redirects=False)   # not a word about what is there
        assert away.status_code == 303 and away.headers["location"] == "/", path
        assert ana.get(path, headers={"accept": "application/json"}).status_code == 404, path
        assert owner.get(path).status_code == 200, path
    for path in ("add", f"{ben}/password", f"{ben}/remove", f"{ben}/logout"):
        assert ana.post(f"/settings/users/{path}", data={"name": "Ben", "password": "x" * 9}).status_code == 404
    assert "/settings/users" not in ana.get("/settings").text and "/settings/users" in owner.get("/settings").text
    assert "/settings/ai" in ana.get("/settings").text and "/settings/ai" not in owner.get("/settings").text
    for path in ("/settings/ai/key", "/settings/account/password", "/settings/account/logout"):
        assert owner.post(path).status_code == 404
    assert ana.get("/health").json().keys() == {"status"} and "sources" in owner.get("/health").json()
    with TestClient(app) as c:
        assert c.get("/settings/users", follow_redirects=False).status_code == 303
        assert c.post("/settings/users/add", data={"name": "Eve", "password": "x" * 9}).status_code == 401


# ---------- the owner's page ----------

def test_adding_changing_and_removing_users(app, visit, env):
    owner = visit()
    add = {"name": " Ana  Marija ", "password": "first-password"}
    assert "saved=user_add" in owner.post("/settings/users/add", data=add, follow_redirects=False).headers["location"]
    ana = accounts.everyone()[0]
    assert ana.name == "Ana Marija" and (env.config / "users" / ana.id / "config.yaml").exists()
    for bad, why in (({"name": "ana marija", "password": "x" * 9}, "already"), ({"name": "", "password": "x" * 9}, "name"),
                     ({"name": "Eve", "password": "short"}, "8 characters"), ({"name": "a\u202eb", "password": "x" * 9}, "name")):
        assert why in owner.post("/settings/users/add", data=bad).text, bad
    assert len(list((env.config / "users").iterdir())) == 1   # a refused one leaves nothing behind

    phone = visit("Ana Marija", "first-password")
    page = owner.get("/settings/users").text
    assert "Ana Marija" in page and "Not logged in yet" in page and f'href="/settings/users/{ana.id}"' in page
    assert "Remove" not in page and page.index("Add a user") < page.index("Everyone · 2")   # those are on Ana's page
    phone.get("/")
    assert "Last here just now" in owner.get("/settings/users").text
    base = f"/settings/users/{ana.id}"
    page = owner.get(base).text
    assert all(t in page for t in ("just now", f"users/{ana.id}", "Set a new password", "Log out everywhere", "Remove Ana Marija"))
    assert owner.post(base + "/password", data={"password": "short"}).url.path == base   # a mistake stays on the page
    assert owner.post("/settings/users/add", data={"name": "Eve", "password": "short"}).text.count('value="Eve"') == 1
    owner.post(base + "/logout")
    assert phone.get("/", follow_redirects=False).status_code == 303
    phone = visit("Ana Marija", "first-password")
    owner.post(base + "/password", data={"password": "second-password"})
    assert phone.get("/", follow_redirects=False).status_code == 303
    phone = visit("Ana Marija", "second-password")

    assert "isn&#39;t Ana Marija" in owner.post(base + "/remove", data={"name": "Ana"}).text and accounts.everyone()
    assert owner.post(base + "/remove", data={"name": "ana marija"}).url.path == "/settings/users"
    assert owner.get(base).url.path == "/settings/users"
    assert accounts.everyone() == [] and phone.get("/", follow_redirects=False).status_code == 303
    assert not list((env.config / "users").iterdir()) and not list((env.data / "users").iterdir())
    assert (env.config / "config.yaml").exists() and (env.data / "newsnest.db").exists()
    assert owner.post(base + "/remove", data={"name": "ana marija"}).status_code == 404
    assert owner.post("/settings/users/owner/remove", data={"name": "owner"}).status_code == 404


def test_changing_your_own_password(two, visit):
    phone, laptop = visit("Ana"), visit("Ana")
    change = "/settings/account/password"
    assert "current password is wrong" in phone.post(change, data={"current": "no", "password": "new-password"}).text
    assert "8 characters" in phone.post(change, data={"current": "ana-password", "password": "short"}).text
    phone.post(change, data={"current": "ana-password", "password": "new-password"})
    assert phone.get("/", follow_redirects=False).status_code == 200
    assert laptop.get("/", follow_redirects=False).status_code == 303
    laptop = visit("Ana", "new-password")
    phone.post("/settings/account/logout")
    assert laptop.get("/", follow_redirects=False).status_code == 303


# ---------- nobody sees or changes anyone else's ----------

def fill(user, mark):
    """News, a rating, interests, a feed and a source on trial that all carry the mark."""
    with acting_as(user), session() as conn:
        now = iso(utcnow())
        for i in range(1, 6):
            conn.execute("INSERT INTO stories (id, category, first_seen, last_seen) VALUES (?, 'world', ?, ?)", (i, now, now))
            conn.execute(
                """INSERT INTO items (source_id, category, url, url_norm, title, snippet, publisher, published, fetched_at, story_id,
                       score_status, topic, importance, personal, reason, ai_category, saved_at, read_at, last_read_at, rating, rated_at, event)
                   VALUES ('own', 'world', ?, ?, ?, ?, ?, ?, ?, ?, 'scored', 8, 8, 8, ?, 'World', ?, ?, ?, 1, ?, ?)""",
                (f"https://{mark}.example/{i}", f"{mark}{i}", f"{mark} headline {i}", f"{mark} text", f"{mark} paper", now, now, i,
                 f"{mark} reason", now, now if i > 3 else None, now if i > 3 else None, now, f"{mark}-event-{i}"))
        conn.execute("INSERT INTO candidates (source_id, url, title, category, status, added_at) VALUES ('disc-t', ?, ?, 'world', "
                     "'candidate', ?)", (f"https://{mark}.example/trial", f"{mark} trial", now))
        conn.execute("INSERT INTO misses (at, url, title) VALUES (?, ?, ?)", (now, f"https://{mark}.example/m", f"{mark} miss"))
        conn.execute("INSERT INTO proposals (created_at, kind, status, current_text, proposed_text, rationale) "
                     "VALUES (?, 'weekly', 'pending', '', ?, ?)", (now, f"{mark} proposal", f"{mark} why"))
        set_meta(conn, "last_tick", now)
        (config_dir() / "interests.md").write_text(f"## Want\n- {mark} interest\n", encoding="utf-8")
        path = config_dir() / "config.yaml"
        path.write_text(re.sub(r"(?m)^feeds:\n", f"feeds:\n  - {{id: own, name: {mark} feed, url: 'https://{mark}.example/f', "
                               "category: world}\n", path.read_text(encoding="utf-8")), encoding="utf-8")
        assert not load_config(config_dir()).errors


def everything_of(user):
    """What is stored for someone, to compare before and after."""
    with acting_as(user), session() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY 1")]
        return {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t}")] for t in tables}, \
            {p.name: p.read_bytes() for p in config_dir().iterdir() if p.is_file()}


MARKS = {"owner": "zebra", "Ana": "quokka", "Ben": "walrus"}


@pytest.fixture
def filled(two):
    people = {"owner": OWNER, **two}
    for name, user in people.items():
        fill(user, MARKS[name])
    return people


def test_no_page_shows_anyone_elses_news(filled, visit, env, monkeypatch):
    from newsnest import catalog
    monkeypatch.setattr(catalog, "start_icon_thread", lambda cfg: None)   # it would outlive this test
    for name in filled:
        c = visit("" if name == "owner" else name)
        todo, seen, own = ["/", "/swipe", "/read", "/archive", "/missed", "/search?q=headline&all=1", "/settings", "/profile",
                           "/profile/reading", "/profile/proposals/1", "/status", "/calibration", "/saved", "/health"], set(), 0
        while todo and len(seen) < 150:
            path = todo.pop()
            if path in seen or path.startswith(("/logout", "/settings/backup")):
                continue
            seen.add(path)
            r = c.get(path, follow_redirects=False)
            assert r.status_code in (200, 302, 303), path
            text = (r.text + r.headers.get("location", "")).lower()
            for other, mark in MARKS.items():
                if other != name:
                    assert mark not in text, (name, path, mark)
            own += MARKS[name] in text
            if "text/html" in r.headers.get("content-type", ""):
                todo += [u.replace("&amp;", "&") for u in re.findall(r'(?:href|data-fragment)="(/[^"#]*)', r.text)
                         if not u.startswith("/static")]
        assert own >= 10 and len(seen) >= 40, (own, len(seen))
        backup = c.get("/settings/backup/database").content
        assert MARKS[name].encode() in backup and not any(m.encode() in backup for n, m in MARKS.items() if n != name)


def test_no_action_changes_anyone_elses_files(filled, visit, monkeypatch):
    from newsnest import catalog, web
    monkeypatch.setattr(web, "start_check_thread", lambda cfg: None)
    monkeypatch.setattr(catalog, "start_icon_thread", lambda cfg: None)
    monkeypatch.setattr("newsnest.runner.fetch_now", lambda i: {"new": 0})
    monkeypatch.setattr("newsnest.runner.tick", lambda force=False: None)
    monkeypatch.setattr(web, "handle_missed", lambda *a: None)
    monkeypatch.setattr(web, "check_key", lambda *a: None)
    before = {n: everything_of(u) for n, u in filled.items()}
    c = visit("Ana")
    actions = {
        "/api/items/1/rate": {"value": -1}, "/api/items/1/expanded": {}, "/api/read": {"ids": "1,2"}, "/api/saved": {"ids": "1", "value": 0},
        "/api/seen": {"ids": "2"}, "/api/attention": {"ms": "1:5000"}, "/api/feedback": {"action": "less_source", "target": "own"},
        "/api/weights/reset": {}, "/api/run": {}, "/api/items/1/summarize": {}, "/missed": {"url": "https://x.example/"},
        "/profile/level": {"line": "quokka interest", "step": 1}, "/profile/interest/add": {"section": "want", "text": "new line"},
        "/profile/interest/edit": {"section": "want", "old": "new line", "new": "newer line"},
        "/profile/interest/remove": {"section": "want", "line": "newer line"}, "/profile/save/seed_examples.md": {"text": "+ x"},
        "/profile/draft": {}, "/profile/proposals/1/apply": {"accept": "0"}, "/profile/proposals/1/reject": {},
        "/settings/feed_check": {"id": "own"}, "/settings/pack/lifestyle": {"interest": "1"}, "/settings/pack/local/si": {},
        "/settings/feed_add": {"name": "N", "url": "https://n.example/f", "category": "world"},
        "/settings/feed_section": {"id": "own", "category": "news"}, "/settings/feed_toggle": {"id": "own"},
        "/settings/feed_favicon": {"id": "own"}, "/settings/feed_cap": {"id": "own", "daily_cap": "5"},
        "/settings/feed_rename": {"id": "own", "name": "Z"}, "/settings/section_add": {"label": "Chess"},
        "/settings/section_edit": {"key": "chess", "label": "Go"}, "/settings/section_move": {"key": "chess", "dir": "up"},
        "/settings/section_remove": {"key": "chess", "move_to": "world"}, "/settings/watch_add": {"name": "W", "keywords": "w"},
        "/settings/watch_remove": {"name": "W"}, "/settings/keywords": {"mute": "a", "must_show": "b"},
        "/settings/repo_add": {"repo": "a/b"}, "/settings/repo_remove": {"repo": "a/b"}, "/settings/threshold": {"min_final": "4"},
        "/settings/calibration_toggle": {}, "/settings/region": {"country": "Slovenia"},
        "/settings/general": {"min_final": "5", "daily_usd": "0.2", "summary_language": "English"},
        "/settings/feed_remove": {"id": "own"}, "/discovery/disc-t/section": {"category": "news"}, "/discovery/disc-t/promote": {},
        "/discovery/catalog": {}, "/settings/ai/key": {"provider": "anthropic", "key": "sk-test-key"},
        "/settings/ai/models": {"model": "claude-sonnet-5-5"}, "/settings/ai/remove": {},
        "/settings/account/password": {"current": "ana-password", "password": "ana-password2"}}
    for path, data in actions.items():
        r = c.post(path, data=data, follow_redirects=False)
        assert r.status_code in (200, 303), (path, r.status_code, r.text[:200])
        if path.startswith("/settings/"):
            assert "error=" not in r.headers.get("location", ""), (path, r.headers["location"])
    after = {n: everything_of(u) for n, u in filled.items()}
    assert after["owner"] == before["owner"] and after["Ben"] == before["Ben"]
    assert after["Ana"][0]["items"] != before["Ana"][0]["items"] and after["Ana"][1] != before["Ana"][1]


# ---------- AI keys ----------

OWNERS_ENV = {"ANTHROPIC_API_KEY": "OWNER", "ANTHROPIC_AUTH_TOKEN": "OWNER", "ANTHROPIC_BASE_URL": "http://OWNER.example",
              "ANTHROPIC_CUSTOM_HEADERS": "x-gateway: OWNER", "OPENAI_API_KEY": "OWNER", "OPENAI_ORG_ID": "OWNER",
              "OPENAI_PROJECT_ID": "OWNER", "OPENAI_BASE_URL": "http://OWNER.example/v1", "OPENAI_ADMIN_KEY": "OWNER",
              "OPENAI_CUSTOM_HEADERS": "Authorization: Bearer OWNER"}


@pytest.mark.parametrize("provider, host", [("anthropic", "api.anthropic.com"), ("openai", "api.openai.com")])
def test_a_users_call_carries_their_key_and_nothing_of_the_owners(two, monkeypatch, provider, host):
    import httpx
    import httpx2
    for k, v in OWNERS_ENV.items():
        monkeypatch.setenv(k, v)
    sent = []

    for lib in (httpx, httpx2):   # the two libraries differ in what they send with
        def answer(self, request, lib=lib, **kwargs):
            sent.append(request)
            return lib.Response(401, json={"error": {"message": "no"}}, request=request)
        monkeypatch.setattr(lib.Client, "send", answer)
    with acting_as(two["Ana"]), session() as conn:
        cfg = load_config(config_dir()).config
        # even if their file says otherwise
        cfg.ai = type(cfg.ai)(provider="openai", base_url="http://192.168.1.5/v1", api_key_env="ANTHROPIC_API_KEY",
                              profile={"provider": "anthropic"})
        with pytest.raises(ai.NoKey):
            ai.AIClient.create(cfg, conn)
        assert sent == []
        accounts.set_ai_key(provider, "ANAS-OWN-KEY")
        client = ai.AIClient.create(cfg, conn)
        for tier in ("main", "profile"):
            with pytest.raises(ai.AIUnavailable):
                client.call(purpose="x", model="m", system=[], messages=[{"role": "user", "content": "x"}], max_tokens=10, tier=tier)
        assert ai.check_key(provider, "ANAS-OWN-KEY")
    assert len(sent) == 3   # and not tried again
    for request in sent:
        text = f"{request.url} {dict(request.headers)}"
        assert request.url.host == host and "ANAS-OWN-KEY" in text and "OWNER" not in text


def test_adding_a_key_in_settings(two, visit, monkeypatch, env):
    from newsnest import web
    checked = []
    monkeypatch.setattr(web, "check_key", lambda p, k: checked.append((p, k)) or ("Claude doesn't accept this key" if k == "wrong-key" else None))
    ana = visit("Ana")
    assert "newest stories first" in ana.get("/settings/ai").text
    for bad, why in (({"provider": "anthropic", "key": "wrong-key"}, "accept this key"), ({"provider": "anthropic", "key": "a b"}, "look like"),
                     ({"provider": "anthropic", "key": "ključ-ključ"}, "look like")):
        assert why in ana.post("/settings/ai/key", data=bad).text
    assert ana.post("/settings/ai/key", data={"provider": "evil", "key": "x" * 20}).status_code == 400
    ana.post("/settings/ai/key", data={"provider": "openai", "key": " my-secret-key "})
    assert checked[-1] == ("openai", "my-secret-key")

    def config():
        with acting_as(two["Ana"]):
            return load_config(config_dir()).config
    service = ai.SERVICES["openai"]
    assert (config().ai.provider, config().scoring.model, config().scoring.profile_model) == ("openai", service.scoring, service.profile)
    page = ana.get("/settings/ai").text
    assert "A key is set" in page and "my-secret-key" not in page + ana.get("/status").text
    assert ana.post("/settings/ai/models", data={"model": "claude-opus-5-5"}).status_code == 400   # the other service's
    ana.post("/settings/ai/key", data={"provider": "anthropic", "key": "another-key"})
    ana.post("/settings/ai/models", data={"model": "claude-sonnet-5-5"})
    assert (config().ai.provider, config().scoring.model) == ("anthropic", "claude-sonnet-5-5")
    ana.post("/settings/ai/remove")
    with acting_as(two["Ana"]):
        assert accounts.ai_key() is None
    with acting_as(two["Ben"]):
        assert accounts.ai_key() is None
    assert b"my-secret-key" not in (env.data / "accounts.db").read_bytes()
    assert "secret" not in repr(accounts.AIKey("openai", "secret"))


def test_without_a_key_there_is_no_alarm(two, visit):
    from newsnest.ai_steps import run_ai_steps
    fill(two["Ana"], "quokka")
    with acting_as(two["Ana"]), session() as conn:
        conn.execute("UPDATE items SET score_status = 'pending'")
        run_ai_steps(conn, load_config(config_dir()).config, SimpleNamespace(notify=None), force=True)
        assert get_meta(conn, "ai_status") is None
        assert conn.execute("SELECT COUNT(*) FROM ai_calls").fetchone()[0] == 0
    ana = visit("Ana")
    assert "AI scoring is failing" not in ana.get("/").text and "environment" not in ana.get("/status").text
    assert "Settings → AI key" in ana.post("/api/items/1/summarize", headers={"accept": "application/json"}).json()["message"]


def test_without_a_key_pages_do_not_lead_to_what_needs_one(two, visit):
    fill(two["Ana"], "quokka")
    with acting_as(two["Ana"]):
        (config_dir() / "interests.md").write_text("", encoding="utf-8")   # not set up yet
    ana = visit("Ana")

    def seen():
        return {"home": ana.get("/").text, "profile": ana.get("/profile").text, "general": ana.get("/settings/general").text,
                "status": ana.get("/status").text}
    before = seen()
    assert "Add my AI key" in before["home"] and "Get key points" not in before["home"]
    assert "Add your AI key" in before["profile"] and "Draft my profile" not in before["profile"]
    assert "Add your AI key" in before["general"] and "claude-haiku" not in before["general"] + before["status"]
    r = ana.post("/settings/general", data={"min_final": "4", "daily_usd": re.search(r'name="daily_usd" value="([^"]+)', before["general"])[1],
                                            "summary_language": "English"}, follow_redirects=False)
    assert "saved=general" in r.headers["location"]
    with acting_as(two["Ana"]):
        accounts.set_ai_key("anthropic", "ANAS-OWN-KEY")
    after = seen()
    assert "Set up my profile" in after["home"] and "Get key points" in after["home"] and "Draft my profile" in after["profile"]
    assert "claude-haiku" in after["general"] and "claude-haiku" in after["status"]
    owner = visit().get("/").text   # as before, with or without a key on the server
    assert "Set up my profile" in owner and "Add my AI key" not in owner


def test_small_things_people_look_for(two, visit, app, env):
    assert ">Ana<" in visit("Ana").get("/settings/app").text and ">admin<" in visit().get("/settings/app").text
    with TestClient(app) as c:   # the name is right, so the password is what to type again
        page = c.post("/login", data={"name": "Ana", "password": "no"}).text
        assert re.search(r'name="password"[^>]*autofocus', page) and not re.search(r'name="name"[^>]*autofocus', page)
        assert re.search(r'name="name"[^>]*autofocus', c.get("/login").text)
    path = env.config / "config.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("timezone: UTC", "timezone: Europe/Ljubljana"), encoding="utf-8")
    with acting_as(accounts.add_user("Eva", "eva-password")):
        cfg = load_config(config_dir()).config
        assert cfg.timezone == "Europe/Ljubljana" and not cfg.region.country


def test_prices_of_users_models_do_not_change_the_owners_budget(two, cfg):
    model = ai.SERVICES["openai"].scoring
    assert ai.model_price(model, ai.known_prices(cfg)) is None   # as today: counted at the highest rate
    with acting_as(two["Ana"]):
        assert ai.model_price(model, ai.known_prices(cfg)) == ai.SERVICES["openai"].models[model]
    for service in ai.SERVICES.values():
        assert {service.scoring, service.profile} <= set(service.models)


def test_openai_calls_of_users_ask_for_little_thinking_and_count_what_is_stored(two, cfg, conn):
    from tests.conftest import fake_openai_client
    sdk = fake_openai_client(lambda k: ("{}", "stop"))
    create = sdk.chat.completions.create

    def with_writes(**kwargs):
        r = create(**kwargs)
        r.usage.prompt_tokens_details.cache_write_tokens = 800   # of 3000, 2000 of them read from the cache
        return r
    sdk.chat.completions.create = with_writes
    with acting_as(two["Ana"]):
        accounts.set_ai_key("openai", "ANAS-OWN-KEY")
        provider, _ = ai._own_key("main")
        reply = ai.OpenAIBackend(sdk, provider).send(purpose="x", model="gpt-6-luna", system=[], messages=[], max_tokens=9,
                                                     effort="low", schema=None)
    assert reply.usage == ai.Usage(input=200, output=500, cache_read=2000, cache_write=800)
    sent = sdk.chat.completions.calls[0]
    assert sent["reasoning_effort"] == "low" and sent["max_completion_tokens"] == 9 and "max_tokens" not in sent


def test_a_backup_holds_only_your_own_news_and_the_folders_restore_everyone(filled, visit, env, tmp_path, monkeypatch):
    """The owner's download is no way into what others read. Copying both folders is the backup of the server."""
    owner = visit()
    backup = owner.get("/settings/backup/database").content
    assert b"zebra" in backup and b"quokka" not in backup and b"walrus" not in backup
    assert owner.get("/settings/backup/everything").status_code == 404
    before = {n: everything_of(u) for n, u in filled.items()}
    shutil.copytree(env.config, tmp_path / "back" / "config")
    shutil.copytree(env.data, tmp_path / "back" / "data")
    monkeypatch.setenv("NEWSNEST_CONFIG_DIR", str(tmp_path / "back" / "config"))
    monkeypatch.setenv("NEWSNEST_DATA_DIR", str(tmp_path / "back" / "data"))
    assert {n: everything_of(u) for n, u in filled.items()} == before
    assert accounts.log_in("Ana", "ana-password", "x")


def test_a_huge_opml_file_is_refused(two, visit):
    huge = b"<opml><body>" + b" " * 5_000_001
    r = visit("Ana").post("/discovery/import", files={"file": ("x.opml", huge)}, follow_redirects=False)
    assert "too%20large" in r.headers["location"]


def test_one_users_slow_requests_leave_room_for_the_rest(two, app, monkeypatch):
    import asyncio

    import httpx

    from newsnest import web
    running, most, go = [], [], threading.Event()

    def slow(*args):
        running.append(1)
        most.append(len(running))
        go.wait(10)
        running.pop()
    monkeypatch.setattr(web, "handle_missed", slow)
    monkeypatch.setattr(web, "_others_slots", web.Semaphore(web.OTHERS_AT_ONCE))
    web._slots.clear()
    token = accounts.new_session(two["Ana"])

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://t", timeout=20) as c:
            ana = [asyncio.create_task(c.post("/missed", data={"url": "https://x.example/"}, cookies={"newsnest_session": token}))
                   for _ in range(60)]
            await asyncio.sleep(1)
            c.cookies.clear()
            page = await asyncio.wait_for(c.get("/", cookies={"newsnest_session": web._session_token("owner-password")}), 5)
            go.set()
            return page, await asyncio.gather(*ana)
    page, answers = asyncio.run(run())
    assert page.status_code == 200 and {r.status_code for r in answers} == {303}
    assert max(most) == web.AT_ONCE


def test_the_scheduler_serves_the_users_in_the_file(two, monkeypatch):
    from newsnest import runner
    turns = []
    monkeypatch.setattr(runner, "tick", lambda: turns.append(users.current_user()))
    runner.others_tick()
    assert turns == [two["Ana"], two["Ben"]]


def test_json_answers_for_scripts(two, visit, env):
    (env.data / "accounts.db").write_bytes(b"x" * 100)
    with TestClient(visit().app) as c:
        c.cookies.set("newsnest_session", "whatever")
        assert "owner" in json.loads(c.get("/api/x").text)["error"]
