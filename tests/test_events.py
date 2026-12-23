import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from newsnest.ai import AIClient
from newsnest.config import Source
from newsnest.db import connect, iso, migrate
from newsnest.events import (ACTIVE_WINDOW, HUB_MAX_STORIES, active_events_text, align_stories, drop_hubs, normalize_label,
                             run_labeling)
from newsnest.feed import build_feed
from newsnest.models import Item
from newsnest.pipeline import ingest
from newsnest.profile import write_profile
from newsnest.scoring import run_scoring
from newsnest.watches import Prefilter
from tests.conftest import fake_client

NOW = datetime.now(timezone.utc)
SOURCES = [Source(id=s, type="rss", category="news", name=s.upper(), url=f"https://{s}.si/rss") for s in "abcde"]


@pytest.fixture
def db(env, cfg):
    write_profile("interests.md", "## Want\n- news\n")
    cfg.scoring.calibration_mode = False
    c = connect()
    migrate(c)
    yield c
    c.close()


def add(db, cfg, sid, title, when=NOW):
    src = next(s for s in SOURCES if s.id == sid)
    url = f"https://{sid}.si/{abs(hash(title)) % 10**8}"
    ingest(db, src, [Item(sid, "news", title, url, url, when)], Prefilter(cfg), when)
    return db.execute("SELECT id FROM items WHERE url = ?", (url,)).fetchone()[0]


def labelling_handler(labels: dict[str, str]):
    """Fake Claude: labels each item by a keyword found in its title; scores everything 7/6/7."""
    def handler(kwargs):
        text = kwargs["messages"][0]["content"][-1]["text"]
        out = []
        for m in re.finditer(r"id=(\d+) \|[^\n]*", text):
            line = m.group(0)
            label = next((lab for key, lab in labels.items() if key in line), "misc")
            out.append({"id": int(m.group(1)), "topic": 7, "importance": 6, "personal": 7, "reason": "t",
                        "category": "Security", "event": label, "text": ""})
        if "event_label" in json.dumps(kwargs["system"]) or "label news items" in json.dumps(kwargs["system"]):
            return json.dumps({"items": [{"id": o["id"], "event": o["event"]} for o in out]}), "end_turn"
        return json.dumps({"items": [{k: v for k, v in o.items() if k != "text"} for o in out]}), "end_turn"
    return handler


def test_label_normalization():
    assert normalize_label("PHP2Shell Vulnerability!") == "php2shell-vulnerability"
    assert normalize_label("") is None and normalize_label(None) is None and normalize_label("none") is None


@pytest.mark.parametrize("answer", [
    "other", "Not applicable", "not-active-or-distinct-from-batch", "no-relevant-event", "no event", "0", "2026-12",
    "This item is about a cinema interview and does not match", "N/A", "autre",
    "item-event-label", "not-an-active-event", "these-items-have-no-matching-active-event-label", "our-interests-0",
    "local-news", "french-business-news"])
def test_answers_that_name_no_event_are_not_labels(answer):
    assert normalize_label(answer) is None


@pytest.mark.parametrize("label", [
    "no-kings-protests", "not-guilty-verdict-trial", "other-side-film-release", "news-corp-takeover",
    "no-confidence-vote-france", "the-story-of-film-festival", "article-49-3-budget", "112-emergency-line-outage",
    "event-horizon-telescope-image", "unknown-soldier-tomb-vandalised", "nicolas-sarkozy-corruption-trial"])
def test_real_events_keep_their_label(label):
    assert normalize_label(label) == label


def test_a_placeholder_already_stored_is_not_offered_again(db, cfg):
    for sid, event in (("a", "other"), ("b", "php2shell")):
        db.execute("UPDATE items SET event = ? WHERE id = ?", (event, add(db, cfg, sid, f"Title {event}")))
    assert active_events_text(db) == "php2shell"


def test_scoring_stores_event_and_shows_active_events_to_claude(db, cfg):
    a = add(db, cfg, "a", "Hackers pile on PHP2Shell as AWS reveals attacks")
    ai = AIClient(cfg, db, fake_client(labelling_handler({"PHP2Shell": "php2shell-vulnerability"})))
    run_scoring(db, cfg, ai)
    assert db.execute("SELECT event FROM items WHERE id = ?", (a,)).fetchone()[0] == "php2shell-vulnerability"
    assert active_events_text(db).splitlines() == ["php2shell-vulnerability"]
    add(db, cfg, "b", "Ranljivost v PHP-ju prizadela 70 odstotkov interneta, PHP2Shell")
    run_scoring(db, cfg, ai)
    prompt = ai.client.messages.calls[-1]["messages"][0]["content"]
    assert any("<active_events>" in blk["text"] and "php2shell-vulnerability" in blk["text"] for blk in prompt)
    assert "event" in ai.client.messages.calls[-1]["output_config"]["format"]["schema"]["properties"]["items"]["items"]["required"]


