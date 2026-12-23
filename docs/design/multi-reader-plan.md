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

## The idea: everyone has a complete NewsNest of their own

```
config/                  the owner's files, exactly as today
data/newsnest.db         the owner's database, exactly as today
data/accounts.db         names, passwords, logins, AI access (made when the first reader is added)
config/readers/<id>/     config.yaml, interests.md, seed_examples.md of that reader
data/readers/<id>/       newsnest.db of that reader
```

Every reader has their own feeds, sections, muted and watched words, language, place, interests and reading. Only
three things are shared: **the download** of a feed several people follow, **the owner's key points** where they fit,
and **the server's AI key** for those who may use it.

The app finds all its files through two functions, `config_dir()` and `data_dir()`. When those answer for the right
reader, the rest of the app works unchanged, the Settings pages included.

**Why not share the feeds?** An earlier version did: everyone got the owner's feeds and could switch them off.

- The owner's feeds can be private: a home server, or a paid newsletter with a secret in its address. Sharing by
  default would show them to everyone.
- Renaming or deleting a section would have to change every reader's database.
- It needed a second set of rules: shared, switched off, own, and shared later.

What is lost: a feed the owner adds doesn't reach the others by itself.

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
| Key points | Written once for everyone | Copied from the owner where possible |

## What the prototype showed

About 115 changed lines on a copy of the app, run for 10 to 13 simulated hours with 10 feeds, fake sites and a fake
AI. Compared with today's code:

| Check | Result |
|---|---|
| No readers added | Database, AI prompts and downloads identical |
| Two readers added | The owner's whole database and prompts identical |
| A reader with other feeds, sections and words, against their own separate NewsNest | Articles, stories, scores, labels and ratings identical |
| Feed downloads for three people | 370 shared ones, the same as for one, plus 40 for a feed only one of them has |
| Key points for three people | 275 calls and 24 small ones, instead of 325 with three separate apps |
| The owner has a feed on the home network, a reader types the same address | The reader gets nothing |
| A reader joins later | The owner's database identical, 277 downloads instead of 270. One of the reader's 213 stories not there yet |
| A reader's database is destroyed while running | The owner and the other reader identical |
| Server's key, own key and no AI side by side | Each call used the right key, and every limit held |
| Today's release opens the owner's files afterwards | Works, still layout 19 |
| 102 page requests as three people | Nobody's text on someone else's page |
| All 27 form actions as one reader, Settings included | The others' databases, `config.yaml` and profiles untouched |
| The app's own 383 tests | Pass, after telling the tests and the demo that they act as the owner |

## Design

**Who is it for.** One place decides which reader a request or a turn of the scheduler is for: that gives the
database, the settings and the profile files. **It has no default.** Code that forgets it stops with an error and never
falls back to the owner. The prototype found four such places: the demo and three background threads.

**Accounts live in their own file.** The owner's database gets no new table, so its layout number doesn't change and
the release before can still open it. That release ignores the new files.

**Downloading.** Each reader's turn is today's turn, with their own schedule. A feed someone fetched a moment ago isn't
downloaded again: the next reader gets the same copy.

- **The owner never gets a copy**, and always asks the site as today. So readers can't change the owner's news.
- The copy is kept in memory only. After a restart a feed may be downloaded once more.
- A reader who has an older version takes the new copy at once, so everyone's schedule falls into step.
- The public-addresses check (below) comes before the copy, or a reader could read the owner's home feeds.
- An error in one reader's turn is logged and skipped. The others carry on.

**Settings.** Each reader's `config.yaml` has today's format, with **no new keys**. The parts about the AI service,
budget and network come from the owner's file, unless the reader uses their own key. The day the budget counts by is the
owner's. Menus are in English for everyone, and headlines stay in the article's language.

**A new reader** goes through the same first-run setup as a new install. The owner can offer some of their
own feeds to start with: they tick which ones, from a list that shows the full addresses, and nothing is ticked at
first. NewsNest can't tell which addresses hold a secret.

**Updates.** Each database is updated and backed up on its own. If a reader's update fails, only that reader is locked
out, with a message.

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

**Limits on feeds.** Each reader has a maximum number of feeds, and a limit on size and time for each, so one can't hold
up the others. A failing feed is shown to its reader only: it never raises the owner's banner or turns `/health` to
degraded. The owner runs the server and can see every reader's files. The page says so.

**Roles.** Every reader manages their own feeds, sections, words and profile. The owner also manages the server's AI,
the network settings, status, backup and readers. Every route is marked public, reader or owner; an unmarked one is
refused, and a test goes through all of them.

