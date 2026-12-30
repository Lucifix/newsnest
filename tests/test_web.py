import re
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from newsnest.config import Source
from newsnest.db import connect, iso, migrate
from newsnest.models import Item
from newsnest.pipeline import ingest
from newsnest.watches import Prefilter

NOW = datetime.now(timezone.utc)


@pytest.fixture
def client(env, cfg, monkeypatch):
    monkeypatch.setenv("NEWSNEST_SCHEDULER", "off")
    conn = connect()
    migrate(conn)
    pf = Prefilter(cfg)
    s1 = Source(id="24ur", type="rss", category="news", name="24ur", url="https://24ur.com/rss")
    s2 = Source(id="n1", type="rss", category="news", name="N1 Slovenija", url="https://n1info.si/feed/")
    s3 = Source(id="theverge", type="rss", category="tech", name="The Verge", url="https://theverge.com/rss")
    ingest(conn, s1, [Item("24ur", "news", "Papežu Leonu XIV. se rak ni razširil", "https://24ur.com/a", "a", NOW,
                           snippet="Vatikan je sporočil ...")], pf, NOW)
    ingest(conn, s2, [Item("n1", "news", "Papežu se rak ni razširil", "https://n1info.si/a", "b", NOW)], pf, NOW)
    ingest(conn, s1, [Item("24ur", "news", "Ljubljana zapira Slovensko cesto", "https://24ur.com/b", "c", NOW)], pf, NOW)
    ingest(conn, s3, [Item("theverge", "tech", "Airbnb bans making guests do dishes", "https://theverge.com/x", "d", NOW)], pf, NOW)
    conn.execute("UPDATE items SET score_status='scored', topic=8, importance=9, personal=7, reason='big news', "
                 "ai_category='World', scored_at=? WHERE url='https://24ur.com/a'", (iso(NOW),))
    conn.close()
    from newsnest.web import app
    with TestClient(app) as c:
        yield c


