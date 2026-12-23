"""When the AI can't be reached, stories wait for it; only an answer (or none to a request it took) counts against them."""

import json
import socket
from datetime import timedelta

import anthropic
import httpx
import openai
import pytest

import newsnest.summaries as summaries
from newsnest.ai import AIClient, AIError, AIUnavailable
from newsnest.ai_steps import run_ai_steps
from newsnest.config import AICfg
from newsnest.db import get_meta, iso, set_meta, utcnow
from newsnest.events import MAX_TRIES, run_labeling
from newsnest.profile import write_profile
from newsnest.scoring import MAX_ATTEMPTS, MAX_SCORE_AGE, run_scoring
from tests.conftest import echo_scores, fake_client, fake_openai_client
from tests.test_scoring import seed_items
from tests.test_summaries import ARTICLE, answer, seed

REQUEST = httpx.Request("POST", "http://ai/v1")
MORE_THAN_ALLOWED = MAX_ATTEMPTS + 2


def failing(sdk, *, status=None, cause=None):
    """A handler that fails the way the SDK does: with an HTTP status, or without an answer because of `cause`."""
    def handler(_kwargs):
        if status:
            raise sdk.APIStatusError("nope", response=httpx.Response(status, request=REQUEST), body=None)
        kind = sdk.APITimeoutError if isinstance(cause, httpx.TimeoutException) else sdk.APIConnectionError
        raise kind(request=REQUEST) from cause
    return handler


DOWN = failing(anthropic, cause=httpx.ConnectError("refused"))


def items(conn, columns="score_status, score_attempts"):
    return {tuple(r) for r in conn.execute(f"SELECT {columns} FROM items")}


@pytest.mark.parametrize("sdk, make", [(anthropic, fake_client), (openai, fake_openai_client)])
@pytest.mark.parametrize("failure, unavailable", [
    ({"cause": httpx.ConnectError("refused")}, True),
    ({"cause": httpx.ConnectTimeout("host is off")}, True),
    ({"cause": httpx.RemoteProtocolError("disconnected")}, True),
    ({"cause": httpx.ReadTimeout("no answer in time")}, False),  # it took the request: may be stuck on an item
    ({"status": 401}, True), ({"status": 429}, True), ({"status": 500}, True), ({"status": 503}, True),
    ({"status": 529}, True),
    ({"status": 400}, False), ({"status": 403}, False),  # may be about what an item says
])
def test_only_failures_that_cannot_be_the_items_fault_are_outages(conn, cfg, sdk, make, failure, unavailable):
    if sdk is openai:
        cfg.ai = AICfg(provider="openai", base_url="http://ai/v1")
    with pytest.raises(AIError) as e:
        AIClient(cfg, conn, make(failing(sdk, **failure))).call(
            purpose="t", model="m", system=[], messages=[{"role": "user", "content": "x"}], max_tokens=10)
    assert isinstance(e.value, AIUnavailable) is unavailable
    assert json.loads(get_meta(conn, "ai_status"))["ok"] is False  # still shown on the status page


