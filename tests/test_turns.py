"""The second job, for everyone but the owner: it never holds up the owner's news or spends their money."""
import shutil
import threading
import time
from types import SimpleNamespace

import pytest
import yaml

from newsnest import runner, turn, users
from newsnest.ai import AIClient, AIUnavailable
from newsnest.bootstrap import EXAMPLE_DIR, config_dir, data_dir
from newsnest.config import load_config
from newsnest.db import connect, get_meta, iso, migrate, session, utcnow
from newsnest.models import FetchResult, FetchStatus, Item
from newsnest.users import MAX_FEEDS, User, acting_as, current_user

ANA, BEN = User("ana1"), User("ben2")


def give_folders(user, feeds=("https://a.example/f",)):
    with acting_as(user):
        shutil.copytree(EXAMPLE_DIR, config_dir(), dirs_exist_ok=True)
        data_dir().mkdir(parents=True, exist_ok=True)
        raw = yaml.safe_load((config_dir() / "config.yaml").read_text(encoding="utf-8"))
        raw["feeds"] = [{"id": f"f{i}", "url": u, "category": "world"} for i, u in enumerate(feeds)]
        raw["github_releases"] = {"repos": []}
        (config_dir() / "config.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")


@pytest.fixture
def two(env, monkeypatch):
    """Ana and Ben, a fetcher without the internet, and fetched: who asked for which address."""
    for user in (users.OWNER, ANA, BEN):
        give_folders(user)
    fetched = []

    class Fake:
        status = FetchStatus.OK

        def fetch(self, source, ctx):
            fetched.append((current_user().id, source.url))
            item = Item(source.id, source.category, f"News for {current_user().id}", source.url + "/1", "g", utcnow(), "", "X", {})
            return FetchResult(source.id, self.status, raw_count=1, items=[item] if self.status == FetchStatus.OK else [])
    monkeypatch.setattr(runner, "build_registry", lambda: {"rss": Fake()})
    monkeypatch.setattr(runner.icons, "refresh", lambda *a: 0)
    monkeypatch.setattr(runner, "others", lambda: [ANA, BEN])
    monkeypatch.setattr(runner, "HOST_SPACING", 0)
    monkeypatch.setattr(runner, "_sites", runner._Sites())
    return SimpleNamespace(fetched=fetched, fake=Fake)


def titles(user):
    with acting_as(user), session() as conn:
        return [r[0] for r in conn.execute("SELECT title FROM items")]


def test_everyone_gets_their_own_news(two):
    runner.others_tick()
    assert titles(ANA) == ["News for ana1"] and titles(BEN) == ["News for ben2"]
    assert not (data_dir() / "newsnest.db").exists()   # the owner's wasn't touched
    runner.owner_tick()
    assert titles(users.OWNER) == ["News for owner"]


def test_one_users_trouble_is_not_the_next_ones(two, monkeypatch):
    with acting_as(ANA):
        (data_dir() / "newsnest.db").write_bytes(b"not a database, not at all" * 100)
    runner.others_tick()
    assert titles(BEN) == ["News for ben2"]
    shutil.rmtree(config_dir() / "users" / "ana1")
    shutil.rmtree(data_dir() / "users" / "ana1")
    two.fetched.clear()
    monkeypatch.setattr(runner, "FORCED_EVERY", runner.timedelta(0))
    with acting_as(BEN):
        assert runner.tick(force=True)["fetched"] == 1


def test_a_stuck_user_does_not_hold_up_the_owner(two, monkeypatch):
    stuck, go = threading.Event(), threading.Event()
    real = two.fake.fetch

    def fetch(self, source, ctx):
        if current_user() == ANA:
            stuck.set()
            go.wait(10)
        return real(self, source, ctx)
    monkeypatch.setattr(two.fake, "fetch", fetch)
    job = threading.Thread(target=runner.others_tick)
    job.start()
    try:
        assert stuck.wait(5)
        assert runner.owner_tick()["fetched"] == 1
        assert runner.fetch_now("f0") == {"new": 0}
    finally:
        go.set()
        job.join(10)


def test_a_turn_ends_when_its_time_is_up(two, monkeypatch):
    give_folders(ANA, [f"https://s{i}.example/f" for i in range(5)])
    monkeypatch.setattr(turn, "TURN_SECONDS", 0.25)
    real = two.fake.fetch
    monkeypatch.setattr(two.fake, "fetch", lambda *a: (time.sleep(0.1), real(*a))[1])
    with acting_as(ANA):
        first = runner.tick()
        assert first["stopped"] and 1 <= first["fetched"] < 5
        runner.tick()
    assert len({u for who, u in two.fetched if who == "ana1"}) > first["fetched"]   # the rest came next
    give_folders(users.OWNER, [f"https://s{i}.example/f" for i in range(5)])
    assert runner.tick()["fetched"] == 5   # the owner's turn has no limit


