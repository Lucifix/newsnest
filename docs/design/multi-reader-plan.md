# Several readers on one NewsNest

Status: planned, nothing built. From [issue #100](https://github.com/Lucifix/newsnest/issues/100), where a household ran
its own version with three readers. Tried with throwaway prototypes and reviewed by a second Claude session on 23
December 2026.

## Problem

Today a household needs one NewsNest per person, and each downloads the same feeds. One instance should serve several
people, each with their own feeds, interests, ratings and ranking.

**Two rules come before the feature:**

1. An install that never adds a reader must not notice. Same feed, same AI calls and cost, same login, same files.
2. Adding readers must not change the owner's news, slow it down or use up the owner's AI budget.

Every merge to `main` publishes `latest`, and many installs follow it. So every step must be safe to ship alone, and
"add a reader" can't appear until nothing leaks between readers.

## The idea: everyone has a complete NewsNest of their own

```
config/                  the owner's files, exactly as today
data/newsnest.db         the owner's database, exactly as today
data/accounts.db         names, passwords, logins, AI access (made when the first reader is added)
config/readers/<id>/     config.yaml, interests.md, seed_examples.md of that reader
data/readers/<id>/       newsnest.db of that reader
```

Every reader has their own feeds, sections, muted and watched words, language, place, interests and reading. Only two
things are shared: **the download** of a feed several people follow, and **the server's AI key** for those who may use it.

The app finds its files through two functions, `config_dir()` and `data_dir()`. When those answer for the right reader,
the rest of the app works unchanged, the Settings pages included.

**Why not share the feeds?** The owner's feeds can be private: a home server, or a paid newsletter with a secret in its
address. Sharing by default would show them to everyone. What is lost: a feed the owner adds doesn't reach the others by
itself.

**Why not one shared database?** That was the proposal in the issue and the first version of this plan. It moves 22
columns out of `items` and adds a reader to about 150 lines of SQL.

| | One shared database | One per reader |
|---|---|---|
| The owner's database | Rebuilt once, for every install | Untouched |
| Going back to the release before | Only by restoring a backup | Works |
| A forgotten filter in the code | Shows someone else's reading | Can't happen: it isn't in that file |
| Readers' own feeds | Changed the owner's feed when tried | Can't touch the owner's |
| Removing a reader | Delete rows in many tables | Delete two folders |
| Disk | About 10% more, plus little per reader | One full copy per reader (about 90 MB for 50,000 articles) |
| Key points | Written once for everyone | Each reader's own. Sharing 50 of them would save about 4 cents with the default model |

## What the prototype showed

About 140 changed lines on a copy of `main` (288e585), run for 10 simulated hours with 10 feeds, fake sites and a fake
AI, and compared with `main` itself:

| Check | Result |
|---|---|
| No readers added | Database, AI prompts and downloads identical |
| Two readers added | The owner's whole database and prompts identical |
| The same, with a budget so small that the owner reaches it | Still identical |
| A reader with other feeds, sections and words, against their own separate NewsNest | Articles, stories, scores, key points and AI calls identical |
| Feed downloads for three people | 277 shared ones, the same as for one, plus 30 for a feed only one of them has |
| A reader's turn is stuck | The owner's next 20 turns ran normally |
| A limit of $0.12: one very long answer, then ten requests at once | $0.121 both times. Today's check lets one such answer cost $0.33 |
| `main` opens the owner's files afterwards | Works |
| 102 page requests as three people | Nobody's text on someone else's page |
| 27 of the 29 form addresses, sent as one reader | The others' databases, `config.yaml` and profiles untouched |
| The app's own 455 tests | Pass, after telling the tests and the demo that they act as the owner |

An earlier prototype on the version before also showed: a reader's database destroyed while running doesn't affect the
others, a reader who joins later gets their stories and causes few extra downloads (277 instead of 270), and a reader
who types the address of the owner's home feed gets nothing.

## Design

**Who is it for.** One place decides which reader a request or a turn is for. **It has no default.** Code that forgets it
stops with an error and never falls back to the owner. The scheduler, startup, the command-line tools, the demo and three
background threads ("Fetch everything now", the feed check, the catalog icons) have to say it themselves.

**Two jobs.** The owner's work stays one job with its own lock, exactly as today. All other readers share a second job.

- Today everything shares one lock. With readers in it, one slow site or AI would stop the owner's news, and after 5
  minutes show the red banner.
- The readers' job starts when the owner's turn ends, or after 5 minutes if that one is stuck. When it ran first in the
  prototype, feeds were downloaded twice (577 instead of 307).
- Each reader's turn has a time limit. When the AI can't be reached, that reader's AI work stops for this turn.
- An error in one reader's turn is logged and skipped. A reader's failing feed never raises the owner's banner or turns
  `/health` to degraded.

**Downloading.** A feed someone fetched a moment ago isn't downloaded again: the next reader gets the same copy.

- The owner never gets a copy, and always asks the site as today. So readers can't change the owner's news.
- A copy is shared only for exactly the same address, and only if every address on the way to it was public. An owner's
  feed that redirects to a home server is never shared. `normalize_url` is not good enough here: it drops parts that can
  hold a secret.
- The pause between requests to one site, and a site's "come back later", count across both jobs for readers. Otherwise
  their feeds could get the owner's address blocked.
- Copies are kept in memory only. A reader with an older version takes the new copy at once.
- Each reader has a maximum number of feeds.

**One safe way to download.** Everything a reader can start goes through one web client: feeds, links inside feeds
(for key points), Missed this, icons, the feed finder and the check of new Discover and OPML feeds.

- It allows public addresses only, checked on the address actually connected to, on every redirect. Checking first and
  connecting later can be tricked (tried), and `64:ff9b::c0a8:101`, a home address in disguise, counts as public today
  (tried).
- It has a limit on size and on total time. Today's timeout only counts silence: a page sending one byte per second is
  never stopped (tried).
- It uses a private part of httpx, so a test has to guard it. With an outgoing proxy it can only check the name.
- A test fails when code that runs for a reader makes any other client.
- Home devices with a public IPv6 address can't be recognised. The docs must say so.
- The owner's own feeds may still point at home servers.

**Settings.** Each reader's `config.yaml` has today's format, with **no new keys**. These always come from the owner's
file, whatever the reader's says: `ai`, `budget`, `http`, and from `scoring`: `model`, `profile_model`, `effort`,
`batch_size`, `min_batch`, `max_wait_minutes`. With their own AI key, a reader has their own `ai`, `budget` and models.
Today one form saves the budget together with language and place, so it must be split. Menus are in English for everyone,
and headlines stay in the article's language.

**A new reader** goes through the same first-run setup as a new install. The owner can offer some of their own feeds to
start with: they tick which ones, from a list that shows the full addresses, and nothing is ticked at first.

**Updates.** Each database is updated and backed up on its own. If a reader's update fails, only that reader is locked
out, with a message.

**Login.** The owner's password stays `NEWSNEST_PASSWORD`, and the session cookie is worked out as today, so nobody is
logged out by the update. Other readers get a name and a password. The login page asks for a name only when there is
more than one reader, and an empty name still means the owner.

- **The owner's cookie is checked first, without opening `accounts.db`.** If that file is broken, missing or from a newer
  release, readers are locked out and the owner carries on. It has its own layout number.
- Reading it and working out passwords must not run in the async code, or one slow login freezes the app for everyone.
- Passwords: scrypt with one of the settings OWASP lists (2^15, r=8, p=3: 32 MB), one at a time. Python needs `maxmem`
  raised for it. The owner's password doesn't go through that queue.
- Sessions: a random token per device, valid for a year like the owner's. Only its hash is stored, so a copied backup
  can't be used to log in. "Log out everywhere" ends all of them, and so does a new password.
- Wrong passwords slow down further tries for that name **from that network address**. A device that logged in before
  skips the wait, and the queue is short. So an attacker can't keep the real person out.
- An unknown name and a wrong password get the same answer, after the same time.
- Login refuses a form only when the browser itself says it comes from another site (`Sec-Fetch-Site: cross-site`).
  Comparing addresses would lock out people behind some reverse proxies.
- Logging out becomes a button (POST), so a link can't log someone out.
- A reader's id is random and never used again.

**Forgotten password.** NewsNest doesn't send mail. The owner sets a new password in **Settings → Readers**, which logs
that reader out everywhere. Readers can change their own name and password, after typing the current password. An owner
who forgets theirs changes `NEWSNEST_PASSWORD` on the server, as today.

**Two people on one browser.** Stories are numbered from 1 in every database, so an old tab of one person could mark a
different story for the next. Every page carries its reader's id, and actions from another reader's page are refused.
Login and logout clear the offline pages, the filter and swipe cookies and the browser's storage.

**Roles.** Every reader manages their own feeds, sections, words and profile. The owner also manages the server's AI, the
network settings, status, backup and readers. Every route is marked public, reader or owner, `/docs` and `/openapi.json`
too. An unmarked one is refused, and a test goes through all of them and all Settings actions. `/health` gives its
details to the owner only. The owner runs the server and can see every reader's files. The page says so.

**Which AI key.** Two people decide, each about their own money:

| Who | Decides |
|---|---|
| The owner, for each reader | May they use the server's key? No, or yes up to an amount per day |
| The reader | Server's key (if allowed), their own key, or no AI |

- The owner must answer when adding a reader. Nothing is filled in, because it spends the owner's money.
- **Readers' limits come on top of the owner's budget.** `budget.daily_usd` stays the owner's alone, so readers can't use
  it up. The page shows the most that can be spent in a day: the owner's budget plus all limits.
- **A reader's limit must really hold.** Before each call its highest possible cost is set aside, and the answer may only
  be as long as the rest of the limit pays for. Today's check assumes 4,000 tokens, while calls allow 16,000. The owner's
  own calls keep today's check.
- A profile draft uses the expensive model. With a small limit it can fail, so the page suggests an amount that is enough.
- **Never switch by itself.** When a reader's own key fails or reaches its limit, their stories stay unscored with a
  message. Falling back to the server's key would spend the owner's money without asking.
- No AI means newest first, with no key points.
- Limits are in dollars, so they do nothing for a free local model. There the time limit per turn helps.
- Own keys work with a fixed list of services. The key, address and organisation are always passed on: left out, both AI
  libraries quietly take the owner's from the environment (tried). An empty key is refused.
- An own key is stored in `accounts.db` and never shown again. It isn't hidden from whoever runs the server.

**A reader away for 7 days** isn't scored until they come back, to save AI calls. Their feeds are still collected, so
nothing is lost. The owner's scoring never pauses.

**Backup.** With readers, the download is one file with all databases, `config/` and the profiles. It contains
everyone's reading and password hashes, so it is for the owner only. AI keys are left out and have to be typed in again
after a restore. The automatic copies in `backups/` do contain them. Each reader may download their own data, also before
they are removed. `docs/install.md` must explain restoring everything and restoring one reader.

**Disk.** A reader's database is as big as the owner's: about 90 to 130 MB for 50,000 articles, and up to four times
that with the three upgrade copies. Articles are never deleted, as today. **Settings → Readers** shows the size.

## Steps

Each is one pull request that is safe to ship alone. The fixes that came out of planning,
[#103](https://github.com/Lucifix/newsnest/issues/103) and [#104](https://github.com/Lucifix/newsnest/issues/104), are
merged.

| # | Pull request | What users notice |
|---|---|---|
| 1 | `fix/download-limits`: the safe web client, and generous size and time limits for every download | A stuck site no longer stops all news |
| 2 | `refactor/reader-context`: one place says who it's for, always the owner | Nothing |
| 3 | `feature/logout-button`: logout by button, offline pages cleared, a role on every route | **Log out** is a button |
| 4 | `refactor/reader-turns`: the second job, shared downloads, limits that hold. Nobody uses it yet | Nothing |
| 5 | `feature/reader-accounts`: names, login, setup, server's key or no AI, backup | **Settings → Readers** |
| 6 | `feature/reader-ai-keys`: readers can use their own AI key | **My AI key** for each reader |
| 7 | Optional: sign-in by a trusted proxy header | Off by default |

No step changes the owner's database, so none needs a waiting period, and going back to an older release keeps working.
Before step 5 ships, all checks run on a copy of the maintainer's real database.

## How we prove nothing changed

The prototype's checks become tests, and each step must pass them:

- **The owner.** With and without readers, also with a tiny budget: same database, prompts, downloads and `/health`.
- **A reader** gets what their own separate NewsNest would get.
- **No leaks.** Fill readers with different marked text, request every page as each, and fail if someone else's text
  appears. Do every action as one, all Settings actions included, and check that the other files didn't change.
- **Failure.** Break, lock or delete one reader's database, then `accounts.db`. Hang a site and the AI. The owner carries
  on each time.
- **Limits.** Long answers and many requests at once never pass a reader's limit.
- **Going back.** The release before opens the owner's files after readers were added.
- **Existing sessions.** A cookie from the release before still works after the update.

## Checked against other apps

Read in their code and docs on 23 December 2026, plus the OWASP pages on
[passwords](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html),
[sessions](https://cheatsheetseries.owasp.org/cheatsheets/Session_Management_Cheat_Sheet.html) and
[login](https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html).

| | How they do it | Here |
|---|---|---|
| [FreshRSS](https://github.com/FreshRSS/FreshRSS) | Feeds and articles stored separately per user | The same |
| | Local addresses blocked by default since 1.30 | The same for readers other than the owner |
| | A user's feed could fake the proxy login header (CVE-2025-46341) | Step 7 must be tested against this |
| [Miniflux](https://github.com/miniflux/v2) | Feeds and articles copied per user | The same |
| | Only the hash of a session is stored | The same |
| | Checks for private addresses when connecting | The same |
| [Jellyfin](https://github.com/jellyfin/jellyfin) | One shared library, watched state per user | Different: news feeds are personal |
| | The last administrator can't be removed | The owner can't be removed |
| | Can disable an account after wrong passwords | Slows down instead, so nobody gets locked out |

None of them scores with AI, so the money limits have no example to follow.

## Not yet proven

- Real feeds, a real AI and a real database. The prototype used made-up ones.
- Speed, memory and disk use with several readers on a Raspberry Pi.
- Login, setup, storing keys, backup and the offline pages: designed here, not built.
- Several people reading while both jobs run.
- The safe web client against real public sites: only that it blocks private ones was tried.

## Not in this plan

- Translating the interface. It's a separate topic with its own decision.
- A public service for strangers: no sign-up page, email or abuse protection.
- Moving the household's own version over. It keeps all readers in one database, so it needs a script that splits it, and
  it signs in through a proxy (step 7). They should hear early that neither is in the first version. Their database layout
  is numbered 22. Before NewsNest's own layout gets to 20, it must learn to refuse such a database, or it would open it
  without a word.

## Decided

- Everyone has their own database, feeds, sections and settings.
- Muted and watched words, language of the AI's texts, country and city are each reader's own.
- The owner chooses who may use the server's AI key and up to how much. Readers can also use their own key, or none.

## Decisions to confirm

1. **Readers' AI limits come on top of the owner's budget**, not out of it.
2. **There is one administrator, the owner.** The household's version allows several.
3. **The proxy header (step 7) waits** until accounts have been out for a release. A mistake there lets anyone in, but
   the household signs in this way and can't switch over without it.
4. **A reader away for 7 days isn't scored** until they return, the owner always is.