**AI.** The owner's turn comes first, with exactly today's calls. Then each reader gets a turn.

- Scoring runs once per reader, because interests differ. It costs about the same for each.
- Key points: a reader gets a copy of the owner's when both follow the same feed address, in the same language. Their own
  "For you" line comes from a small batched call. Otherwise the reader's own call writes both, as today.
- Knowing a link isn't enough to get a copy, or a reader could look up texts from the owner's private feeds.
- The owner never gets a copy, and readers never copy from each other. The owner's interests are in the prompt that
  wrote a copied text. The prompt asks for facts only, and the "For you" line isn't copied.
- A reader away for 7 days is paused, to save AI calls. The owner never is.

**Which AI key.** Two people decide, each about their own money:

| Who | Decides |
|---|---|
| The owner, for each reader | May they use the server's key? No, or yes up to an amount per day |
| The reader | Server's key (if allowed), their own key, or no AI |

- The owner must answer when adding a reader. Nothing is filled in, because it spends the owner's money.
- **Never switch by itself.** When a reader's own key fails or reaches its limit, their stories stay unscored with a
  message. Falling back to the server's key would spend the owner's money without asking.
- No AI means newest first, with no key points.
- `budget.daily_usd` stays the hard limit for everyone on the server's key together. A reader with their own key has
  their own budget and doesn't count towards it. They can also choose their own model.
- Each database already records its own AI calls, so **Settings → Readers** can show what each reader cost.
- A reader who reaches their limit stops only their own AI. The owner sees no banner for it. The page warns when the
  limits leave too little of the total for the owner.
- Limits are in dollars, so they do nothing for a free local model.
- Own keys work with a fixed list of services. Other addresses stay the owner's, or a reader could reach into the home
  network. A key is stored in `accounts.db`, never shown again and left out of every download. It isn't hidden from
  whoever runs the server, and the page says so.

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
- **Copies of feeds and key points** only after the check above, and only for the same feed address.

## Steps

Each is one pull request that is safe to ship alone.

| # | Pull request | What users notice |
|---|---|---|
| 0a | `fix/ai-offline-retries` ([#103](https://github.com/Lucifix/newsnest/issues/103)), any time | Stories survive an AI outage |
| 0b | `fix/failed-backups` ([#104](https://github.com/Lucifix/newsnest/issues/104)), any time | A full disk can't push out good backups |
| 1 | `refactor/reader-context`: one place says who it's for, always the owner | Nothing |
| 2 | `refactor/reader-turns`: a turn for each reader, one download, copied key points, total budget | Nothing |
| 3 | `feature/reader-accounts`: names, login, roles, setup, server's key or no AI, backup, the leaks above | **Settings → Readers** |
| 4 | `feature/reader-ai-keys`: readers can use their own AI key | **My AI key** for each reader |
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
| [Jellyfin](https://github.com/jellyfin/jellyfin) | One shared library, watched state per user | Different: news feeds are personal |
| | The last administrator can't be removed | The owner can't be removed |
| | Can disable an account after wrong passwords | Slows down instead, so nobody gets locked out |

None of them scores with AI, so the limits and copied key points have no example to follow.

## Not yet proven

- Real feeds, a real AI and a real database. The prototype used made-up ones.
- Speed and disk use with several readers on a Raspberry Pi. In the prototype the slowest turn of the scheduler took
  about three times as long with three people, on a fast machine.
- Login, setup for a new reader, storing keys, and the service worker: designed here, not built.
- People reading while the scheduler runs, with several readers.
- The new address check against real public sites: only that it blocks private ones was tried.

## Not in this plan

- Translating the interface. It's a separate topic with its own decision.
- A public service for strangers: no sign-up page, email or abuse protection.
- Moving the household's own version over. It keeps all readers in one database, so it needs a script that splits it.
  Their layout is numbered 22. Before NewsNest's own layout gets to 20, it must learn to refuse such a database, or it
  would open it without a word.

## Decided

- Everyone has their own database, feeds, sections and settings.
- Muted and watched words, language of the AI's texts, country and city are each reader's own.
- The server's AI key with a daily limit per reader comes first (step 3), own keys right after (step 4).

## Decisions to confirm

1. **There is one administrator, the owner.** The household's version allows several.
2. **The proxy header (step 5) waits** until accounts have been out for a release. A mistake there lets anyone in, but
   the household signs in this way and can't switch over without it.
3. **A reader away for 7 days is paused**, the owner never.
