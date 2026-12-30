"""Event labels: Claude names the real-world event an article is about.

Headline matching (newsnest.grouping) cannot connect "The internet is having a very bad cybersecurity
day" with "Ranljivost v programskem jeziku PHP prizadela 70 odstotkov interneta". A short label such
as `php2shell-vulnerability` can, across languages, wordings and angles. Claude gets the labels that
are currently active, so it reuses one instead of inventing a variant. Cards merge items that share
a label or a headline-matched story (newsnest.digest.make_cards).
"""

from __future__ import annotations

import logging
import re
import sqlite3
from datetime import timedelta

from newsnest.ai import AIClient, AIError, AIUnavailable, BudgetExceeded, Refused, Truncated, parse_json
from newsnest.config import Config, slugify
from newsnest.db import iso, utcnow
from newsnest import turn

log = logging.getLogger(__name__)

ACTIVE_WINDOW = timedelta(hours=48)
ACTIVE_LIMIT = 250        # labels shown to Claude (about 10 tokens each; fewer labels means missed merges)
LABEL_MAX = 48
LABEL_MAX_WORDS = 8       # five are asked for; a longer one is the model explaining itself

# What a model (small local ones above all) answers when it sees no event. Kept as a label, it would join
# every article that got the same answer into one card.
NOT_EVENTS = frozenset("""
    x none null nil n-a na other others misc miscellaneous various unknown unclear unspecified undefined uncategorized
    general generic general-news other-news news event events new-event other-event item article story topic label
    active-events unrelated standalone unique isolated not-applicable not-an-event not-news
    autre autres divers aucun aucune inconnu sans-objet non-applicable""".split())
NOT_EVENT_RE = re.compile(
    r"(no|not|non)-(active|applicable|available|distinct|listed|matching|related|relevant|specific)-.*"
    r"|no-(.+-)?(events?|label|match|topic)"
    r"|(this|the)-(article|event|item|story)-(does|doesn|has|is|was)-.*"
    r"|(these|all)-(articles|items)-.*|this-is-(a|an|about)-.*|we-don-t-.*|correction-for-item-.*|our-interests(-.*)?"
    r"|(.+-)?(active-events?|event-labels?)(-.*)?"  # talks about the list of labels
    r"|(business|culture|french|international|local|national|regional|sports?|tech|world)(-business)?-news")
BACKLOG_BATCH = 30
MAX_TRIES = 3

# Outlets word an event's headlines alike, so the headline matcher has joined many of its articles into shared
# stories. A label spread over many stories, half as many as its articles or more, is a topic or a non-answer.
HUB_MIN_STORIES = 8
HUB_STORY_SHARE = 0.5
HUB_MAX_STORIES = 20      # and one over this many is too wide to be one card, whatever the share

# Part of the (cached) scoring instructions; also used by the backlog labeller
EVENT_RULES = """\
- event: a short label for the real-world event or story the item is about, lowercase ASCII words \
joined by hyphens, at most 5 words, e.g. "php2shell-vulnerability", "tesla-q3-earnings", \
"city-council-budget-vote". It must identify THAT event, not a topic: "php-flaw-patches" and \
"government-raises-cyber-threat-level" are the same event if the threat level was raised because of the \
PHP flaw, but "cybersecurity" or "politics" are topics and wrong. If the item is about an event \
listed in <active_events>, or about the same event as another item of this batch, use that exact \
label, whatever language or angle the article has. Only invent a new label when the item is about \
something new. An event only one article covers still gets its own label. If the item is about no \
particular event (advice, a promotion, an opinion, a portrait), the label is "none"."""

LABEL_ONLY_SYSTEM = """\
You label news items with the real-world event they are about, so that articles from different \
outlets, in different languages and from different angles about the same event get the same label.

For every item return its id and an event label: lowercase ASCII words joined by hyphens, at most \
5 words, e.g. "php2shell-vulnerability", "tesla-q3-earnings". The label identifies THAT event, \
not a topic ("cybersecurity" is wrong). If the item is about an event listed in <active_events>, or \
about the same event as another item of this batch, use that exact label, whatever the language or \
angle. Only invent a new label when the item is about something new. If the item is about no \
particular event (advice, a promotion, an opinion, a portrait), the label is "none". Return one entry \
per item."""

LABEL_SCHEMA = {
    "type": "object",
    "properties": {"items": {"type": "array", "items": {
        "type": "object",
        "properties": {"id": {"type": "integer"}, "event": {"type": "string"}},
        "required": ["id", "event"], "additionalProperties": False}}},
    "required": ["items"], "additionalProperties": False,
}


def normalize_label(label: str | None) -> str | None:
    """The label as stored, or None for an answer that names no event."""
    slug = slugify(label if isinstance(label, str) else "", LABEL_MAX)
    if (slug in NOT_EVENTS or slug.replace("-", "").isdigit() or slug.count("-") >= LABEL_MAX_WORDS
            or NOT_EVENT_RE.fullmatch(slug)):
        return None
    return slug


def active_events(conn: sqlite3.Connection, limit: int = ACTIVE_LIMIT) -> list[sqlite3.Row]:
    since = iso(utcnow() - ACTIVE_WINDOW)
    return conn.execute(
        """SELECT event, COUNT(*) AS n, MAX(COALESCE(published, fetched_at)) AS last
           FROM items WHERE event IS NOT NULL AND fetched_at >= ?
           GROUP BY event ORDER BY n DESC, last DESC LIMIT ?""", (since, limit)).fetchall()