def test_cards_merge_by_event_even_when_headlines_share_nothing(db, cfg):
    a = add(db, cfg, "a", "Internet je imel zelo slab dan")
    b = add(db, cfg, "b", "Spletne strani po svetu nedostopne")
    c = add(db, cfg, "c", "Maribor dobil novo knjižnico")
    assert db.execute("SELECT COUNT(DISTINCT story_id) FROM items").fetchone()[0] == 3  # the matcher alone cannot link them
    for i in (a, b):
        db.execute("UPDATE items SET score_status='scored', topic=7, importance=6, personal=7, ai_category='Security', event='php2shell' WHERE id=?", (i,))
    db.execute("UPDATE items SET score_status='scored', topic=7, importance=6, personal=7, ai_category='Culture', event='maribor-knjiznica' WHERE id=?", (c,))
    feed = build_feed(db, cfg, SOURCES)
    assert len(feed.items) == 2
    merged = next(it for it in feed.items if it.card.articles == 2)
    assert merged.card.outlets == 2 and {m.id for m in merged.card.others} | {merged.card.lead.id} == {a, b}


def test_reading_or_hiding_one_article_covers_the_whole_event(db, cfg, monkeypatch):
    monkeypatch.setenv("NEWSNEST_SCHEDULER", "off")
    ids = [add(db, cfg, s, t) for s, t in (("a", "Internet je imel zelo slab dan"), ("b", "Spletne strani po svetu nedostopne"),
                                           ("c", "Napad na spletne storitve po vsem svetu"))]
    db.execute("UPDATE items SET score_status='scored', topic=7, importance=6, personal=7, ai_category='Security', event='php2shell'")
    from newsnest.web import app
    with TestClient(app) as client:
        client.get(f"/go/{ids[0]}", follow_redirects=False)  # opens one article of the event
        assert db.execute("SELECT COUNT(*) FROM items WHERE last_read_at IS NOT NULL").fetchone()[0] == 3
        assert build_feed(db, cfg, SOURCES).items == []
        client.post("/api/read", data={"ids": str(ids[1]), "value": "0"})  # unread one: all come back
        assert len(build_feed(db, cfg, SOURCES).items) == 1
        client.post("/api/feedback", data={"action": "not_interested", "ids": str(ids[2])})
        assert build_feed(db, cfg, SOURCES).items == []  # a new sibling later stays hidden with the card
        add(db, cfg, "d", "Še en članek o istem dogodku")
        db.execute("UPDATE items SET event='php2shell', score_status='scored', topic=7, importance=6, personal=7, ai_category='Security' WHERE source_id='d'")
        assert build_feed(db, cfg, SOURCES).items == []


def test_backlog_labelling_labels_old_scored_items_and_reuses_labels(db, cfg):
    ids = [add(db, cfg, s, t, NOW - timedelta(hours=h)) for s, t, h in (
        ("a", "PHP2Shell hits the internet", 5), ("b", "Ranljivost PHP2Shell prizadela splet", 3), ("c", "Maribor library opens", 2))]
    db.execute("UPDATE items SET score_status='scored', topic=7, importance=6, personal=7, ai_category='Security'")
    ai = AIClient(cfg, db, fake_client(labelling_handler({"PHP2Shell": "php2shell-vulnerability", "Maribor": "maribor-library"})))
    assert run_labeling(db, cfg, ai) == {"labelled": 3}
    labels = [r[0] for r in db.execute("SELECT event FROM items ORDER BY id")]
    assert labels == ["php2shell-vulnerability", "php2shell-vulnerability", "maribor-library"]
    assert run_labeling(db, cfg, ai) == {"labelled": 0}  # nothing left; no extra call
    assert len(ai.client.messages.calls) == 1
    assert ids  # keep flake quiet


def test_an_item_about_no_event_is_asked_once(db, cfg):
    add(db, cfg, "a", "Ten ways to clean an oven")
    db.execute("UPDATE items SET score_status='scored'")
    ai = AIClient(cfg, db, fake_client(labelling_handler({"oven": "none"})))
    for _ in range(2):
        assert run_labeling(db, cfg, ai) == {"labelled": 0}
    assert len(ai.client.messages.calls) == 1


def test_none_from_scoring_is_final(db, cfg):
    add(db, cfg, "a", "Ten ways to clean an oven")
    ai = AIClient(cfg, db, fake_client(labelling_handler({"oven": "none"})))
    assert run_scoring(db, cfg, ai, force=True)["scored"] == 1
    assert run_labeling(db, cfg, ai) == {"labelled": 0}
    assert len(ai.client.messages.calls) == 1  # the scoring call only


def test_a_label_left_empty_by_scoring_is_asked_again(db, cfg):
    add(db, cfg, "a", "Hackers pile on PHP2Shell")
    ai = AIClient(cfg, db, fake_client(labelling_handler({"PHP2Shell": ""})))
    assert run_scoring(db, cfg, ai, force=True)["scored"] == 1
    ai = AIClient(cfg, db, fake_client(labelling_handler({"PHP2Shell": "php2shell"})))
    assert run_labeling(db, cfg, ai) == {"labelled": 1}


