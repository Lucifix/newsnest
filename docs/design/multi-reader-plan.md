# Several readers on one NewsNest

Status: planned, nothing built. A throwaway prototype was tried on 23 December 2026 (results below). From
[issue #100](https://github.com/Lucifix/newsnest/issues/100), where a household ran its own version with three readers.

## Problem

Today a household needs one NewsNest per person. Each downloads the same feeds. One instance should download once
and give each person their own interests, ratings, read state and ranking.

**The rule that comes before the feature: an install that never adds a reader must not notice.** Same feed, same AI
calls and cost, same login, same files. And adding a reader must not change the owner's news.

Every merge to `main` publishes `latest`, and many installs follow it. So every step must be safe to ship alone, and
"add a reader" can't appear until nothing leaks between readers.

## The idea: one database per reader

```
data/newsnest.db                  the owner, exactly as today
data/accounts.db                  names, passwords, logins, limits (made when the first reader is added)
data/readers/<id>/newsnest.db     one per reader, same layout as the owner's
config/                           the owner's files, exactly as today
config/readers/<id>/              interests.md and seed_examples.md of that reader
```

Each reader's database is a normal NewsNest database. Nearly every function is already handed the database to work
on, so ranking, search, drift, ratings and the rest don't change.

**Why not one shared database?** That was the proposal in the issue and the first version of this plan. It moves 22
columns out of `items` and adds a reader to about 150 lines of SQL.

| | One shared database | One per reader |
|---|---|---|
| The owner's database | Rebuilt once, for every install | Untouched |
| Going back to the release before | Only by restoring a backup | Works |
| A forgotten filter in the code | Shows someone else's reading | Can't happen: it isn't in that file |
| Readers' own feeds | Changed the owner's feed when tried | Only in that reader's file |
| Removing a reader | Delete rows in many tables | Delete two folders |
| Disk | About 10% more, plus little per reader | One full copy per reader (about 90 MB for 50,000 articles) |
| Key points | Written once for everyone | Copied from the owner where possible |

## What the prototype showed

About 140 changed lines on a copy of the app, run for 25 simulated hours with 10 feeds, one source on trial, fake
sites and a fake AI. Compared with today's code:

| Check | Result |
|---|---|
| No readers added | Database, AI prompts and downloads identical |
| Two readers added | The owner's whole database and prompts identical |
| Each reader against their own separate NewsNest | Articles, stories, scores, labels and ratings identical |
| Feed downloads for three people | 692, the same as for one (three separate apps: 2,042) |
| Key points for three people | 440 calls and 49 small ones (three separate apps: 534) |
| A reader adds a feed, another switches one off | The owner's database identical |
| A reader's database is destroyed while running | The owner and the other reader identical |
| A reader joins later | Same articles and scores as an app started then. The owner loses nothing |
| Total budget $1.00, one reader limited to $0.10 | $0.999 and $0.956 on the two days; that reader $0.084 and $0.075 |
| Today's release opens the owner's files afterwards | Works, still layout 19 |
| 102 page requests as three people | Nobody's text on someone else's page |
| All 27 form actions as one reader (11 changed that reader's data) | The others' databases and profiles untouched |
| The app's own 383 tests | Pass, after telling the tests and the demo that they act as the owner |

## Design

**Who is it for.** One place decides which reader a request or a turn of the scheduler is for: that gives the
database, the profile files and the settings. **It has no default.** Code that forgets it stops with an error and never
falls back to the owner. The prototype found four such places: the demo and three background threads.

**Accounts live in their own file.** The owner's database gets no new table, so its layout number doesn't change and
the release before can still open it. That release ignores the new files.

**Downloading.** Shared feeds are fetched on the owner's schedule, as today. The result is stored in the owner's
database first, then in each reader's, with the same code.

- Sites are asked "only if changed" when everyone who follows the feed has the same version. If a reader is behind (new,
  back from a pause, or their last write failed), the feed is downloaded in full and they catch up.
- An error in one reader's database is logged and skipped. The others carry on.
- Adding a reader makes the feeds download once straight away, so the owner gets that round a little early.

**Settings.** A reader sees the shared `config.yaml` with their own settings on top:

- feeds they added, and shared feeds they switched off
- **muted, always-shown and watched words**, which start empty. A word the owner mutes is muted only for the owner.
- **language of the AI's texts, country and city**, which start as the owner's
- score limit, calibration mode, read on scroll and follow lately

The last three groups never touch the owner's news. Tried with one reader in German and living in Graz, and with
different words for each: the owner's database stayed identical both times. The day the budget counts by stays the
owner's. Menus are in English for everyone, and headlines stay in the article's language.

**No new keys in `config.yaml`**, because older releases reject keys they don't know. Readers never write to it.

**What the owner does for everyone** must reach every database: renaming, moving or deleting a section, and later
database updates and regrouping. Each database is updated and backed up on its own. If a reader's update fails, only
that reader is locked out, with a message.

**Sources on trial** stay the owner's at first.

**Login.** The owner's password stays `NEWSNEST_PASSWORD`, and the session cookie is worked out as today, so nobody is
logged out by the update. Other readers get a name and a password. The login page asks for a name only when there is
more than one reader, and an empty name still means the owner.

- Passwords: scrypt from the standard library with one of the settings OWASP lists (2^15, r=8, p=3: 32 MB). One is
  worked out at a time, or a few logins at once could use up a small server's memory.
- Sessions: a random token per device. Only its hash is stored, so a copied backup can't be used to log in. A new
  password ends that reader's other sessions.
- Wrong passwords slow down further tries for that name, also when many are sent at once. They never lock the account:
  then anyone could lock others out.
- An unknown name and a wrong password get the same answer, after the same time.
- Logging out becomes a button (POST), so a link can't log someone out. Login refuses forms sent from other sites.
- A reader's id is random and never used again.

**Forgotten password.** NewsNest doesn't send mail. The owner sets a new password in **Settings → Readers**, which logs
that reader out everywhere. Readers can change their own, after typing the current one. An owner who forgets theirs
changes `NEWSNEST_PASSWORD` on the server, as today.

**Own feeds.** Every reader can add RSS feeds. They are stored only in that reader's database.

- They are fetched after the shared feeds, with a limit on time, size and number of feeds, so a slow one can't hold up
  the owner's news. Two readers with the same feed each download it.
- An address that is already shared isn't added again. If the owner shares it later, the reader's own one stops.
- One that fails is shown to its reader only. It never raises the owner's banner or turns `/health` to degraded.
- The owner can see and remove readers' feeds. The add form says so.

**Roles.** The owner manages the shared feeds, settings, AI, status, backup and readers. Other readers get the feed,
their own profile and their own feeds. Every route is marked public, reader or owner; an unmarked one is refused, and a
test goes through all of them.

**AI.** The owner's turn comes first, with exactly today's calls. Then each reader gets a turn.

- Scoring runs once per reader, because interests differ. It costs about the same for each.
- Key points: when the owner already has them for the same article **in the reader's language**, a reader gets a copy,
  and their own "For you" line from a small batched call. Otherwise the reader's own call writes both, as today. **The
  owner never gets a copy**, so readers can't change the owner's texts.
- Readers never copy from each other. The owner's interests are in the prompt that wrote a copied text. The prompt
  asks for facts only, and the "For you" line isn't copied.
- A reader away for 7 days is paused, to save AI calls. The owner never is.

**Who pays.** There is one AI key, the owner's.

- `budget.daily_usd` stays the hard limit for everyone together, added up over all databases.
- The owner gives each other reader a daily limit inside it. 0 means no AI: that reader's feed is newest first.
- Each database already records its own AI calls, so **Settings → Readers** can show what each reader cost.
- A reader who reaches their limit stops only their own AI. The owner sees no banner for it.
- The page warns when the limits leave too little of the total for the owner.
- Limits are in dollars, so they do nothing for a free local model.
- Later, if asked for: a reader's own key. That needs its own design, because keys are only in the server's environment
  today. Custom AI addresses stay the owner's, or a reader could reach into the home network.

**Backup.** Today's download holds only the owner's database. With readers it must offer everything in one file, and
`docs/install.md` must explain restoring one reader. Each reader may download their own.

## Leaks to close before a second reader can log in

- **Offline pages.** The service worker keeps the last 30 pages and shows them when the server can't be reached. They
  must be cleared on login and logout, along with the filter and swipe cookies and the browser's storage.
- **Addresses inside the home network.** A reader could make NewsNest open them in three ways: a feed, a link inside a
  feed (tried: writing key points opened a page on the server itself and read it), and Missed this. For readers other
  than the owner these need a public-addresses-only check, on every redirect too. Icons already have one. The owner's
  feeds stay as they are, because some point at home servers on purpose.
- **That check itself.** The feed finder and icons look up the address, then the connection looks it up again. A site
  that changes its answer in between gets through (tried: it does). The check must be made on the address actually
  connected to, as Miniflux does. Tried: it can be done without a new dependency. With an outgoing proxy the proxy does
  the lookup, so there it stays a check on the name.
- **Icons.** Shared icons come from the owner's database. `/icon/{source_id}` must not show or confirm another reader's
  own feeds.

## Steps

Each is one pull request that is safe to ship alone.

| # | Pull request | What users notice |
|---|---|---|
| 0a | `fix/ai-offline-retries` ([#103](https://github.com/Lucifix/newsnest/issues/103)), any time | Stories survive an AI outage |
| 0b | `fix/failed-backups` ([#104](https://github.com/Lucifix/newsnest/issues/104)), any time | A full disk can't push out good backups |
| 1 | `refactor/reader-context`: one place says who it's for, always the owner | Nothing |
| 2 | `refactor/reader-turns`: one download stored for several readers, a turn for each, total budget | Nothing |
| 3 | `feature/reader-accounts`: names, login, roles, limits, backup, the leaks above | **Settings → Readers** |
| 4 | `feature/reader-feeds`: own feeds, and switching off shared ones | **My feeds** for each reader |
| 5 | Optional: sign-in by a trusted proxy header | Off by default |

No step changes the owner's database, so none needs a waiting period or a special release.

## How we prove nothing changed

The prototype's checks become tests, and each step must pass them:

- **The owner.** The same feeds with and without readers give the owner the same database, prompts, downloads and
  `/health`.
- **A reader** gets what their own separate NewsNest would get.
- **No leaks.** Fill readers with different marked text, request every page as each, and fail if someone else's text
  appears. Do every action as one, and check that the other databases didn't change.
- **Failure.** Break or lock one reader's database: everyone else carries on.
- **Limits.** One reader reaching theirs leaves the others' scoring running, and the total is never passed.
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
| | A user's feed could fake the proxy login header (CVE-2025-46341) | Step 5 must be tested against this |
| [Miniflux](https://github.com/miniflux/v2) | Feeds and articles copied per user | The same |
| | Only the hash of a session is stored | The same |
| | Checks for private addresses when connecting | The same |
| [Jellyfin](https://github.com/jellyfin/jellyfin) | One shared library, watched state per user | Shared feeds, own state |
| | The last administrator can't be removed | The owner can't be removed |
| | Can disable an account after wrong passwords | Slows down instead, so nobody gets locked out |

None of them scores with AI, so the limits and copied key points have no example to follow.

## Not yet proven

- Real feeds, a real AI and a real database. The prototype used made-up ones.
- Speed and disk use with several readers on a Raspberry Pi. In the prototype the slowest turn of the scheduler took
  about three times as long with three people, on a fast machine.
- Login, limits per reader in the settings, and the service worker: designed here, not built.
- Moving or deleting a section with several readers, and people reading while the scheduler runs.
- The new address check against real public sites: only that it blocks private ones was tried.

## Not in this plan

- Translating the interface. It's a separate topic with its own decision.
- A public service for strangers: no sign-up page, email or abuse protection.
- Moving the household's own version over. It keeps all readers in one database, so it needs a script that splits it.
  Their layout is numbered 22. Before NewsNest's own layout gets to 20, it must learn to refuse such a database, or it
  would open it without a word.

## Decided

- One database per reader.
- Readers can add their own feeds.
- Muted and watched words, language of the AI's texts, country and city are each reader's own.
- One AI key, the owner's, with a daily limit per reader. Own keys may come later.

## Decisions to confirm

1. **There is one administrator, the owner.** The household's version allows several.
2. **The proxy header (step 5) waits** until accounts have been out for a release. A mistake there lets anyone in, but
   the household signs in this way and can't switch over without it.
3. **A reader away for 7 days is paused**, the owner never.