def active_events_text(conn: sqlite3.Connection) -> str:
    """One label per line, biggest events first. Labels alone: they already name the event, and a sample
    headline per label made this block ~80% of every scoring prompt."""
    labels = [r["event"] for r in active_events(conn) if normalize_label(r["event"])]
    return "\n".join(labels) or "(none yet)"


def align_stories(conn: sqlite3.Connection) -> int:
    """Leaves each story one label on its active articles: the one most of them have, or none when no label has half.
    Cards join by story and by label, so a story with two labels would chain their cards, and those the next.
    Articles older than ACTIVE_WINDOW are not counted and keep their label."""
    since = iso(utcnow() - ACTIVE_WINDOW)
    labels: dict[int, dict[str, int]] = {}
    for r in conn.execute("SELECT story_id, event, COUNT(*) AS n FROM items WHERE event IS NOT NULL AND fetched_at >= ? "
                          "AND story_id IN (SELECT story_id FROM items WHERE fetched_at >= ? "
                          "GROUP BY story_id HAVING COUNT(DISTINCT event) > 1) "
                          "GROUP BY story_id, event ORDER BY MIN(id)", (since, since)):
        labels.setdefault(r["story_id"], {})[r["event"]] = r["n"]
    for story, counts in labels.items():
        best = max(counts, key=counts.__getitem__)  # a tie: the label that came first
        if counts[best] * 2 < sum(counts.values()):
            best = None
        conn.execute("UPDATE items SET event = ?, event_tries = ? WHERE story_id = ? AND event IS NOT NULL "
                     "AND fetched_at >= ?", (best, MAX_TRIES, story, since))
    return len(labels)


def drop_hubs(conn: sqlite3.Connection) -> int:
    """Takes the label off active articles it joined without their having much in common (see HUB_STORY_SHARE).
    Only ACTIVE_WINDOW counts: an event that runs for months reaches many stories, a few at a time."""
    since = iso(utcnow() - ACTIVE_WINDOW)
    hubs = conn.execute(
        """SELECT event, COUNT(*) AS n, COUNT(DISTINCT story_id) AS stories FROM items
           WHERE event IS NOT NULL AND fetched_at >= ?
           GROUP BY event HAVING stories >= ? AND (stories >= n * ? OR stories >= ?)""",
        (since, HUB_MIN_STORIES, HUB_STORY_SHARE, HUB_MAX_STORIES)).fetchall()
    for r in hubs:
        log.info("event label %s dropped: %d articles about %d different stories", r["event"], r["n"], r["stories"])
        conn.execute("UPDATE items SET event = NULL, event_tries = ? WHERE event = ? AND fetched_at >= ?",
                     (MAX_TRIES, r["event"], since))
    return len(hubs)


def run_labeling(conn: sqlite3.Connection, cfg: Config, ai: AIClient, max_batches: int = 5) -> dict:
    """Label scored items that have no event yet (articles scored before events existed, or a label
    Claude left empty). Oldest first, so earlier articles define the labels later ones reuse."""
    align_stories(conn)
    drop_hubs(conn)
    since = iso(utcnow() - ACTIVE_WINDOW)
    labelled = 0
    for _ in range(max_batches):
        if turn.over():
            break
        rows = conn.execute(
            """SELECT id, title, snippet, publisher, source_id FROM items
               WHERE score_status = 'scored' AND event IS NULL AND event_tries < ? AND fetched_at >= ?
               ORDER BY COALESCE(published, fetched_at), id LIMIT ?""", (MAX_TRIES, since, BACKLOG_BATCH)).fetchall()
        if not rows:
            break
        lines = "\n".join(f"id={r['id']} | {r['publisher'] or r['source_id']} | {r['title']}"
                          + (f"\n  snippet: {(r['snippet'] or '')[:200]}" if r["snippet"] else "") for r in rows)
        try:
            result = ai.call(
                purpose="event_label", model=cfg.scoring.model,
                system=[{"type": "text", "text": LABEL_ONLY_SYSTEM}],
                messages=[{"role": "user", "content": [
                    {"type": "text", "text": f"<active_events>\n{active_events_text(conn)}\n</active_events>"},
                    {"type": "text", "text": f"<items>\n{lines}\n</items>"}]}],
                max_tokens=8000, effort=cfg.scoring.effort, schema=LABEL_SCHEMA)
            entries = parse_json(result.text).get("items")
            answers = {e.get("id"): normalize_label(e.get("event"))
                       for e in (entries if isinstance(entries, list) else []) if isinstance(e, dict)}
        except (Refused, Truncated):
            answers = {}
        except (BudgetExceeded, AIUnavailable):
            raise  # not the items' fault: no try used up
        except AIError:
            for r in rows:
                conn.execute("UPDATE items SET event_tries = event_tries + 1 WHERE id = ?", (r["id"],))
            raise
        for r in rows:
            label = answers.get(r["id"])
            no_event = label is None and r["id"] in answers  # an answer, not a missing one: not asked again
            conn.execute("UPDATE items SET event = ?, event_tries = ? + event_tries WHERE id = ?",
                         (label, MAX_TRIES if no_event else 1, r["id"]))
            labelled += 1 if label else 0
    return {"labelled": labelled}