def test_a_server_that_is_really_off_is_an_outage(conn, cfg, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    client = openai.OpenAI(api_key="x", base_url=f"http://127.0.0.1:{port}/v1", max_retries=0)
    cfg.ai = AICfg(provider="openai", base_url=f"http://127.0.0.1:{port}/v1")
    with pytest.raises(AIUnavailable, match="cannot reach the AI"):
        AIClient(cfg, conn, client).call(purpose="t", model="m", system=[], max_tokens=10,
                                         messages=[{"role": "user", "content": "x"}])


def test_stories_wait_out_an_outage_and_are_scored_after_it(conn, cfg):
    write_profile("interests.md", "## Want\n- news\n")
    seed_items(conn, cfg, 3)
    for _ in range(MORE_THAN_ALLOWED):
        with pytest.raises(AIUnavailable):
            run_scoring(conn, cfg, AIClient(cfg, conn, fake_client(DOWN)))
    assert items(conn) == {("pending", 0)}
    assert run_scoring(conn, cfg, AIClient(cfg, conn, fake_client(echo_scores)))["scored"] == 3


def test_an_outage_does_not_stretch_the_age_limit(conn, cfg):
    write_profile("interests.md", "## Want\n- news\n")
    seed_items(conn, cfg, 1)
    conn.execute("UPDATE items SET fetched_at = ?", (iso(utcnow() - MAX_SCORE_AGE - timedelta(hours=1)),))
    ai = AIClient(cfg, conn, fake_client(DOWN))
    run_scoring(conn, cfg, ai)
    assert items(conn, "score_status") == {("skipped",)} and ai.client.messages.calls == []


@pytest.mark.parametrize("handler", [lambda kw: ("not json", "end_turn"), failing(anthropic, status=400)])
def test_a_broken_answer_still_uses_up_attempts(conn, cfg, handler):
    write_profile("interests.md", "## Want\n- news\n")
    seed_items(conn, cfg, 2)
    for _ in range(MAX_ATTEMPTS):
        with pytest.raises(AIError):
            run_scoring(conn, cfg, AIClient(cfg, conn, fake_client(handler)))
    assert items(conn) == {("error", MAX_ATTEMPTS)}


def test_event_labels_count_broken_answers_but_not_outages(conn, cfg):
    seed_items(conn, cfg, 1)
    conn.execute("UPDATE items SET score_status = 'scored'")
    for _ in range(MAX_TRIES + 1):
        with pytest.raises(AIUnavailable):
            run_labeling(conn, cfg, AIClient(cfg, conn, fake_client(DOWN)))
    assert items(conn, "event_tries") == {(0,)}
    with pytest.raises(AIError):
        run_labeling(conn, cfg, AIClient(cfg, conn, fake_client(lambda kw: ("not json", "end_turn"))))
    assert items(conn, "event_tries") == {(1,)}


@pytest.fixture
def loads(monkeypatch):
    """Articles loaded from publishers."""
    seen = []
    monkeypatch.setattr(summaries, "extract_article",
                        lambda ctx, url: seen.append(url) or summaries.Article(ARTICLE, None, None))
    return seen


def test_key_points_wait_out_an_outage(conn, cfg, loads):
    row = seed(conn, cfg)

    def status():
        return conn.execute("SELECT summary_status FROM items WHERE id = ?", (row["id"],)).fetchone()[0]

    down = AIClient(cfg, conn, fake_client(DOWN))
    with pytest.raises(AIUnavailable):
        summaries.run_summaries(conn, cfg, down)
    assert status() is None
    for _ in range(5):  # the next ticks don't load the article again every minute
        assert "waiting" in summaries.run_summaries(conn, cfg, down)
    assert len(loads) == 1
    set_meta(conn, "summaries_retry_at", iso(utcnow() - timedelta(seconds=1)))
    assert summaries.run_summaries(conn, cfg, AIClient(cfg, conn, fake_client(answer()))) == {"summarized": 1}
    assert status() == "done"


def test_a_broken_answer_still_gives_up_on_automatic_key_points(conn, cfg, loads):
    seed(conn, cfg)
    broken = AIClient(cfg, conn, fake_client(lambda kw: ("not json", "end_turn")))
    for _ in range(2):
        assert summaries.run_summaries(conn, cfg, broken) == {"summarized": 0}
    assert len(loads) == 1


def test_the_button_says_try_again_and_keeps_the_story_eligible(conn, cfg, loads):
    row = seed(conn, cfg)
    assert summaries.summarize_on_demand(conn, cfg, AIClient(cfg, conn, fake_client(DOWN)), row["id"]) == "error"
    assert conn.execute("SELECT summary_status FROM items WHERE id = ?", (row["id"],)).fetchone()[0] is None


def test_a_tick_during_an_outage_reports_it(conn, cfg, monkeypatch, loads):
    write_profile("interests.md", "## Want\n- news\n")
    seed(conn, cfg)  # one story to score, one to summarize
    monkeypatch.setattr(AIClient, "create", classmethod(lambda cls, c, k: cls(c, k, fake_client(DOWN))))
    out = run_ai_steps(conn, cfg, notifier=None, force=True)
    assert out["scoring"].startswith("error: cannot reach") and out["summaries"].startswith("error: cannot reach")
    assert "cannot reach" in json.loads(get_meta(conn, "ai_status"))["error"]
    assert items(conn, "summary_status") == {(None,)}