def test_a_big_event_with_different_headlines_stays_one_card(db, cfg):
    """No two headlines match, so every article is its own story: only the label joins them."""
    headlines = [
        "Magnitude 7.8 earthquake strikes southern Turkey, hundreds feared dead",
        "Death toll climbs as rescuers dig through rubble in Gaziantep",
        "Erdogan declares state of emergency in ten provinces",
        "Starker Erdbeben erschüttert die Türkei: viele Tote",
        "Séisme en Turquie : l'UE envoie des secouristes",
        "Why buildings collapsed so easily: engineers explain",
        "Syria hospitals overwhelmed after quake",
        "Potres v Turčiji: Slovenija pošilja ekipo reševalcev",
        "How to help the victims in Turkey and Syria",
        "Stock exchange in Istanbul halts trading after disaster"]
    for n, title in enumerate(headlines):
        db.execute("UPDATE items SET event = 'turkey-earthquake' WHERE id = ?", (add(db, cfg, "abcde"[n % 5], title),))
    assert db.execute("SELECT COUNT(DISTINCT story_id) FROM items").fetchone()[0] == len(headlines)
    assert drop_hubs(db) == 0
    assert len(build_feed(db, cfg, SOURCES).items) == 1


def stories(db, cfg, labels_of_each, when=NOW):
    """One story per entry, with one article per label in it."""
    n = db.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    for labels in labels_of_each:
        ids = []
        for label in labels:
            n += 1
            ids.append(add(db, cfg, "abcde"[n % 5], f"word{n}x thing{n}y place{n}z", when))
            db.execute("UPDATE items SET event = ? WHERE id = ?", (label, ids[-1]))
        marks = ",".join("?" * len(ids))
        db.execute(f"UPDATE items SET story_id = (SELECT story_id FROM items WHERE id = ?) WHERE id IN ({marks})",
                   (ids[0], *ids))


@pytest.mark.parametrize("count, articles, dropped", [
    (HUB_MAX_STORIES - 1, 1, False),    # every article its own story: could still be a big event
    (HUB_MAX_STORIES, 1, True),
    (HUB_MAX_STORIES, 4, True)])        # headlines match, but too wide for one card
def test_a_label_spread_over_too_many_stories_is_dropped(db, cfg, count, articles, dropped):
    stories(db, cfg, [["hub"] * articles] * count)
    assert drop_hubs(db) == int(dropped)
    left = db.execute("SELECT COUNT(*) FROM items WHERE event = 'hub'").fetchone()[0]
    assert left == (0 if dropped else count * articles)


def test_a_story_with_two_labels_does_not_chain_their_cards(db, cfg):
    stories(db, cfg, [["one", "one", "two"], ["two"], ["three", "two"], ["x1", "x2", "x3"], ["one", None]])
    assert len(build_feed(db, cfg, SOURCES).items) == 2  # a chain: one, two and three in a single card
    assert align_stories(db) == 3
    labels = [r["labels"] for r in db.execute(
        "SELECT GROUP_CONCAT(DISTINCT event) AS labels FROM items GROUP BY story_id ORDER BY MIN(id)")]
    assert labels == ["one", "two", "three", None, "one"]  # most articles; a tie: the first; no half: none
    assert len(build_feed(db, cfg, SOURCES).items) == 4
    assert align_stories(db) == 0


OLD = NOW - ACTIVE_WINDOW - timedelta(hours=1)


def test_a_long_running_event_keeps_its_label(db, cfg):
    """Over 20 stories in all, a few of them recent: only the active window counts."""
    stories(db, cfg, [["eu-ai-act"]] * (HUB_MAX_STORIES + 5), OLD)
    stories(db, cfg, [["eu-ai-act"]] * 3)
    assert drop_hubs(db) == 0
    assert db.execute("SELECT COUNT(*) FROM items WHERE event = 'eu-ai-act'").fetchone()[0] == HUB_MAX_STORIES + 8


def test_dropping_a_label_leaves_older_articles_alone(db, cfg):
    stories(db, cfg, [["hub"]] * 2, OLD)
    stories(db, cfg, [["hub"]] * HUB_MAX_STORIES)
    assert drop_hubs(db) == 1
    left = db.execute("SELECT fetched_at FROM items WHERE event = 'hub'").fetchall()
    assert len(left) == 2 and all(r["fetched_at"] < iso(NOW - ACTIVE_WINDOW) for r in left)


def test_aligning_a_story_counts_and_changes_active_articles_only(db, cfg):
    stories(db, cfg, [["old", "old", "old"]], OLD)
    stories(db, cfg, [["one", "one", "two"]])
    db.execute("UPDATE items SET story_id = (SELECT MIN(story_id) FROM items)")
    assert align_stories(db) == 1
    assert [r["event"] for r in db.execute("SELECT event FROM items ORDER BY id")] == ["old"] * 3 + ["one"] * 3
    assert align_stories(db) == 0
