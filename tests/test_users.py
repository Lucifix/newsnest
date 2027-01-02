"""Who the code works for (newsnest.users): no default, and nothing loses it on the way."""
import threading
import time

import pytest
from fastapi.testclient import TestClient

from newsnest.bootstrap import config_dir, data_dir
from newsnest.users import OWNER, NoCurrentUser, PerUser, User, acting_as, current_user, start_thread

ANA = User("ana1")


@pytest.mark.no_user
def test_there_is_no_default(env):
    for ask in (current_user, config_dir, data_dir, lambda: start_thread(print)):
        with pytest.raises(NoCurrentUser):
            ask()
    with acting_as(OWNER):
        assert config_dir() == env.config and data_dir() == env.data   # where they have always been
        with acting_as(ANA):
            assert config_dir() == env.config / "users" / "ana1" and data_dir() == env.data / "users" / "ana1"
        assert current_user() == OWNER
    with pytest.raises(NoCurrentUser):
        current_user()


@pytest.mark.parametrize("bad", ["", "..", "a/b", "Ana", "a" * 33, "ana\n"])
def test_an_id_is_safe_as_a_folder_name(bad):
    with pytest.raises(ValueError):
        User(bad)


def test_a_background_thread_keeps_its_user():
    seen = []
    with acting_as(ANA):
        thread = start_thread(lambda *a, **k: seen.append((current_user(), a, k)), 1, x=2)
    thread.join(5)
    assert seen == [(ANA, (1,), {"x": 2})] and thread.daemon


def test_one_users_lock_does_not_hold_up_another():
    locks = PerUser(threading.Lock)
    with acting_as(ANA):
        assert locks.get() is locks.get()
        locks.get().acquire()
    assert locks.get().acquire(blocking=False)


def _bare(fn):
    """Run fn in a new thread, which has no user, like the server's and the scheduler's own threads."""
    out = []

    def run():
        try:
            out.append(fn())
        except BaseException as e:
            out.append(e)
    thread = threading.Thread(target=run)
    thread.start()
    thread.join(60)
    if isinstance(out[0], BaseException):
        raise out[0]
    return out[0]


@pytest.mark.no_user
@pytest.mark.auth
def test_startup_requests_and_health_say_who_they_are_for(env, monkeypatch):
    monkeypatch.setenv("NEWSNEST_SCHEDULER", "off")
    monkeypatch.setenv("NEWSNEST_PASSWORD", "pw")
    import newsnest.runner as runner
    import newsnest.web as web
    ran = threading.Event()
    seen = []

    def tick(force=False):
        seen.append((current_user(), force))
        ran.set()
    monkeypatch.setattr(runner, "tick", tick)

    @web.app.get("/who-am-i")
    def probe():
        return {"user": current_user().id}

    def visit():
        with TestClient(web.app) as c:
            assert c.get("/health").json().keys() == {"status"}
            for path in ("/login", "/offline", "/sw.js", "/manifest.webmanifest", "/static/app.css"):
                assert c.get(path).status_code == 200, path
            assert c.get("/who-am-i", follow_redirects=False).status_code == 303
            c.post("/login", data={"password": "pw"})
            assert c.get("/who-am-i").json() == {"user": "owner"}
            for path in ("/", "/profile", "/settings", "/status", "/settings/backup/database"):
                assert c.get(path).status_code == 200, path
            # an async route, which reads the config itself
            assert "saved=watch_add" in c.post("/settings/watch_add", data={"name": "Trains", "keywords": "rail"},
                                               follow_redirects=False).headers["location"]
            c.post("/api/run")
            assert ran.wait(5)
    try:
        _bare(visit)
    finally:
        web.app.router.routes[:] = [r for r in web.app.router.routes if getattr(r, "path", "") != "/who-am-i"]
    assert seen == [(OWNER, True)]


@pytest.mark.no_user
def test_the_schedulers_jobs_say_who_they_are_for(env, monkeypatch):
    import newsnest.runner as runner
    import newsnest.web as web
    jobs = []
    monkeypatch.setenv("NEWSNEST_SCHEDULER", "on")
    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler.add_job",
                        lambda self, fn, *a, **k: jobs.append(fn))
    monkeypatch.setattr("apscheduler.schedulers.background.BackgroundScheduler.start", lambda self: None)
    web._start_scheduler()
    turns = []
    monkeypatch.setattr(runner, "tick", lambda: turns.append(current_user()))
    monkeypatch.setattr(runner, "others", lambda: [ANA, User("ben2")])
    for job in jobs:
        _bare(job)
    assert turns == [OWNER, ANA, User("ben2")]


def test_a_feed_queued_during_a_check_is_checked_too(conn, cfg, monkeypatch):
    import newsnest.discovery as d
    started, go = threading.Event(), threading.Event()

    def check(client, url):
        started.set()
        go.wait(5)
        return d.CheckResult(True, "ok")
    monkeypatch.setattr(d, "check_feed", check)
    monkeypatch.setattr(d, "HOST_SPACING", 0)
    d.add_candidates(conn, cfg, [d.OpmlFeed("https://a.example/f", "A", "world")], "x")
    d.start_check_thread(cfg)
    assert started.wait(5)
    d.add_candidates(conn, cfg, [d.OpmlFeed("https://b.example/f", "B", "world")], "x")
    assert d.check_pending(cfg) == {"skipped": "a check is already running"}
    go.set()

    def waiting():
        return conn.execute("SELECT COUNT(*) FROM candidates WHERE status = 'checking'").fetchone()[0]
    end = time.monotonic() + 5
    while waiting() and time.monotonic() < end:
        time.sleep(0.02)
    assert waiting() == 0