def test_digest_without_profile_groups_by_source(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Teach NewsNest what you care about" in r.text
    assert "Papežu Leonu XIV. se rak ni razširil" in r.text and "The Verge" in r.text


def test_digest_with_profile_shows_top_story_and_cross_source(client, env):
    (env.config / "interests.md").write_text("## Want\n- world news\n", encoding="utf-8")
    r = client.get("/")
    assert r.status_code == 200
    assert "Top story" in r.text and "big news" in r.text
    assert "Full coverage · 2 articles from 2 outlets" in r.text  # N1 grouped into the 24ur story
    assert "Ljubljana" in r.text  # watch tag


def test_feed_why_panel_explains_score_in_words(client, env):
    (env.config / "interests.md").write_text("## Want\n- world news\n", encoding="utf-8")
    r = client.get("/")
    assert "Fits your interests" in r.text and "You&#39;d want to read it" in r.text
    assert "Covered by 2 outlets" in r.text  # the cross-source bonus
    assert "Top story: big news" in r.text and "You haven&#39;t seen it yet" in r.text
    assert "rank " not in r.text and "importance 9" not in r.text  # no raw internals


def test_every_page_renders(client):
    for path in ["/archive", "/status", "/calibration", "/missed", "/profile", "/settings", f"/day/{NOW.date()}",
                 "/settings/general", "/settings/feeds", "/settings/discover", "/settings/topics", "/settings/more", "/settings/app"]:
        r = client.get(path)
        assert r.status_code == 200, path
    assert client.get("/settings/nope").status_code == 404


def test_status_and_settings_show_the_ai_provider(client, env):
    general = client.get("/settings/general").text
    assert "Anthropic" in general and "claude-haiku-5-5" in general and "claude-opus-5-5" in general
    assert "ANTHROPIC_API_KEY is set" in client.get("/status").text
    path = env.config / "config.yaml"
    path.write_text(path.read_text().replace("model: claude-haiku-5-5", "model: qwen3:14b")
                    + "\nai:\n  provider: openai\n  base_url: http://ollama:11434/v1\n"
                      "  profile:\n    provider: anthropic\n")
    general = client.get("/settings/general").text
    assert "ollama:11434" in general and "qwen3:14b" in general and "Anthropic" in general
    status = client.get("/status").text
    assert "ollama:11434 · qwen3:14b" in status and "the AI server at ollama:11434 is reachable" in status
    # after the first call the setup hint gives way to the missing-price warning, until a price is set
    from newsnest.db import connect, set_meta
    conn = connect()
    set_meta(conn, "ai_status", '{"ok": true, "at": "2026-01-01T00:00:00+00:00"}')
    conn.close()
    assert "No price set for qwen3:14b" in client.get("/status").text
    path.write_text(path.read_text() + "  prices:\n    '*': [0, 0]\n")
    assert "No price set" not in client.get("/status").text


def test_settings_menu_and_general_autosave(client, env):
    root = client.get("/settings").text
    assert 'class="settings is-root"' in root and 'href="/settings/feeds"' in root and "Profile &amp; tuning" in root
    page = client.get("/settings/topics").text
    assert 'class="settings"' in page and 'href="/settings/topics" aria-current="page"' in page
    r = client.post("/settings/general", data={"min_final": "4.5", "daily_usd": "0.75", "summary_language": "Slovenian",
                                                "auto_read_on_scroll": "on"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/general?saved=general"
    page = client.get(r.headers["location"]).text
    assert 'data-toast="Saved"' in page and 'role="switch" name="auto_read_on_scroll" checked' in page
    assert "Language of AI-written text" in page and "Summaries, scoring reasons and profile suggestions" in page
    assert "The desktop front page only marks what you open." in page   # where the switch does not apply
    text = (env.config / "config.yaml").read_text(encoding="utf-8")
    assert "min_final: 4.5" in text and "daily_usd: 0.75" in text
    # the key-points switch was left off: scoring stays, automatic key points stop
    assert "auto_summaries: false" in text and 'role="switch" name="auto_summaries" checked' not in page
    assert "For stories scored 6 or more. Off: only when you tap Key points." in page
    # a bad value comes back as an error on the same page
    r = client.post("/settings/general", data={"min_final": "x", "daily_usd": "1", "summary_language": ""}, follow_redirects=False)
    assert r.headers["location"].startswith("/settings/general?error=")


def test_database_backup_download(client, tmp_path):
    import sqlite3
    r = client.get("/settings/backup/database")
    assert r.status_code == 200
    assert "attachment" in r.headers["content-disposition"] and "newsnest-" in r.headers["content-disposition"]
    path = tmp_path / "restored.db"
    path.write_bytes(r.content)
    copy = sqlite3.connect(path)
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    live = connect()
    assert copy.execute("SELECT COUNT(*) FROM items").fetchone()[0] == live.execute("SELECT COUNT(*) FROM items").fetchone()[0] > 0
    live.close()
    copy.close()
    assert not list(tmp_path.glob("*.db-wal"))


def test_health_reports_problems(client):
    body = client.get("/health").json()
    assert body["sources"] == 13
    assert body["status"] == "degraded"  # scheduler has not run in tests
    assert any("scheduler" in p for p in body["problems"])


def test_rating_round_trip(client):
    r = client.post("/api/items/1/rate", data={"value": "1"}, headers={"Accept": "application/json"})
    assert r.json() == {"id": 1, "rating": 1}
    conn = connect()
    assert conn.execute("SELECT rating FROM items WHERE id = 1").fetchone()[0] == 1
    client.post("/api/items/1/rate", data={"value": "0"}, headers={"Accept": "application/json"})
    assert conn.execute("SELECT rating FROM items WHERE id = 1").fetchone()[0] is None


def test_go_marks_read_and_redirects(client):
    r = client.get("/go/1", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://24ur.com/a"
    assert connect().execute("SELECT read_at FROM items WHERE id = 1").fetchone()[0]


def test_card_menu_shares_the_original_article_link(client):
    """Share sends the article's own address, not /go/: whoever gets the link can't get past the login."""
    html = client.get("/?f=all").text
    menu = html.split('id="cardmenu"', 1)[1].split("</div>", 1)[0]
    assert 'data-action="share"' in menu
    kebabs = re.findall(r'<button type="button" class="act kebab-btn".*?>', html, re.S)
    assert kebabs and all('data-url="https://' in k for k in kebabs)
    assert any('data-url="https://theverge.com/x" data-title="Airbnb bans making guests do dishes"' in k for k in kebabs)


def test_settings_edit_keeps_comments_and_validates(client, env):
    path = env.config / "config.yaml"
    before = path.read_text(encoding="utf-8")
    r = client.post("/settings/feed_add", data={"name": "Primorske novice", "url": "https://www.primorske.si/rss",
                                                 "category": "news"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/news?saved=feed_add#feed-primorske-novice"
    after = path.read_text(encoding="utf-8")
    assert "id: primorske-novice" in after
    assert "# Plain RSS / Atom feeds" in after  # comments survive
    client.post("/settings/feed_remove", data={"id": "primorske-novice"})
    assert path.read_text(encoding="utf-8") == before  # round trip is lossless
    # the same address twice is refused (twice the requests ends in HTTP 429 and the red banner)
    r = client.post("/settings/feed_add", data={"name": "BBC again", "url": "https://feeds.bbci.co.uk/news/world/rss.xml/",
                                                 "category": "world"}, follow_redirects=False)
    assert "already+a+feed" in r.headers["location"] or "already%20a%20feed" in r.headers["location"]
    assert path.read_text(encoding="utf-8") == before
    # http feed is rejected by validation and nothing is written
    r = client.post("/settings/feed_add", data={"name": "Bad", "url": "http://bad.example/rss", "category": "news"},
                    follow_redirects=False)
    assert "error=" in r.headers["location"]
    assert path.read_text(encoding="utf-8") == before
    # moving a feed to another section takes its stored stories along
    client.post("/settings/feed_section", data={"id": "theverge", "category": "world"})
    assert {r[0] for r in connect().execute("SELECT category FROM items WHERE source_id = 'theverge'")} == {"world"}
    client.post("/settings/feed_section", data={"id": "theverge", "category": "tech"})
    assert path.read_text(encoding="utf-8") == before
    assert "error=" in client.post("/settings/feed_section", data={"id": "theverge", "category": "local"},
                                   follow_redirects=False).headers["location"]
    # a feed in another language stays where it was put: Local is only flagged, never moved
    r = client.post("/settings/feed_add", data={"name": "BBC London", "url": "https://feeds.bbci.co.uk/news/england/london/rss.xml",
                                                 "category": "news"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/news?saved=feed_add#feed-bbc-london"
    assert "category: news" in path.read_text(encoding="utf-8").split("id: bbc-london")[1].split("- id:")[0]


def test_lifestyle_pack(client, env):
    from newsnest.packs import LIFESTYLE_PACK
    from newsnest.profile import read_profile
    assert "Lifestyle &amp; gear pack" in client.get("/settings/feeds").text
    assert 'href="/?f=lifestyle"' not in client.get("/settings/feeds").text  # no tab until there are feeds
    r = client.post("/settings/pack/lifestyle", data={"interest": "1"}, follow_redirects=False)
    assert r.headers["location"].startswith(f"/settings/feeds/lifestyle?pack={len(LIFESTYLE_PACK)}&")
    text = (env.config / "config.yaml").read_text(encoding="utf-8")
    assert "id: gear-patrol" in text and "daily_cap: 8" in text
    assert "Men's lifestyle and gear" in read_profile("interests.md")
    page = client.get("/settings/feeds").text
    assert "Lifestyle &amp; gear pack" not in page and 'href="/?f=lifestyle"' in page
    # a second tap adds nothing and the interest line isn't repeated
    client.post("/settings/pack/lifestyle", data={"interest": "1"})
    assert read_profile("interests.md").count("Men's lifestyle and gear") == 1
    assert (env.config / "config.yaml").read_text(encoding="utf-8") == text


def section_keys_in(env) -> list[str]:
    from newsnest.config import load_config
    loaded = load_config(env.config)
    assert not loaded.errors, loaded.errors
    return [s.key for s in loaded.config.all_sections]


def test_add_rename_reorder_and_remove_a_section(client, env):
    path = env.config / "config.yaml"
    r = client.post("/settings/section_add", data={"label": "Sports", "icon": "ball"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/sports?saved=section_add"
    text = path.read_text(encoding="utf-8")
    assert "- {key: sports, label: Sports, icon: ball}" in text and "# Plain RSS / Atom feeds" in text   # comments survive
    assert section_keys_in(env) == ["news", "world", "tech", "sports"]
    assert '<option value="sports"' in client.get("/settings/feeds/tech").text   # the section menu of every feed

    # a feed in it, and the tab appears once there is something to read
    assert 'data-tab="sports"' not in client.get("/").text
    client.post("/settings/feed_add", data={"name": "Sport24", "url": "https://sport.example/rss", "category": "sports"})
    page = client.get("/?f=sports").text
    # the tab you are on refreshes when tapped again (newsnest.feedsession)
    assert '<a href="/?f=sports&amp;refresh=1" data-tab="sports" aria-current="page">' in page and "<span>Sports</span>" in page

    # renamed, made a chip, moved up
    client.post("/settings/section_edit", data={"key": "sports", "label": "Sport  talk", "icon": "film"})
    assert "- {key: sports, label: Sport talk, icon: film, tab: false}" in path.read_text(encoding="utf-8")
    assert 'data-tab="sports"' not in client.get("/").text
    client.post("/settings/section_move", data={"key": "sports", "dir": "up"})
    client.post("/settings/section_move", data={"key": "sports", "dir": "up"})
    assert section_keys_in(env) == ["news", "sports", "world", "tech"]
    client.post("/settings/section_move", data={"key": "news", "dir": "up"})   # nothing above the first
    assert section_keys_in(env) == ["news", "sports", "world", "tech"]

    # stories of the section, then removing it: feeds and stories go where the reader says
    conn = connect()
    src = Source(id="sport24", type="rss", category="sports", name="Sport24", url="https://sport.example/rss")
    ingest(conn, src, [Item("sport24", "sports", "Final tonight", "https://sport.example/1", "s1", NOW)], Prefilter(env_cfg(env)), NOW)
    r = client.post("/settings/section_remove", data={"key": "sports", "move_to": "world"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds?saved=section_remove&feeds=1&n=1#sections"
    assert section_keys_in(env) == ["news", "world", "tech"]
    assert [x[0] for x in conn.execute("SELECT category FROM items WHERE source_id = 'sport24'")] == ["world"]
    assert "category: world" in path.read_text(encoding="utf-8").split("id: sport24")[1].split("- id:")[0]
    assert path.with_suffix(".yaml.bak").exists()
    assert "1 feed and 1 story moved" in client.get(r.headers["location"]).text
    # its page is gone with it
    r = client.get("/settings/feeds/sports", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/settings/feeds"


def test_each_section_has_its_own_page(client, env):
    """Feeds lists the sections; each opens a page with its feeds, a way to add one, and its own settings."""
    overview = client.get("/settings/feeds").text
    for key in ("news", "world", "tech"):
        assert f'href="/settings/feeds/{key}"' in overview
    assert 'id="feed-theverge"' not in overview          # the feeds are on the sections' pages, not listed twice
    tech = client.get("/settings/feeds/tech").text
    assert 'id="feed-theverge"' in tech and 'id="feed-24ur"' not in tech
    assert '<input type="hidden" name="section" value="tech">' in tech   # the finder and each row come back here
    assert 'href="/settings/feeds#section-tech"' in tech   # the back link
    assert "Remove Tech" in tech and "Remove Local" not in client.get("/settings/feeds/news").text   # built in

    # a change made on a section's page comes back to it; a feed moved away stays there, marked, until you leave
    r = client.post("/settings/feed_section", data={"id": "theverge", "category": "world", "section": "tech"}, follow_redirects=False)
    assert r.headers["location"].startswith("/settings/feeds/tech?saved=feed_section&changed=theverge&")
    assert "Moved to World" in client.get(r.headers["location"]).text
    assert 'id="feed-theverge"' not in client.get("/settings/feeds/tech").text
    r = client.post("/settings/feed_toggle", data={"id": "theverge", "section": "world"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/world?saved=feed_toggle#feed-theverge"
    # a section that isn't there is never followed: the change lands on the list of sections
    r = client.post("/settings/feed_toggle", data={"id": "theverge", "section": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds?saved=feed_toggle#feed-theverge"
    r = client.post("/settings/section_edit", data={"key": "tech", "label": "Gadgets", "icon": "chip", "tab": "on"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/tech?saved=section_edit"
    assert "<h1>Gadgets</h1>" in client.get("/settings/feeds/tech").text
    assert client.get("/settings/feeds/nope", follow_redirects=False).headers["location"] == "/settings/feeds"


def test_sections_are_arranged_on_the_list(client, env):
    overview = client.get("/settings/feeds").text
    assert 'href="/settings/feeds?arrange=1#sections"' in overview and "Move Tech up" not in overview
    arrange = client.get("/settings/feeds?arrange=1").text
    assert "Move Tech up" in arrange and 'href="/settings/feeds#sections">Done' in arrange
    assert 'aria-label="Move Local up" title="Move up" disabled' in arrange   # nothing above the first
    r = client.post("/settings/section_move", data={"key": "tech", "dir": "up"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds?saved=section_move&arrange=1#sections"   # still arranging
    assert section_keys_in(env) == ["news", "tech", "world"]


def env_cfg(env):
    from newsnest.config import load_config
    return load_config(env.config).config


def test_local_and_world_are_renamed_but_never_removed(client, env):
    path = env.config / "config.yaml"
    before = path.read_text(encoding="utf-8")
    r = client.post("/settings/section_remove", data={"key": "news", "move_to": "world"}, follow_redirects=False)
    assert "error=" in r.headers["location"] and path.read_text(encoding="utf-8") == before
    r = client.post("/settings/section_remove", data={"key": "tech", "move_to": "tech"}, follow_redirects=False)   # nowhere to go
    assert "error=" in r.headers["location"] and path.read_text(encoding="utf-8") == before
    client.post("/settings/section_edit", data={"key": "news", "label": "Slovenia", "icon": "ball"})
    assert "- {key: news, label: Slovenia}" in path.read_text(encoding="utf-8")   # no icon or tab switch for News
    assert "Slovenia" in client.get("/settings/feeds").text
    assert "<span>News</span>" in client.get("/").text   # the tab keeps its name


def test_no_more_than_four_tabs(client, env):
    path = env.config / "config.yaml"
    for name in ("Sports", "Science"):   # News and Tech are two; these make four
        client.post("/settings/section_add", data={"label": name, "icon": "star"})
    text = path.read_text(encoding="utf-8")
    assert "key: sports, label: Sports}" in text and "key: science, label: Science}" in text
    client.post("/settings/section_add", data={"label": "Cinema", "icon": "film"})   # no room: it becomes a chip
    assert "- {key: cinema, label: Cinema, icon: film, tab: false}" in path.read_text(encoding="utf-8")
    before = path.read_text(encoding="utf-8")
    r = client.post("/settings/section_edit", data={"key": "cinema", "label": "Cinema", "icon": "film", "tab": "on"},
                    follow_redirects=False)
    assert "error=" in r.headers["location"] and "at+most+4+tabs" in r.headers["location"].replace("%20", "+")
    assert path.read_text(encoding="utf-8") == before
    assert client.post("/settings/section_add", data={"label": "x", "icon": "rocket"}, follow_redirects=False).headers["location"].count("error=")


def test_keys_are_unique_and_never_reserved(client, env):
    for label in ("Tech", "tech", "All", "Top"):
        client.post("/settings/section_add", data={"label": label, "icon": "star"})
    keys = section_keys_in(env)
    assert keys == ["news", "world", "tech", "tech-2", "tech-3", "all-2", "top-2"]


def test_an_old_config_gets_its_sections_written_on_the_first_edit(client, env):
    import re
    path = env.config / "config.yaml"
    path.write_text(re.sub(r"^sections:\n(?:  - .*\n)+", "", path.read_text(encoding="utf-8"), flags=re.M), encoding="utf-8")
    assert section_keys_in(env) == ["tech", "news", "world", "lifestyle"]   # what every version before had
    assert "<span>Tech</span>" in client.get("/").text and "<span>News</span>" in client.get("/").text
    client.post("/settings/section_add", data={"label": "Sports", "icon": "ball"})
    text = path.read_text(encoding="utf-8")
    assert section_keys_in(env) == ["tech", "news", "world", "lifestyle", "sports"]
    assert text.index("\nsections:") < text.index("\nschedules:") < text.index("\nfeeds:")   # above the feeds' own comments
    assert "Sections: the tabs and chips of the feed" in text and "# Plain RSS / Atom feeds" in text


def test_removing_tech_moves_github_releases_too(client, env):
    r = client.post("/settings/section_remove", data={"key": "tech", "move_to": "world"}, follow_redirects=False)
    assert "saved=section_remove" in r.headers["location"]
    assert section_keys_in(env) == ["news", "world"]
    cfg = env_cfg(env)
    assert {f.category for f in cfg.feeds} <= {"news", "world"} and cfg.github_releases.category == "world"


def test_a_repo_can_be_added_after_tech_was_removed_without_repos(client, env):
    for repo in ("home-assistant/core", "jellyfin/jellyfin"):
        client.post("/settings/repo_remove", data={"repo": repo})
    client.post("/settings/section_remove", data={"key": "tech", "move_to": "world"})
    assert env_cfg(env).github_releases.category == "world"   # moved even with no repos
    r = client.post("/settings/repo_add", data={"repo": "jellyfin/jellyfin"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/more?saved=repo_add"
    # a section removed by hand: the next repo goes to World instead of failing
    path = env.config / "config.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("category: world\n  repos:", "category: sports\n  repos:"),
                    encoding="utf-8")
    r = client.post("/settings/repo_add", data={"repo": "home-assistant/core"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/more?saved=repo_add"
    assert env_cfg(env).github_releases.category == "world"


def test_a_trial_source_from_a_removed_section_is_promoted_to_world(client, env):
    conn = connect()
    conn.execute("INSERT INTO candidates (source_id, url, title, category, origin, status, added_at) "
                 "VALUES ('disc-x', 'https://x.example/rss', 'X', 'lifestyle', 'test', 'candidate', ?)", (iso(NOW),))
    r = client.post("/discovery/disc-x/promote", follow_redirects=False)
    assert r.headers["location"] == "/settings/discover?saved=discovery_promote"
    assert [f.category for f in env_cfg(env).feeds if f.url == "https://x.example/rss"] == ["world"]


def test_the_lifestyle_pack_brings_its_section_back(client, env):
    assert "lifestyle" not in section_keys_in(env)   # new installs start with Local, World and Tech
    client.post("/settings/pack/lifestyle", data={})
    assert section_keys_in(env) == ["news", "world", "tech", "lifestyle"]
    assert "- {key: lifestyle, label: Lifestyle, icon: watch}" in (env.config / "config.yaml").read_text(encoding="utf-8")
    assert '<a href="/?f=lifestyle" data-tab="lifestyle"' in client.get("/").text
    # a Local pack's tech sites bring Tech back if it was removed
    client.post("/settings/section_remove", data={"key": "tech", "move_to": "world"})
    assert "tech" not in section_keys_in(env)
    client.post("/settings/pack/local/si")
    assert "tech" in section_keys_in(env)


def test_the_digest_has_a_block_per_section(client, env):
    client.post("/settings/section_add", data={"label": "Sports", "icon": "ball"})
    conn = connect()
    src = Source(id="sport24", type="rss", category="sports", name="Sport24", url="https://sport.example/rss")
    ingest(conn, src, [Item("sport24", "sports", "Final tonight", "https://sport.example/1", "s1", NOW)], Prefilter(env_cfg(env)), NOW)
    (env.config / "interests.md").write_text("## Want\n- sport\n", encoding="utf-8")
    page = client.get(f"/day/{NOW.date().isoformat()}").text
    assert 'data-block="sports"' in page and 'id="sports"' in page and "Final tonight" in page
    assert 'data-block="news"' in page and 'data-block="world"' in page and 'data-block="tech"' in page


def test_region_in_general_settings(client, env):
    general = {"min_final": "5", "daily_usd": "0.5", "summary_language": "English"}
    r = client.post("/settings/general", data={**general, "country": "Germany", "city": "Berlin", "timezone": "Europe/Berlin",
                                               "tld": "DE"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/general?saved=general"
    from newsnest.config import load_config
    cfg = load_config(env.config).config
    assert (cfg.region.place, cfg.region.tld, cfg.timezone) == ("Berlin, Germany", ".de", "Europe/Berlin")
    page = client.get("/settings/general").text
    assert 'value="Germany"' in page and '<option value="Europe/Berlin">' in page
    r = client.post("/settings/general", data={**general, "country": "Germany", "city": "", "timezone": "Mars/Base", "tld": ""},
                    follow_redirects=False)
    assert "error=" in r.headers["location"] and "time+zone" in r.headers["location"].replace("%20", "+")


def test_settings_save_with_options_from_older_versions(client, env):
    # a config from before Google News and listings were removed still saves; the old options stay put
    path = env.config / "config.yaml"
    path.write_text(path.read_text(encoding="utf-8").replace("news_empty_hours: 3", "news_empty_hours: 3\n  listing_failed_runs: 2")
                    + "\ngoogle_news:\n  enabled: false\nlistings:\n  enabled: false\n", encoding="utf-8")
    r = client.post("/settings/general", data={"min_final": "5", "daily_usd": "0.5", "summary_language": "English",
                                               "country": "Slovenia", "city": "Ljubljana", "timezone": "Europe/Ljubljana",
                                               "tld": ".si"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/general?saved=general"
    text = path.read_text(encoding="utf-8")
    assert 'country: "Slovenia"' in text or "country: Slovenia" in text
    assert "google_news:" in text and "listing_failed_runs: 2" in text


def test_onboarding_asks_where_you_live_then_offers_the_pack(client, env):
    from newsnest.config import load_config
    from newsnest.packs import SLOVENIA, missing_from
    assert "Where do you live?" in client.get("/profile").text
    r = client.post("/settings/region", data={"next": "/profile", "country": "slovenia", "city": "Ljubljana", "timezone": ""},
                    follow_redirects=False)
    assert r.headers["location"] == "/profile?saved=region"
    cfg = load_config(env.config).config
    assert (cfg.region.country, cfg.region.tld, cfg.timezone) == ("slovenia", ".si", "Europe/Ljubljana")
    page = client.get("/profile").text
    assert "Where do you live?" not in page and "Local news for Slovenia" in page
    missing = len(missing_from(SLOVENIA.feeds, load_config(env.config).config.feeds))
    r = client.post("/settings/pack/local/si", data={"next": "/profile"}, follow_redirects=False)
    assert r.headers["location"] == f"/profile?localpack={missing}"
    assert "Local news for Slovenia" not in client.get("/profile").text
    # a second tap adds nothing; an unknown pack is a 404; other next= values are ignored
    r = client.post("/settings/pack/local/si", data={"next": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"].startswith("/settings/feeds/news?localpack=0&")
    assert client.post("/settings/pack/local/xx").status_code == 404
    r = client.post("/settings/region", data={"next": "https://evil.example", "country": "Slovenia"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/general?saved=region"


def test_feeds_page_offers_local_packs(client, env):
    page = client.get("/settings/feeds/news").text   # on Local's own page
    assert "Local news packs" in page and "Set your country in General" in page and "/settings/pack/local/si" in page


def test_settings_watch_and_keywords(client, env):
    client.post("/settings/watch_add", data={"name": "Energy", "keywords": "elektrik, cene energ"})
    client.post("/settings/keywords", data={"mute": "horoskop\nnagradna igra", "must_show": ""})
    from newsnest.config import load_config
    cfg = load_config(env.config).config
    assert any(w.name == "Energy" and w.keywords == ["elektrik", "cene energ"] for w in cfg.watches)
    assert cfg.prefilter.mute_keywords == ["horoskop", "nagradna igra"]


def test_profile_save_and_proposal_approve(client, env):
    client.post("/profile/save/seed_examples.md", data={"text": "+ Ljubljana uvaja nove parkirne cone\n"})
    assert "parkirne" in (env.config / "seed_examples.md").read_text(encoding="utf-8")
    conn = connect()
    pid = conn.execute("INSERT INTO proposals (created_at, kind, status, current_text, proposed_text, rationale) "
                       "VALUES (?, 'weekly', 'pending', 'old', '## Want\n- new\n', 'because')", (iso(NOW),)).lastrowid
    page = client.get(f"/profile/proposals/{pid}")
    assert page.status_code == 200 and "because" in page.text
    client.post("/profile/save/interests.md", data={"text": "## Want\n- new\n", "proposal_id": str(pid)})
    assert conn.execute("SELECT status FROM proposals WHERE id = ?", (pid,)).fetchone()[0] == "accepted"
    assert (env.config / "interests.md").read_text(encoding="utf-8") == "## Want\n- new\n"


def test_missed_known_url_without_ai(client):
    client.post("/missed", data={"url": "https://24ur.com/b"})
    page = client.get("/missed")
    assert "We had it" in page.text and "AI unavailable" in page.text


def test_seen_and_read_state(client):
    page = client.get("/").text
    assert page.count('class="pill new"') >= 3  # nothing seen yet
    client.post("/api/seen", data={"ids": "1,2"})
    conn = connect()
    assert conn.execute("SELECT COUNT(*) FROM items WHERE seen_at IS NOT NULL").fetchone()[0] == 2
    # read applies to every outlet's version of the story
    r = client.post("/api/read", data={"ids": "1,2", "value": "1"}, headers={"Accept": "application/json"})
    assert r.json() == {"ids": [1, 2], "read": True}
    assert conn.execute("SELECT COUNT(*) FROM items WHERE read_at IS NOT NULL").fetchone()[0] == 2
    client.post("/api/read", data={"ids": "1,2", "value": "0"}, headers={"Accept": "application/json"})
    assert conn.execute("SELECT COUNT(*) FROM items WHERE read_at IS NOT NULL").fetchone()[0] == 0
    assert client.post("/api/read", data={"ids": "1,x"}).status_code == 400


def test_mark_all_read_empties_the_feed(client):
    page = client.get("/").text
    assert 'class="readall"' in page
    token = page.split('class="readall"')[1].split('name="token" value="')[1].split('"')[0]
    client.post("/api/read", data={"token": token, "value": "1"})
    assert client.post("/api/read", data={"token": "expired", "value": "1"}).status_code == 409
    page = client.get("/").text
    assert "You're all caught up" in page
    assert "Papežu Leonu XIV" in client.get("/read").text
    r = client.get("/more", follow_redirects=False)  # the old hub: Settings holds all of it now
    assert r.status_code == 303 and r.headers["location"] == "/settings"


def test_save_for_later(client):
    assert "Nothing saved yet" in client.get("/saved").text
    assert 'class="act savetoggle"' in client.get("/").text and "Saved</a>" in client.get("/").text
    r = client.post("/api/saved", data={"ids": "1", "value": "1"}, headers={"Accept": "application/json"})
    assert r.json() == {"ids": [1], "saved": True}
    conn = connect()
    # saving applies to every outlet's version of the story, and to nothing else
    assert [row[0] for row in conn.execute("SELECT id FROM items WHERE saved_at IS NOT NULL ORDER BY id")] == [1, 2]
    # a bookmark only: no read state, rating or ranking change
    assert conn.execute("SELECT COUNT(*) FROM items WHERE read_at IS NOT NULL OR rating IS NOT NULL").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM weights").fetchone()[0] == 0
    assert 'aria-label="Remove from saved"' in client.get("/").text
    # saved stories outlive the feed window
    conn.execute("UPDATE items SET fetched_at = '2020-01-01T00:00:00+00:00', published = '2020-01-01T00:00:00+00:00'")
    page = client.get("/saved").text
    assert "Papežu Leonu XIV" in page and "Slovensko cesto" not in page and "saved " in page
    client.post("/api/saved", data={"ids": "2", "value": "0"})
    assert conn.execute("SELECT COUNT(*) FROM items WHERE saved_at IS NOT NULL").fetchone()[0] == 0
    assert "Nothing saved yet" in client.get("/saved").text
    assert client.post("/api/saved", data={"ids": "1,x"}).status_code == 400


def test_cards_have_one_tap_feedback_and_fresh_assets(client, env):
    (env.config / "interests.md").write_text("## Want\n- world news\n", encoding="utf-8")
    r = client.get("/")
    from newsnest.web import ASSET_VERSION
    assert f"/static/app.js?v={ASSET_VERSION}" in r.text
    assert r.headers["cache-control"] == "no-cache"
    feed = r.text.split('id="stream"', 1)[1]  # the feed's cards; the wide-screen front page's copies have no buttons
    cards = feed.count('<article class="story')
    assert cards and feed.count('class="act like"') == cards and feed.count('class="act dislike"') == cards
    assert 'data-action="like"' not in r.text  # like/dislike live on the card, not in the menu


def test_pwa_manifest_service_worker_and_icons(client):
    import json
    m = client.get("/manifest.webmanifest")
    assert m.headers["content-type"].startswith("application/manifest+json")
    data = json.loads(m.text)
    assert data["display"] == "standalone" and data["start_url"] == "/" and data["scope"] == "/"
    sizes = {(i["sizes"], i["purpose"]) for i in data["icons"]}
    assert ("192x192", "any") in sizes and ("512x512", "any") in sizes and ("512x512", "maskable") in sizes
    for icon in data["icons"]:  # every icon in the manifest actually exists
        assert client.get(icon["src"]).status_code == 200
    from newsnest.web import ASSET_VERSION
    sw = client.get("/sw.js")
    assert sw.headers["content-type"].startswith("text/javascript") and sw.headers["cache-control"] == "no-cache"
    assert "newsnest-shell-" in sw.text and ASSET_VERSION in sw.text and "__VERSION__" not in sw.text
    assert "/offline" in sw.text and client.get("/offline").status_code == 200
    page = client.get("/").text
    assert 'rel="manifest"' in page and 'rel="apple-touch-icon"' in page
    assert 'id="install"' in client.get("/settings/app").text


def test_for_you_tab_leaves_a_remembered_section(client):
    client.get("/?f=tech")  # remembered in the filter cookie, so a bare / would reopen Tech
    page = client.get("/?f=tech").text
    assert 'href="/?f=all"' in page
    assert '<a href="/?f=tech&amp;refresh=1" data-tab="tech" aria-current="page">' in page
    page = client.get("/?f=all").text
    assert '<a href="/?f=all&amp;refresh=1" data-tab="all" aria-current="page">' in page
    # News is one tab for Local and World: a Local or World filter lights it, and an old link still works
    for f in ("headlines", "news", "world", "cat:news:Slovenia"):
        page = client.get(f"/?f={f}").text
        # at News's All a tap refreshes; from Local, World or a category it goes back to All first
        again = "&amp;refresh=1" if f == "headlines" else ""
        assert f'<a href="/?f=headlines{again}" data-tab="headlines" aria-current="page">' in page, f
    assert 'href="/?f=world"' not in client.get("/?f=all").text  # World is a chip inside News, not a tab


def test_swipe_deck(client):
    assert 'href="/swipe"' in client.get("/").text  # Swipe is in the ⋯ menu while it is being tried out
    page = client.get("/swipe")
    assert page.status_code == 200
    # Every source is new here, so all three stories are asked about
    assert page.text.count('<article class="swipecard') == 3 and 'data-left>3<' in page.text
    assert 'href="/go/1"' in page.text  # a tap opens the story through /go like the feed does
    assert "data-track-seen" not in page.text  # the deck counts no impressions
    # right (👍), left (not interested) and up (later, a cookie) all leave the deck
    client.post("/api/items/1/rate", data={"value": "1"})
    client.post("/api/feedback", data={"action": "not_interested", "ids": "3"})
    page = client.get("/swipe").text
    assert page.count('<article class="swipecard') == 1 and "Airbnb" in page
    client.cookies.set("newsnest_swipe_later", "4")
    page = client.get("/swipe").text
    assert '<article class="swipecard' not in page and "All sorted" in page
    client.cookies.clear()
    assert "Papežu Leonu XIV" in client.get("/").text  # a liked story stays in the feed


def test_settings_pages_use_rows_menus_and_chips(client, env):
    feeds = client.get("/settings/feeds/tech").text
    # a feed is one row: its section in a select, Pause and Remove in the ⋯ menu
    assert 'id="feed-theverge"' in feeds and 'action="/settings/feed_section"' in feeds and "rowmenu-btn" in feeds
    assert 'action="/settings/feed_toggle"' in feeds and 'data-confirm="Remove The Verge?"' in feeds
    assert 'class="seg' not in feeds  # the four-button switch is gone
    topics = client.get("/settings/topics").text
    assert 'data-chipbox' in topics and 'name="mute"' in topics and 'name="must_show"' in topics
    client.post("/settings/keywords", data={"mute": "horoskop\nnagradna igra", "must_show": "potres"})
    topics = client.get("/settings/topics").text
    assert "horoskop" in topics and "potres" in topics
    more = client.get("/settings/more").text
    assert "Add a repository" in more and "gnews" not in more
    r = client.post("/settings/repo_add", data={"repo": "immich-app/immich"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/more?saved=repo_add"
    assert "immich-app/immich" in client.get("/settings/more").text


def test_profile_tuning_groups_and_reset(client):
    conn = connect()
    page = client.get("/profile").text
    assert "How your feed is tuned" in page and "Nothing yet" in page and "Forget all tuning" not in page
    for kind, key, w in [("source", "24ur", 1.6), ("category", "Sport", 0.75), ("category", "Kultura", 1.03)]:
        conn.execute("INSERT INTO weights (kind, key, weight, updated_at) VALUES (?, ?, ?, ?)", (kind, key, w, iso(NOW)))
    page = client.get("/profile").text
    more, less, small = page.index("Showing more"), page.index("Showing less"), page.index("Small adjustments")
    def title(name):
        return page.index(f'class="srow-title">{name}<')
    assert more < title("24ur") < less < title("Sport") < small < title("Kultura")
    assert 'aria-label="Back to normal: Sport"' in page and "Forget all tuning" in page
    r = client.post("/api/weights/reset", data={"kind": "category", "key": "Sport"}, follow_redirects=False)
    assert r.headers["location"] == "/profile#tuning"
    assert conn.execute("SELECT COUNT(*) FROM weights").fetchone()[0] == 2
    client.post("/api/weights/reset")
    assert conn.execute("SELECT COUNT(*) FROM weights").fetchone()[0] == 0


def test_proposal_page_lists_changes_and_applies_the_ticked_ones(client, env):
    import json
    conn = connect()
    (env.config / "interests.md").write_text("<!-- keep me -->\n## Want\n- Linux\n- AI coding\n\n## Skip\n- Sports\n", encoding="utf-8")
    items = [{"op": "add", "section": "want", "old": "", "new": "Store recalls", "reason": "rated up 3 recall stories"},
             {"op": "reword", "section": "want", "old": "Linux", "new": "Linux and homelab", "reason": "opened homelab stories"},
             {"op": "remove", "section": "skip", "old": "Sports", "new": "", "reason": "you opened two sports stories"}]
    basis = {"ratings": 46, "missed": 3, "choices": 12, "since": "2026-10-22T08:00:00+00:00"}
    pid = conn.execute("INSERT INTO proposals (created_at, kind, status, current_text, proposed_text, rationale, changes) "
                       "VALUES (?, 'weekly', 'pending', 'old', 'proposed', 'Three small changes.', ?)",
                       (iso(NOW), json.dumps({"basis": basis, "items": items}))).lastrowid
    assert "Suggested changes · 3" in client.get("/profile").text
    page = client.get(f"/profile/proposals/{pid}").text
    assert "Based on 46 ratings, 3 missed stories and 12 more/less choices since 22.10." in page
    assert "<ins>and homelab</ins>" in page and "rated up 3 recall stories" in page and page.count('name="accept"') == 3
    # tick only the first two; the Skip bullet stays
    r = client.post(f"/profile/proposals/{pid}/apply", data={"accept": ["0", "1"]}, follow_redirects=False)
    assert r.headers["location"] == "/profile?saved=applied&skipped=0"
    assert (env.config / "interests.md").read_text(encoding="utf-8") == (
        "<!-- keep me -->\n## Want\n- Linux and homelab\n- AI coding\n- Store recalls\n\n## Skip\n- Sports\n")
    assert conn.execute("SELECT status FROM proposals WHERE id = ?", (pid,)).fetchone()[0] == "accepted"
    assert client.post(f"/profile/proposals/{pid}/apply", data={"accept": ["2"]}).status_code == 404  # already decided


def test_proposal_apply_needs_a_choice_and_old_proposals_still_render(client, env):
    import json
    conn = connect()
    pid = conn.execute("INSERT INTO proposals (created_at, kind, status, changes, current_text, proposed_text, rationale) "
                       "VALUES (?, 'weekly', 'pending', ?, '', '', 'x')", (iso(NOW), json.dumps({"basis": {}, "items": [
                           {"op": "add", "section": "want", "old": "", "new": "Recalls", "reason": "r"}]}))).lastrowid
    r = client.post(f"/profile/proposals/{pid}/apply", data={}, follow_redirects=False)
    assert "error=Tick" in r.headers["location"] and conn.execute("SELECT status FROM proposals WHERE id = ?", (pid,)).fetchone()[0] == "pending"
    # made before changes were listed: only the bullets that differ, no line diff
    old = conn.execute("INSERT INTO proposals (created_at, kind, status, current_text, proposed_text, rationale) VALUES "
                       "(?, 'weekly', 'pending', '## Want\n- A\n- B\n', '## Want\n- A\n- C\n', 'because')", (iso(NOW),)).lastrowid
    page = client.get(f"/profile/proposals/{old}").text
    assert "What differs" in page and 'optag remove">Remove' in page and ">B<" in page and ">C<" in page and "@@" not in page


def test_app_menu_is_short_and_settings_holds_the_rest(client):
    menu = client.get("/").text.split('id="appmenu"')[1].split("</nav>")[0]
    for gone in ("/profile", "/status", "/calibration", "/more"):
        assert f'href="{gone}"' not in menu
    for kept in ("/saved", "/swipe", "/archive", "/missed", "/settings"):
        assert f'href="{kept}"' in menu
    hub = client.get("/settings").text
    assert 'href="/calibration"' in hub and 'href="/status"' in hub and 'href="/settings/app"' in hub
    app = client.get("/settings/app").text
    assert 'id="install"' in app and 'href="/logout"' in app


def test_a_connection_can_move_between_threads(conn):
    """A request's connection is opened in one worker thread and used in another."""
    import threading
    out = []
    t = threading.Thread(target=lambda: out.append(conn.execute("SELECT 1").fetchone()[0]))
    t.start()
    t.join()
    assert out == [1]


def test_calibration_page_picks_a_limit_in_one_tap(client, env):
    page = client.get("/calibration").text
    assert "Where to cut off" in page and 'action="/settings/threshold"' in page and "Calibration mode" in page
    assert 'href="/calibration" aria-current="page"' in page  # lit in the settings menu
    r = client.post("/settings/threshold", data={"min_final": "5.0"}, follow_redirects=False)
    assert r.headers["location"] == "/calibration?saved=threshold"
    assert "min_final: 5.0" in (env.config / "config.yaml").read_text(encoding="utf-8")
    before = "calibration_mode: true" in (env.config / "config.yaml").read_text(encoding="utf-8")
    client.post("/settings/calibration_toggle")
    assert ("calibration_mode: true" in (env.config / "config.yaml").read_text(encoding="utf-8")) != before


def test_calibration_changes_come_back_to_the_period_on_screen(client, env):
    page = client.get("/calibration?days=90").text
    assert page.count('<input type="hidden" name="days" value="90">') >= 2  # the mode switch and every "Use"
    r = client.post("/settings/threshold", data={"min_final": "6.0", "days": "90"}, follow_redirects=False)
    assert r.headers["location"] == "/calibration?saved=threshold&days=90"
    r = client.post("/settings/calibration_toggle", data={"days": "7"}, follow_redirects=False)
    assert r.headers["location"] == "/calibration?saved=calibration_toggle&days=7"
    # only the page's own periods go into the address
    r = client.post("/settings/threshold", data={"min_final": "6.0", "days": "7#x"}, follow_redirects=False)
    assert r.headers["location"] == "/calibration?saved=threshold"


def test_settings_changes_save_in_place(client, env):
    """The changes listed in issue #79 are marked data-inplace (app.js posts them in the background and swaps in the
    page the redirect lands on); they stay plain POST forms underneath, for a browser without JS."""
    def forms(html, action):
        return re.findall(r'<form method="post" action="' + re.escape(action) + r'"[^>]*>', html)

    def inplace(html, action):
        found = forms(html, action)
        return bool(found) and all("data-inplace" in f for f in found)

    feeds = client.get("/settings/feeds").text
    assert inplace(feeds, "/settings/section_add")
    assert inplace(client.get("/settings/feeds?arrange=1").text, "/settings/section_move")
    tech = client.get("/settings/feeds/tech").text
    for action in ("/settings/feed_section", "/settings/feed_toggle", "/settings/feed_favicon", "/settings/feed_remove",
                   "/settings/section_edit", "/settings/section_remove"):
        assert inplace(tech, action), action
    assert not inplace(feeds, "/settings/feed_find") and not inplace(tech, "/settings/feed_find")  # finding a feed shows its own page

    client.post("/settings/watch_add", data={"name": "Energy", "keywords": "elektrik"})
    topics = client.get("/settings/topics").text
    assert inplace(topics, "/settings/watch_add") and inplace(topics, "/settings/watch_remove")
    assert 'id="watches"' in topics

    calibration = client.get("/calibration").text
    assert inplace(calibration, "/settings/calibration_toggle") and inplace(calibration, "/settings/threshold")

    conn = connect()
    for sid, status in (("disc-a", "candidate"), ("disc-b", "dismissed")):
        conn.execute("INSERT INTO candidates (source_id, url, title, category, origin, status, added_at) "
                     "VALUES (?, ?, ?, 'tech', 'test', ?, ?)", (sid, f"https://{sid}.example/rss", sid, status, iso(NOW)))
    conn.close()
    discover = client.get("/settings/discover").text
    for action in ("/discovery/disc-a/promote", "/discovery/disc-a/remove", "/discovery/disc-a/section",
                   "/discovery/disc-b/restore"):
        assert inplace(discover, action), action
    assert 'id="past-trials"' in discover and 'id="trial-how"' in discover

    # each change says what it did in the toast
    for action, toast in (("restore", "Back on trial"), ("remove", "Removed from trial")):
        r = client.post(f"/discovery/disc-b/{action}")
        assert f'data-toast="{toast}"' in r.text
    r = client.post("/discovery/disc-a/section", data={"category": "world"})
    assert 'data-toast="Section changed"' in r.text
    r = client.post("/discovery/disc-a/promote")
    assert 'data-toast="Kept as a regular source"' in r.text


def test_source_icons_are_served_and_shown_unless_turned_off(client, env):
    from newsnest import icons
    from newsnest.icons import Icon
    from newsnest.models import FeedMeta
    data = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(8) + b"\x08\x06\x00\x00\x00"
    conn = connect()
    verge = Source(id="theverge", type="rss", category="tech", name="The Verge", url="https://theverge.com/rss")
    icons.note_feed(conn, verge, FeedMeta("https://www.theverge.com/", []))
    icons.store(conn, "theverge", Icon(data, "image/png", 180, 180, "https://www.theverge.com/touch.png"), NOW)
    version = icons.versions(conn)["theverge"]
    conn.close()

    r = client.get(f"/icon/theverge?v={version}")
    assert r.status_code == 200 and r.content == data and r.headers["content-type"] == "image/png"
    assert "immutable" in r.headers["cache-control"] and r.headers["x-content-type-options"] == "nosniff"
    assert client.get("/icon/24ur").status_code == 404

    src = f'src="/icon/theverge?v={version}"'
    assert src in client.get("/").text                       # the story card's badge
    assert src in client.get("/settings/feeds/tech").text    # the feed's row
    assert '<span class="badge h' in client.get("/").text    # sources without an icon keep their initials

    client.post("/settings/feed_favicon", data={"id": "theverge"})
    assert "favicon: false" in (env.config / "config.yaml").read_text(encoding="utf-8")
    assert src not in client.get("/").text and src not in client.get("/settings/feeds/tech").text
    assert "Show logo" in client.get("/settings/feeds/tech").text
    client.post("/settings/feed_favicon", data={"id": "theverge"})
    assert "favicon: false" not in (env.config / "config.yaml").read_text(encoding="utf-8")
    assert src in client.get("/").text


def test_the_feed_names_its_own_view_for_in_place_tab_switches(client):
    """app.js swaps tabs in place and records each view's address for Back; a bare / says which view it is."""
    assert 'class="feedwrap home" data-href="/?f=tech"' in client.get("/?f=tech").text
    assert 'class="feedwrap home" data-href="/?f=tech"' in client.get("/").text   # the filter cookie reopens Tech
    assert 'data-href="/?f=cat%3Aheadlines%3AWorld"' in client.get("/?f=cat:headlines:World").text


def test_the_feed_names_its_session_so_a_tab_keeps_its_place_only_within_it(client):
    """app.js puts a tab you come back to where you left it, but only while the feed session (the frozen order)
    is the same: every view of one session carries the same data-session, a Refresh brings a new one, and n=
    (how many stories to load back) loads more without becoming part of the view's address."""
    session = re.search(r'class="feedwrap home" data-href="[^"]*" data-session="([^"]+)"', client.get("/?f=all").text).group(1)
    assert session == client.cookies.get("newsnest_feed")
    assert f'data-session="{session}"' in client.get("/?f=tech").text
    assert f'data-session="{session}"' in client.get("/?f=headlines&view=list").text
    client.get("/?f=all&refresh=1")
    assert f'data-session="{session}"' not in client.get("/?f=tech").text
    assert 'data-href="/?f=all"' in client.get("/?f=all&n=60").text


def test_home_has_a_front_page_for_wide_screens_beside_the_feed(client):
    """The front page's stories stay in the feed for phones, marked on-front so the lane beside the front page
    hides them. The front copies share data-ids (read state follows both) but not the feed card's id; they are
    seen-tracked and have the feed card's buttons, since on wide screens they are the only copy shown."""
    html = client.get("/?f=all").text
    front = html.split('<section class="front"', 1)[1].split("</section>\n")[0]
    stream = html.split('id="stream"', 1)[1]
    lead_ids = re.search(r'class="story flead[^"]*" data-ids="([^"]+)"', front).group(1)
    lead_card = re.search(rf'<article class="([^"]*)" id="item-\d+" data-ids="{lead_ids}"', stream)
    assert lead_card and "on-front" in lead_card.group(1).split()   # in the feed too, hidden beside the front page
    front_ids = set(re.findall(r'class="story f(?:lead|big|item)[^"]*" data-ids="([^"]+)"', front))
    marked = set(re.findall(r'class="[^"]*\bon-front\b[^"]*" id="item-\d+" data-ids="([^"]+)"', stream))
    assert marked == front_ids
    assert 'id="item-' not in front and "data-track-seen" in html.split('<section class="front"', 1)[1].split(">")[0]
    assert front.count('class="act kebab-btn"') == len(front_ids) and front.count('class="act like"') == len(front_ids)
    assert '<h2 class="lane-head">' in html
    assert 'class="lane-more"' in html and "&amp;view=list" in html.split('class="lane-more"', 1)[1].split(">")[0]


def test_the_lane_beside_the_front_page_still_gets_a_full_first_page(client):
    """Hiding the front page's stories must not leave the lane short: its first page runs on until it holds
    PAGE_SIZE stories that are not on the front page (or the feed ends). The list view has no front page."""
    from newsnest.web import PAGE_SIZE
    stream = client.get("/?f=all").text.split('id="stream"', 1)[1]
    cards = re.findall(r'<article class="([^"]*)" id="item-', stream)
    lane = [c for c in cards if "on-front" not in c.split()]
    assert len(lane) == PAGE_SIZE or ('class="loadmore"' not in stream and len(cards) > len(lane))
    listed = client.get("/?f=all&view=list").text.split('id="stream"', 1)[1]
    assert "on-front" not in listed


def test_the_list_view_is_the_feed_alone_and_tabs_and_chips_stay_in_it(client):
    """More stories (wide screens) opens view=list: no front page, the sidebars (the way back and the chips on
    the left, today's numbers and the top stories on the right), and every tab and chip link keeps the list
    view, also after a Refresh."""
    html = client.get("/?f=headlines&view=list").text
    assert '<section class="front"' not in html and 'class="lane-more"' not in html
    nav = html.split('<aside class="listnav"', 1)[1].split("</aside>")[0]
    assert 'class="listback" href="/?f=headlines"' in nav and '<nav class="cats"' in nav   # chips move into it
    assert html.count('<nav class="cats"') == 1 and '<aside class="listrail"' in html and 'class="railtop"' in html
    assert 'data-href="/?f=headlines&amp;view=list"' in html
    tabs = re.findall(r'<a href="(/\?f=[^"]+)" data-tab=', html)
    assert tabs and all("view=list" in t for t in tabs)
    assert all("view=list" in c for c in re.findall(r'<a class="[^"]*" href="(/\?f=[^"]+)"', html.split('<nav class="cats"', 1)[1].split("</nav>")[0]))
    # at=<story>: the list starts at that story (More stories' first story left out), wherever it ranks now
    stream = html.split('id="stream"', 1)[1]
    ids = re.findall(r'id="item-(\d+)"', stream)
    later = client.get(f"/?f=headlines&view=list&at={ids[1]}").text
    assert re.findall(r'id="item-(\d+)"', later.split('id="stream"', 1)[1]) == ids[1:]
    assert 'class="listnote">From story 2 of' in later
    gone = client.get("/?f=headlines&view=list&at=999999").text   # no longer in the feed: from the top
    assert re.findall(r'id="item-(\d+)"', gone.split('id="stream"', 1)[1]) == ids
    r = client.get("/?f=headlines&view=list&refresh=1", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/?f=headlines&view=list"
    assert "view=list" not in client.get("/?f=headlines").text.split('<nav class="sections"', 1)[1].split("</nav>")[0]


def _card_ids(conn):
    """Items 1 and 2 are one story (two outlets); item 3 joins them by event; item 4 has no story."""
    story = conn.execute("SELECT story_id FROM items WHERE id = 1").fetchone()[0]
    assert conn.execute("SELECT story_id FROM items WHERE id = 2").fetchone()[0] == story
    conn.execute("UPDATE items SET event = 'pope-health' WHERE id IN (1, 3)")
    conn.execute("UPDATE items SET story_id = NULL WHERE id = 4")


def test_attention_time_counts_for_the_whole_card(client):
    from newsnest.db import get_meta
    conn = connect()
    _card_ids(conn)
    assert get_meta(conn, "attention_since") is None
    r = client.post("/api/attention", data={"ms": "1:4200,4:900,x:5,7,2:-3,"})
    assert r.json() == {"ok": 2}  # junk and non-positive times are skipped
    view = lambda: [r[0] for r in conn.execute("SELECT view_ms FROM items ORDER BY id")]  # noqa: E731
    assert view() == [4200, 4200, 4200, 900]  # same story, same event, and an item without a story
    since = get_meta(conn, "attention_since")
    assert since is not None
    # one report adds at most a minute; a card collects at most five
    for _ in range(6):
        client.post("/api/attention", data={"ms": "3:999999"})
    assert view() == [300000, 300000, 300000, 900]
    assert get_meta(conn, "attention_since") == since  # set once, at the first report
    assert client.post("/api/attention", data={"ms": ""}).json() == {"ok": 0}


def test_opening_key_points_is_recorded_once_per_card(client):
    conn = connect()
    _card_ids(conn)
    assert client.post("/api/items/2/expanded").json() == {"ok": True}
    first = [r[0] for r in conn.execute("SELECT expanded_at FROM items ORDER BY id")]
    assert all(first[:3]) and first[3] is None
    client.post("/api/items/3/expanded")
    assert [r[0] for r in conn.execute("SELECT expanded_at FROM items ORDER BY id")] == first  # not overwritten


def test_accepting_a_reword_keeps_the_interest_labels(client, env):
    import json
    conn = connect()
    (env.config / "interests.md").write_text("## Want\n- Linux\n- AI coding\n", encoding="utf-8")
    conn.execute("UPDATE items SET interest = 'linux' WHERE id IN (1, 2)")
    items = [{"op": "reword", "section": "want", "old": "Linux", "new": "Linux and homelab", "reason": "r"}]
    pid = conn.execute("INSERT INTO proposals (created_at, kind, status, current_text, proposed_text, rationale, changes) "
                       "VALUES (?, 'weekly', 'pending', 'old', 'proposed', 'x', ?)",
                       (iso(NOW), json.dumps({"basis": {}, "items": items}))).lastrowid
    client.post(f"/profile/proposals/{pid}/apply", data={"accept": ["0"]})
    assert [r[0] for r in conn.execute("SELECT interest FROM items WHERE id IN (1, 2)")] == ["linux and homelab"] * 2


def test_a_feed_has_its_own_page(client, env):
    """Settings → Feeds → Tech → The Verge: what it brings, whether it works, its latest stories, its settings."""
    tech = client.get("/settings/feeds/tech").text
    assert 'href="/settings/feeds/tech/theverge"' in tech   # the row opens the feed's page
    conn = connect()
    pf = Prefilter(env_cfg(env))
    verge = Source(id="theverge", type="rss", category="tech", name="The Verge", url="https://theverge.com/rss")
    ingest(conn, verge, [Item("theverge", "tech", "Chip news", "https://theverge.com/y", "e", NOW),
                         Item("theverge", "tech", "Gossip", "https://theverge.com/z", "f", NOW),
                         Item("theverge", "tech", "Muted one", "https://theverge.com/m", "g", NOW)], pf, NOW)
    conn.execute("UPDATE items SET score_status='scored', topic=10, importance=10, personal=10, opened_at=? "
                 "WHERE url='https://theverge.com/y'", (iso(NOW),))
    conn.execute("UPDATE items SET score_status='scored', topic=0, importance=0, personal=0, rating=-1 "
                 "WHERE url='https://theverge.com/z'")
    conn.execute("UPDATE items SET prefilter='muted' WHERE url='https://theverge.com/m'")
    conn.close()

    from newsnest.feedstats import feed_numbers
    n = feed_numbers(connect(), env_cfg(env), "theverge")
    assert (n.stories, n.shown, n.low, n.muted, n.waiting, n.opened, n.disliked) == (4, 1, 1, 1, 1, 1, 1)
    assert n.shown_share == 50 and [s.verdict for s in n.latest if s.title == "Chip news"] == ["shown"]

    page = client.get("/settings/feeds/tech/theverge").text
    assert "<h1>The Verge</h1>" in page and 'href="/settings/feeds/tech#feed-theverge"' in page   # back to Tech
    assert "Good enough for your feed" in page and "1 muted by your filters" in page and "1 waiting for a score" in page
    assert 'href="/go/' in page and "Chip news" in page and "Below your limit" in page and "Muted by a filter" in page
    for action in ("/settings/feed_rename", "/settings/feed_section", "/settings/feed_cap", "/settings/feed_favicon",
                   "/settings/feed_toggle", "/settings/feed_check", "/settings/feed_remove"):
        assert f'action="{action}"' in page, action

    # the address follows the feed: another section's address redirects, a feed that is gone goes to the section
    assert client.get("/settings/feeds/world/theverge", follow_redirects=False).headers["location"] == "/settings/feeds/tech/theverge"
    assert client.get("/settings/feeds/tech/nope", follow_redirects=False).headers["location"] == "/settings/feeds/tech"


def test_changes_on_a_feed_page_come_back_to_it(client, env):
    path = env.config / "config.yaml"
    here = {"id": "theverge", "feed_page": "1", "section": "tech"}
    r = client.post("/settings/feed_cap", data={**here, "daily_cap": "5"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/tech/theverge?saved=feed_cap"
    assert "daily_cap: 5" in path.read_text(encoding="utf-8")
    client.post("/settings/feed_cap", data={**here, "daily_cap": ""})                  # no limit: the default, left out
    assert "daily_cap" not in path.read_text(encoding="utf-8").split("id: theverge")[1].split("- id:")[0]
    r = client.post("/settings/feed_cap", data={**here, "daily_cap": "lots"}, follow_redirects=False)
    assert "error=" in r.headers["location"] and r.headers["location"].startswith("/settings/feeds/tech/theverge?")
    r = client.post("/settings/feed_rename", data={**here, "name": "  The  Verge US "}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/tech/theverge?saved=feed_rename"
    assert "name: The Verge US" in path.read_text(encoding="utf-8")
    assert "error=" in client.post("/settings/feed_rename", data={**here, "name": "  "}, follow_redirects=False).headers["location"]
    # moved to another section: its page is now under that section
    r = client.post("/settings/feed_section", data={**here, "category": "world"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/world/theverge?saved=feed_section"
    # removed: back to the section it was in
    r = client.post("/settings/feed_remove", data={"id": "theverge", "section": "world"}, follow_redirects=False)
    assert r.headers["location"] == "/settings/feeds/world?saved=feed_remove"


def test_check_now_fetches_the_feed_once(client, env, monkeypatch):
    from newsnest import runner
    real_fetch_now = runner.fetch_now
    asked = []
    monkeypatch.setattr(runner, "fetch_now", lambda fid: asked.append(fid) or {"new": 2})
    r = client.post("/settings/feed_check", data={"id": "theverge"}, follow_redirects=False)
    assert asked == ["theverge"] and r.headers["location"] == "/settings/feeds/tech/theverge?saved=feed_check&new=2"
    assert "2 new stories" in client.get(r.headers["location"]).text
    monkeypatch.setattr(runner, "fetch_now", lambda fid: {"error": "the site asked to wait until 14:00 UTC"})
    r = client.post("/settings/feed_check", data={"id": "theverge"}, follow_redirects=False)
    assert r.headers["location"].startswith("/settings/feeds/tech/theverge?error=")
    assert client.post("/settings/feed_check", data={"id": "nope"}, follow_redirects=False).headers["location"].startswith("/settings/feeds?error=")
    # while the work loop is fetching, Check now doesn't wait for it
    monkeypatch.setattr(runner, "fetch_now", real_fetch_now)
    with runner._tick_locks.get():
        assert "fetching right now" in runner.fetch_now("theverge")["error"]


def test_general_settings_save_when_config_lacks_optional_sections(env, monkeypatch):
    """A hand-written or older config.yaml can leave out budget, scoring, digest and prefilter (all have
    defaults): saving General and the keyword lists creates them instead of failing with "Not saved: 'budget'"."""
    from ruamel.yaml import YAML
    monkeypatch.setenv("NEWSNEST_SCHEDULER", "off")
    path = env.config / "config.yaml"
    yaml = YAML()
    data = yaml.load(path.read_text())
    for key in ("budget", "scoring", "digest", "prefilter"):
        data.pop(key, None)
    with path.open("w") as f:
        yaml.dump(data, f)
    from newsnest.config import load_config
    from newsnest.web import app
    with TestClient(app) as client:
        r = client.post("/settings/general", follow_redirects=False,
                        data={"min_final": "6", "daily_usd": "1.25", "summary_language": "German"})
        assert "saved=general" in r.headers["location"], r.headers["location"]
        r = client.post("/settings/keywords", follow_redirects=False,
                        data={"mute": "crypto", "must_show": ""})
        assert "error" not in r.headers["location"], r.headers["location"]
    cfg = load_config(env.config).config
    assert cfg.budget.daily_usd == 1.25 and cfg.digest.min_final == 6 and cfg.scoring.summary_language == "German"
    assert cfg.prefilter.mute_keywords == ["crypto"]
