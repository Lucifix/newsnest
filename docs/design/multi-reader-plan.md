# Several readers on one NewsNest

Status: planned, nothing built. From [issue #100](https://github.com/Lucifix/newsnest/issues/100), where a
household ran its own version of this with three readers.

## Problem

Today a household needs one NewsNest per person: each fetches the same feeds and pays for the same key points.
One instance should fetch once and give each person their own interests, ratings, read state and ranking.

**The rule that comes before the feature: an install that never adds a reader must not notice.** Same feed,
same AI calls and cost, same login, same files in `config/`. Every step below has to prove that.

## What makes this risky here

- **Every merge to `main` is a release.** It publishes `latest`, and many installs follow it. No step may
  rely on a later one, and "add a reader" can't appear until nothing leaks between readers.
- **There is no way back without a restore.** An older release refuses a newer database (`SchemaTooNew`).
  Going back means restoring the copy in `backups/` and losing what was read since. So the layout should
  change in an incompatible way **once**.
- **Reader state is everywhere.** 22 columns of `items` belong to a reader, and about 150 lines of SQL in 19
  modules use the tables involved. About as many are in the tests. One missed `WHERE` shows a person someone
  else's reading.

## Shared or per reader

| Shared | Per reader |
|---|---|
| Fetching, article text, stories, event labels | Scores, reason, AI category, matched interest |
| Key points (lede, bullets, depth), search index | The "For you" line (`summary_why`) |
| Fetching state, sections, icons, sources on trial | Their own feeds and those articles. Read, seen, opened, saved, hidden, rating, view time |
| `config.yaml`: region, language, AI, budget, watches, mutes | Feedback, weights, levels, suggestions, misses, drift |
| | `interests.md`, `seed_examples.md`, feed sessions |
| | Four settings: score limit, calibration mode, read on scroll, follow lately |

This is the split proposed in the issue, which has worked in daily use. `importance` and the AI category could
be shared in theory, but they come from the same call as the personal score. Keeping one call's answer in one row
is simpler, and it's what makes a sole reader's result identical.

## Design

**Storage.** `readers` holds the accounts. Reader 1 is the owner: always there, can't be removed. The 22 columns
move from `items` to `reader_items (reader_id, item_id, …)`. `feedback`, `weights`, `interest_levels`,
`proposals`, `misses` and `feed_sessions` get a `reader_id`. The `meta` keys `drift` and `attention_since` move
to a per-reader table. All existing data becomes reader 1's. Everything steps 4 and 5
need is added now too, empty: login columns, sessions, readers' own feeds, shared feeds a reader switched off,
`ai_calls.reader_id` and `items.private_to`. So there is no second incompatible change.

- The old columns are **dropped**, not left behind. A query that was missed then fails in the tests instead
  of quietly reading old data.
- Reader ids are never used again (`AUTOINCREMENT`). By default SQLite gives a removed reader's id to the next new
  one, who would then get what was left behind. Removing a reader also deletes their rows, articles and files.
- A row in `reader_items` is created when an article arrives, for each active reader. **No row means "never
  queued"**, not "pending". A new or returning reader gets rows for the last 36 hours only, so no backlog can
  build up (the household hit one of 23,000 articles).

**One path for everyone.** There is no "if there are several readers" branch. The scheduler always loops over the
active readers, and usually that's one. The household kept two paths, and a new setting silently missed one.

**Reader is a required argument.** Functions that read or write reader state take a `reader` with no default, so
forgetting it is an error. All that SQL lives in one module.

**Files and settings.** The owner keeps `config/interests.md`, `config/seed_examples.md` and the values in
`config.yaml`, all still editable by hand. Other readers get `config/readers/<id>/` and store their four
settings in the database, starting from a copy of the owner's. **No new keys in `config.yaml`**: older releases
reject keys they don't know.

**Login.** The owner's password stays `NEWSNEST_PASSWORD`, and the session cookie is worked out as today, so
nobody is logged out by the update. Other readers get a name and a password. The login page asks for a name only
when there is more than one reader, and an empty name still means the owner.

- Passwords: scrypt from the standard library with one of the settings OWASP lists (2^15, r=8, p=3: 32 MB). One
  is worked out at a time, or a few logins at once could use up a small server's memory.
- Sessions: a random token per device. The database keeps only its hash, so a copied backup can't be used to
  log in. A new password ends that reader's other sessions.
- Wrong passwords slow down further tries for that name, also when many are sent at once. They never lock the
  account: then anyone could lock others out.
- An unknown name and a wrong password get the same answer, after the same time.
- Logging out becomes a button (POST), so a link can't log someone out. Login refuses forms sent from other sites.

**Forgotten password.** There are no reset emails: NewsNest doesn't send mail. The owner sets a new password for a
reader in **Settings → Readers**, which logs that reader out everywhere. Readers can change their own, after
typing the current one. An owner who forgets theirs changes `NEWSNEST_PASSWORD` on the server, as today.

**Own feeds.** Every reader can add RSS feeds. The first version of this plan put their articles among everyone's
and hid them from the others. Tried on the real code, that breaks the rule at the top:

- When a reader's feed brought an article first, the owner's own feed skipped it as known. The owner never saw it.
- A reader's feed raised the outlet count of the owner's stories and joined some of them together, so the
  owner's ranking changed.

So a reader's own feeds are **private to that reader**, as in Miniflux and FreshRSS, where every user has their own
copies:

- An article from such a feed is marked `private_to` that reader and has its own key for spotting duplicates.
- It works **one way**. A private article may join a shared story on that reader's card. Shared fetching, grouping,
  outlet counts, event labels and prompts never look at private articles.
- Tried with 4 sets of made-up feeds, about 890 shared articles each: the owner's articles, stories and outlet
  counts were identical to having no reader feeds. The old design lost 22 to 28 of the owner's articles each time.
- Two readers with the same feed each get their own copy, fetched twice. An address that is already shared isn't
  added again. If the owner shares it later, the private one stops being fetched.
- The feeds are stored in the database. Readers never write to `config.yaml`, so they can't break it.
- They are fetched after the shared feeds, with a limit on time, size and number of feeds, so a slow one can't hold
  up the owner's news.
- One that fails is shown to its reader only. It never raises the owner's banner or turns `/health` to degraded.
- The owner can see and remove readers' feeds. The add form says so.

A reader can also **switch off a shared feed**. That hides it from their feed and stops scoring it for them. What
they saved or rated stays.

**Roles.** The owner manages the shared feeds, settings, AI, status, backup and readers. Other readers get the
feed, their own profile and their own feeds. Every route is marked public, reader or owner; an unmarked one is
refused, and a test goes through all 59 routes.

**AI.** Scoring runs once per reader in turns, one batch each, under the one shared budget.

- An event label already on an article is never overwritten by the next reader's scoring, or cards would regroup.
- Key points are written once. Today the same call gets the reader's interests and writes their "For you" line.
  The owner keeps that call. When another reader's score asks first, the key points are written **without**
  anyone's interests, so nothing about that reader ends up in text everyone sees. Other readers get their line
  from a small batched call. With one reader there is nothing left to batch, so there is no extra call.
- A reader away for 7 days is paused, to save AI calls. **The owner is never paused**: today NewsNest keeps
  scoring while you're on holiday, and that stays.

**Who pays.** There is one AI key, the owner's, and `budget.daily_usd` stays the hard limit for everyone together.

- Inside it, the owner gives each other reader a daily limit. 0 means no AI: that reader's feed is newest first.
- A reader's own work counts towards their limit: scoring, their "For you" lines, suggestions, Missed this and
  key points they ask for. Everything for their private articles counts too. Automatic key
  points and event labels of shared articles count only towards the total.
- A reader who reaches their limit stops only their own AI work. Today reaching the budget stops every AI step,
  so this needs its own error and must not show the owner's "budget reached" banner.
- Each reader costs about as much as the first for scoring. **Settings → Readers** shows what each one cost today
  and warns when the limits leave too little of the total for the owner.
- `ai_calls` gets a `reader_id` in step 2 (empty: shared work). The owner alone has no separate limit, so
  nothing changes for them.
- Limits are in dollars, so they do nothing for a free local model; there the turns keep it fair.
- **Later, if asked for: a reader's own key**, which would pay for that reader's own work. Keys are only in the
  server's environment today. Readers' keys would be in the database and its backups, so that needs its own
  design. Custom AI addresses stay the owner's, or a reader could reach into the home network.

## Leaks to close before a second reader can log in

- **Feed session cookie.** It's looked up by id only. Two people using one browser would share a ranking, so the
  lookup must check the reader too.
- **Offline pages.** The service worker keeps the last 30 pages and shows them when the server can't be reached.
  They must be cleared on login and logout, along with the filter and swipe cookies and the browser's storage.
- **Database download.** It contains everyone's reading and the password hashes: owner only.
- **Addresses inside the home network.** A reader could make NewsNest open them in three ways: a feed, a link inside
  a feed (tried: writing key points opened a page on the server itself and read it), and Missed this. For readers
  other than the owner these need a public-addresses-only check, on every redirect too. Icons already have one. The
  owner's feeds stay as they are, because some point at home servers on purpose.
- **That check itself.** The feed finder and icons look up the address, then the connection looks it up again. A site that
  changes its answer in between gets through (tried: it does). The check must be made on the address actually
  connected to, as Miniflux does. Tried: it can be done without a new dependency. With an outgoing proxy the proxy
  does the lookup, so there it stays a check on the name.
- **Icons.** `/icon/{source_id}` must not show or confirm another reader's private feeds.
- **Clearing all sessions.** Changing a level deletes every feed session; it must only delete that reader's.

## Steps

Each is one pull request that is safe to ship alone.

| # | Pull request | What users notice |
|---|---|---|
| 0a | `fix/ai-offline-retries` ([#103](https://github.com/Lucifix/newsnest/issues/103)), any time | Stories survive an AI outage |
| 0b | `fix/failed-backups` ([#104](https://github.com/Lucifix/newsnest/issues/104)), before step 2 | A full disk can't push out good backups |
| 0c | Merge #102 (event labels) first; it changes the same queries | Fewer unrelated stories on one card |
| 1 | `refactor/reader-state`: all reader SQL into one module, on **today's** layout | Nothing |
| 2 | `refactor/reader-storage`: the migration | Nothing (one backup, slightly slower first start) |
| 3 | `refactor/reader-argument`: profile files, settings, drift, sessions and scoring take a reader | Nothing |
| 4 | `feature/reader-accounts`: names, login, roles, AI limits, the leaks above, the "For you" batch | **Settings → Readers** |
| 5 | `feature/reader-feeds`: private feeds, and switching off shared ones | **My feeds** for each reader |
| 6 | Optional: sign-in by a trusted proxy header | Off by default |

**0a and 0b are bugs on `main` today**, found while planning:

- When the AI server can't be reached, each try counts against the articles. After three tries, which can be as
  little as three minutes, they are marked `error` and never scored. An outage should leave them pending.
- A backup that fails on a full disk leaves a broken file that counts as one of the three kept. A container that
  keeps restarting makes several, and the next good backup deletes the older good ones.

**Why step 1 comes before the migration.** The tests write to `items` directly in about 60 places. If they
changed in the same pull request as the storage, they couldn't show that nothing broke. Step 1 moves them to
helpers while the layout is still the old one. Step 2 then changes the storage and the helpers' inside, and the
tests themselves stay untouched.

**Releases.** 0.10.0 after step 2, alone, so a storage problem shows up before anything is built on it. Leave it
out for about two weeks, then 0.11.0 with steps 3 to 5. The notes for 0.10.0 must say that going back needs the
backup.

## The migration (step 2)

Tried on made-up databases with the real ranking code, unchanged, reading the new layout:

| | 15,000 articles | 50,000 articles |
|---|---|---|
| Database size | 25 → 28 MB | 85 → 93 MB |
| Migration time | 0.6 s | 1.8 s |
| Extra disk while it runs, besides the backup | 13 MB | 45 MB |
| Ranking the feed | 47 → 63 ms | 35 → 88 ms |
| Working out drift (every 30 minutes) | 106 → 161 ms | 302 → 537 ms |

The feed order, swipe deck, saved, read, search, drift, calibration and source numbers were identical in both.
The times are from a fast machine: a Raspberry Pi will be slower and has to be measured. Ranking gets slower, so
step 2 should tune its indexes. The queue of unscored articles must start from `reader_items`, or it reads the
whole table.

Safety, in order:

1. Check for free disk space (twice the database) and stop with a clear message if there isn't enough.
2. Back up, as today. Keep this copy out of the usual three-copy rotation until 0.12.0.
3. Move everything in one transaction.
4. Before committing, count rows, ratings, saved, read and scored articles on both sides. Any difference rolls
   everything back, and the database is as it was.

**Databases from the household's own version need a converter.** Their layout is also numbered 20 to 22 but is not
the same. Once NewsNest reaches 22, it would open such a database without a word and run on the wrong tables
(tried: it does). So the migration writes a marker, and a database numbered 20 or higher without it is refused.

## How we prove nothing changed

- **Before and after on real data.** A script (not shipped) runs on a copy of a real database and compares the
  whole ranking, every list page, drift and calibration. Needed: the maintainer's own database, and the
  household's once converted.
- **Same AI calls.** Record every prompt a sole reader's tick sends before step 1, and require identical ones after
  each step.
- **Upgrade from old versions.** Migrate databases built at several older layouts, not only the last one.
- **Failure.** Stop the migration halfway and run out of disk: the old database must still open.
- **Limits.** One reader reaching theirs leaves everyone else's scoring running, and the total is never passed.
- **Private feeds change nothing for others (step 5).** The same shared feeds with and without readers' feeds must
  give the owner the same articles, stories, counts, prompts and `/health`.
- **No leaks (from step 3).** Fill two readers with different marked text, request every page as each, and fail if
  the other's text appears. Do every action as one and check that the other's rows didn't change.
- **Existing sessions.** A cookie from the release before still works after the update.
- The demo still builds, and `docs/how-it-works.md`, `docs/install.md` and `GLOSSARY.md` ("for one reader")
  change in the same pull request as the behaviour.

## Checked against other apps

Read in their code and docs on 23 December 2026, plus the OWASP pages on
[passwords](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html),
[sessions](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html) and
[login](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html).

| | How they do it | Here |
|---|---|---|
| [Jellyfin](https://github.com/jellyfin/jellyfin) | One shared library, watched state per user | The same for shared feeds |
| | The last administrator can't be removed | The owner can't be removed |
| | Can disable an account after wrong passwords | Slows down instead, so nobody gets locked out |
| [Miniflux](https://github.com/miniflux/v2) | Feeds and articles copied per user | The same for readers' own feeds |
| | Only the hash of a session is stored | The same |
| | Checks for private addresses when connecting | The same |
| [FreshRSS](https://github.com/FreshRSS/FreshRSS) | Separate tables per user | One database, `private_to` on the article |
| | Local addresses blocked by default since 1.30 | The same for readers other than the owner |
| | A user's feed could fake the proxy login header (CVE-2025-46341) | Step 6 must be tested against this |

None of them scores with AI, so the limits and the shared key points have no example to follow. They need the most
care in review.

## Not yet proven

- The migration on a real database, and its speed on a Raspberry Pi.
- Private feeds together with event labels and AI: only fetching and grouping were tried.
- The new address check against real public sites: only that it blocks private ones was tried.

## Not in this plan

- Translating the interface. It's a separate topic with its own decision.
- Watches and mutes per reader. They're matched once, when an article arrives; splitting them can come later.
- A public service for strangers: no sign-up page, email or abuse protection.
- Several cities or languages in one household: region and language stay shared.

## Decided

- Readers can add their own feeds, private to them (step 5).
- One AI key, the owner's, with a daily limit per reader (step 4). Own keys may come later.

## Decisions to confirm

1. **Watches and mutes are shared** at first: a word the owner mutes is muted for everyone.
2. **There is one administrator, the owner.** The household's version allows several.
3. **The proxy header (step 6) waits** until accounts have been out for a release. A mistake there lets anyone in,
   but the household signs in this way and can't switch over without it.
4. **A reader away for 7 days is paused**, the owner never.