def test_others_go_easy_on_a_site_and_the_owner_never_waits_for_them(two, monkeypatch):
    two.fake.status = FetchStatus.BLOCKED
    with acting_as(ANA):
        runner.tick()
    two.fake.status = FetchStatus.OK
    with acting_as(BEN):
        assert runner.tick()["fetched"] == 0   # the site turned Ana away: Ben doesn't ask within the hour
        assert "asked us to wait" in runner.fetch_now("f0")["error"]
    assert runner.tick()["fetched"] == 1

    monkeypatch.setattr(runner, "_sites", runner._Sites())
    with acting_as(BEN):
        assert runner.tick(force=True)["fetched"] == 1
        assert runner.tick(force=True)["fetched"] == 0   # the button again, right away
        assert "a moment ago" in runner.fetch_now("f0")["error"]
    assert runner.tick(force=True)["fetched"] == 1


def test_others_are_fetched_every_half_hour_at_most(two, conn):
    loaded = load_config(config_dir())
    now = utcnow()
    state = {"last_run": iso(now - runner.timedelta(minutes=25)), "blocked_until": None}
    assert runner.is_due(loaded.sources[0], state, loaded.config, now)
    with acting_as(ANA):
        assert not runner.is_due(loaded.sources[0], state, loaded.config, now)


def test_others_have_a_maximum_number_of_feeds(two):
    from newsnest.config_edit import ConfigEditError, edit_config, section_list
    from newsnest.discovery import OpmlFeed, add_candidates

    def add(data):
        section_list(data, "feeds").append({"id": "one-more", "url": "https://more.example/f", "category": "world"})
    give_folders(ANA, [f"https://s{i}.example/f" for i in range(MAX_FEEDS - 2)])
    many = [OpmlFeed(f"https://t{i}.example/f", f"T{i}", "world") for i in range(10)]
    with acting_as(ANA):
        with session() as conn:
            migrate(conn)
            assert add_candidates(conn, load_config(config_dir()).config, many, "x") == 2
        give_folders(ANA, [f"https://s{i}.example/f" for i in range(MAX_FEEDS)])
        with pytest.raises(ConfigEditError, match="at most 100"):
            edit_config(add)
        edit_config(lambda data: data["feeds"].pop())   # removing always works
    give_folders(users.OWNER, [f"https://s{i}.example/f" for i in range(MAX_FEEDS)])
    edit_config(add)


def test_the_owners_ai_key_is_never_used_for_others(two, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "owner-key")
    monkeypatch.setenv("OPENAI_API_KEY", "owner-key")

    def no_calls(*a, **k):
        raise AssertionError("an AI client was made")
    with acting_as(ANA), connect() as conn:
        migrate(conn)
        cfg = load_config(config_dir()).config
        with monkeypatch.context() as m:
            m.setattr("anthropic.Anthropic", no_calls)
            m.setattr("openai.OpenAI", no_calls)
            for provider in ("anthropic", "openai"):
                cfg.ai.provider = provider
                for tier in ("main", "profile"):
                    with pytest.raises(AIUnavailable):
                        AIClient(cfg, conn).backend(tier)
            (config_dir() / "interests.md").write_text("## Want\n- trains\n", encoding="utf-8")
            runner.tick(force=True)
        assert conn.execute("SELECT COUNT(*) FROM ai_calls").fetchone()[0] == 0
    AIClient.create(load_config(config_dir()).config, None)   # the owner's works as before


def test_an_unreachable_ai_ends_the_ai_steps_of_others_only(two, conn, monkeypatch):
    from newsnest import ai_steps
    asked = []

    def down(*a, **k):
        asked.append(current_user().id)
        raise AIUnavailable("no answer")
    for step in ("run_scoring", "run_labeling", "run_summaries"):
        monkeypatch.setattr(ai_steps, step, down)
    monkeypatch.setattr(ai_steps.AIClient, "create", classmethod(lambda cls, cfg, conn: None))
    cfg = load_config(config_dir()).config
    ai_steps.run_ai_steps(conn, cfg, SimpleNamespace(notify=None))
    with acting_as(ANA):
        ai_steps.run_ai_steps(conn, cfg, SimpleNamespace(notify=None))
    assert asked == ["owner"] * 3 + ["ana1"]


def test_others_may_wait_longer_before_the_banner(two, conn):
    from newsnest.db import set_meta
    from newsnest.status import collect_status
    set_meta(conn, "last_tick", iso(utcnow() - runner.timedelta(minutes=10)))
    loaded = load_config(config_dir())
    assert "over 5 minutes" in collect_status(conn, loaded).banner[0]
    with acting_as(ANA):
        assert not any("scheduler" in b for b in collect_status(conn, loaded).banner)
    assert get_meta(conn, "tick_error") is None
