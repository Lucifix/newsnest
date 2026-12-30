# Several users on one NewsNest

Status: all three steps are built on the branch `feature/multi-user` and not merged. Still open: trying it on a copy of
the maintainer's real database, on a Raspberry Pi, and with real AI keys. From [issue #100](https://github.com/Lucifix/newsnest/issues/100). Rewritten on 30
December 2026: the AI key is no longer shared, which removes most of the complicated parts.

## In short

- The owner adds a user with a name and a password, and is the only admin.
- Each user has their own feeds, interests, ratings, saved stories and settings.
- Each user enters their own AI key, for Claude or OpenAI. Without one they see the newest stories first. **The owner's
  key is never used for anyone else.**
- Nobody can see or change another user's news. The owner runs the server, so they can open every file on it.
- An install that never adds a user doesn't change: same news, cost, login and files.

| Step | What | What people notice |
|---|---|---|
| 1 | Prepare the code | Nothing |
| 2 | Protect the home network, and keep slow users away from the owner's news | Nothing |
| 3 | Users, login, own AI keys, backup | **Settings → Users** |

**Everything is built on one separate branch, `feature/multi-user`.** `main`, and so `latest`, gets it in one merge, after
the maintainer has tried the finished product on a copy of their real database. Fixes from `main` are merged into the
branch along the way.

**Not in the first version:** sign-in through a proxy, and a local AI server for users. Maybe later, if more people ask.
The household in #100 needs the first one to switch without a second login. A tool to move their database isn't planned.

Everything below is for whoever builds it.

---

## Rules

1. **An install without users must not notice.** The final merge to `main` publishes `latest` to everyone at once, so
   this is checked after every step, not only at the end.
2. **Users must not change, slow down or stop the owner's news**, or spend the owner's AI money.
3. "Add a user" comes last, when everything else is in.
4. The owner's `config.yaml` gets no new keys and the owner's database no new layout. Going back a release keeps working.

## Files

```
config/, data/newsnest.db    the owner's, exactly as today
data/accounts.db             names, password hashes, logins, AI keys (made when the first user is added)
config/users/<id>/           config.yaml, interests.md, seed_examples.md
data/users/<id>/             newsnest.db, backups/
```

`<id>` is random and never used again. A new user starts from `config.example/` and the normal first-run setup, with a
fresh database.

Why a database each, and not one shared one: the owner's stays untouched, a forgotten filter can't show someone else's
reading, and removing a user means deleting two folders. FreshRSS and Miniflux also keep articles per user.
The price is disk: about 90 to 130 MB per 50,000 articles, and up to four times that with the upgrade copies.

Because each user has a complete `config.yaml` and database, `ai`, `budget`, `scoring`, status and AI costs are simply
their own. The existing code and pages work for them, and nothing is merged from the owner's file.

## Step 1: who the code works for

One place says who the code is working for, and `config_dir()` and `data_dir()` (`bootstrap.py`) answer for that user.

- A `ContextVar` holds the current user. The login middleware sets it, and the owner's folders come from the environment
  as today. In this step it is always the owner.
- **No default.** Reading it unset raises an error and never falls back to the owner.
- FastAPI passes it on to pages, dependencies, `asyncio.to_thread` and background tasks (tested). New threads don't get
  it. Set it by hand in:
  - the scheduler job, and startup (`migrate`, `_refile` in `lifespan`)
  - the three threads: `run_now` (`web.py`), `start_check_thread` (`discovery.py`), `start_icon_thread` (`catalog.py`)
  - command-line tools: `runner`, `spike`, `catalog --check`
  - `demo/build.py` and `tests/conftest.py`
- Public pages have no user. `/health` always answers for the owner and gives details only to the owner.
- These are one per app today and must be one per user: `_tick_lock`, `_manual_run`, `_check_lock`, `_warm_lock`.
- When a feed check ends, look again for feeds still on `checking`. Today a second import during a check hangs (tested).

## Step 2: safety

**A safe web client for users.** Everything a user can start uses it:

| What | Where today |
|---|---|
| Feeds | `fetchers/base.py` `make_client`, `http_get` |
| Article pages for key points | `summaries.py` `extract_article` |
| Missed this | `missed.py` |
| Check of new Discover and OPML feeds | `discovery.py` `check_pending`, which makes its own client |
| Feed finder, OPML links | `feedfinder.py` `finder_client` |
| Source and catalog icons | `icons.py`, `catalog.py` |

- **Public addresses only, checked on the address actually connected to**, for every redirect. Checking first and
  connecting later can be tricked (tested). Also refuse `64:ff9b::/96`, which can hide a home address and counts as
  public today (tested).
- **Limits:** 5 MB after unpacking and 30 seconds in total. Today's timeout counts only silence, so a page sending one
  byte per second is never stopped (tested). A page with more than 50,000 tags isn't read: 3 MB of short paragraphs took
  45 seconds (tested).
- The connection check needs a private part of httpx 0.28 (`_pool._network_backend`), so a test must guard it. A client
  with its own transport ignores `HTTPS_PROXY` (tested). With a proxy set, use a normal client and check the name only.
- A test fails when code running for a user makes any other client.
- Not solved: home devices with a public IPv6 address. Say so in the docs.
- The owner's feeds and icons keep today's client, because some feeds point at home servers on purpose. The feed finder
  uses the safe one for everyone: it already allowed only public addresses.

**Two jobs.** The owner's job and lock stay as today. A second job goes through the other users, one at a time.

- Each turn has a time limit (5 minutes), checked between feeds, articles and AI calls. Every round serves everyone.
- After `AIUnavailable`, skip the rest of that user's AI steps this turn. With today's settings a silent AI could hold a
  turn for about 15 minutes.
- Still to do in 3b: a 60 second timeout and no automatic retries for users' AI calls. Until then users have no AI.
- An error in one turn is logged and skipped. It never reaches the owner's banner or `/health`.
- "The scheduler has not run" shows after 5 minutes. For users use 30, since they wait for each other.

**Downloads aren't shared.** Each user fetches their own feeds. That is simpler, but means more requests from one home.

- Users' feeds are fetched at most every 30 minutes, and each user can have at most 100, feeds on trial included.
- The pause per site (`HOST_SPACING`) and a site's "come back later" (403, 429) are remembered for the whole app. Users
  wait for them. The owner's feeds never wait for a user.
- A site can still block the home address because of a user. That risk is accepted.

## Step 3: users

In four parts. The last one makes **Settings → Users** visible.

### 3a. accounts and login

**`accounts.db`** has its own layout number and migrations. Its files are readable by the app's user only (0600).

- `users`: id, name, name in lower case (unique), password hash and salt, created, last seen
- `sessions`: token hash, user id, created, last used
- `ai_keys`: user id, service, key

**The owner's login doesn't change:** `NEWSNEST_PASSWORD`, the same cookie, still logged in after the update. Check the
owner's cookie first, **without opening `accounts.db`**. If that file is missing, broken or from a newer release, users
can't log in and the owner carries on.

**Users:**

- The login page asks for a name only when there are users. The owner's is `admin`, which
  nobody else can have; an empty name is refused.
- Passwords: at least 8 characters, scrypt (2^15, r=8, p=3), one at a time. Python needs `maxmem` raised (tested).
- Sessions: a random token per device, valid for a year. Only its hash is stored. The token uses today's cookie name, so
  a device is logged in as one person only.
- Never read `accounts.db` or run scrypt directly in the `async` code: it would freeze the app for everyone.
- After 5 wrong passwords for a name from one network address, answer "try again later" for up to 30 seconds. Never lock
  an account. The owner's login keeps today's 1.5 second wait and never waits for scrypt.
- An unknown name gives the same answer, after the same time, as a wrong password.
- Don't compare `Origin` with `Host`: that can lock people out behind some reverse proxies. `SameSite=Lax` stays.

**Who may do what.** Almost everything belongs to the user. Only these are for the owner: Settings → Users, the full
backup, `/docs`, `/redoc` and `/openapi.json`. A test lists all routes and fails for one nobody has marked as public,
user or owner.

**Two people on one browser.** Only when there are users:

- The login page clears the offline pages (`newsnest-pages`), browser storage, and the filter, feed and swipe cookies.
- Stories are numbered from 1 in every database, so an old tab could mark the wrong story. Login sets a readable cookie
  with the user's id, and each page carries the id it was made for. `app.js` compares them before it sends anything and
  when the page is shown again, and reloads if they differ. (`sendBeacon` can't send a header, so the page must check.)

### 3b. own AI keys

- **Settings → AI key** for users: choose Claude or OpenAI, then enter, replace or remove the key. The page shows only
  that a key is set. Other services can come later.
- Models are picked from a short list per service, one for scoring and one for the profile, with a good default. The
  choice goes into the user's own `config.yaml` (`ai.provider`, `scoring.model`, `scoring.profile_model`).
- Changing the service also changes both models and needs a key for that service. A key is never sent to the other one.
- Every OpenAI model on the list needs a price, looked up when this is built. Without one it counts at Claude Opus rates
  and the daily budget runs out early. Use these prices **for users only**: in the shared `PRICES` table they would
  change how the budget counts for owners who use OpenAI today.
- Users never set an address: it could point into the home network.
- `AIClient` gets the user's key directly. Pass key, address **and** organisation every time: left out, the AI libraries
  quietly use the owner's from the environment (tested). Give the address to the library only, and leave `ai.base_url`
  empty: `ai.py` treats a filled one as a local server and sends `max_tokens`, which some OpenAI models refuse.
- **No key means no call.** A user's code must never read `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` or `api_key_env`. A test
  sets the owner's key, runs everything as a user without one, and fails if any call is made.
- `budget.daily_usd` in the user's own config limits their own spending, with today's check. That check can be passed:
  one long answer cost $0.32 with a limit of $0.10 (tested). It exists today and is a separate fix.
- Without a key: newest first, no key points, no red banner, and a line that says where to add one. Texts that mention
  the container environment are for the owner only.

### 3c. updates and backup

- The owner's database is updated at startup, as today. Each user's is updated at the start of their turn. Until then
  they see a short "updating" page. If it fails, only that user is locked out, with a message.
- **Download database backup** stays, and gives each person their own database.
- With users, the owner also gets **Download everything**: one file with all databases, all config folders and
  `accounts.db`, without AI keys and logins. It does contain everyone's reading and the password hashes. Check free
  space first and clean up afterwards.
- `docs/install.md` explains restoring everything and restoring one user. AI keys must be entered again.
- The automatic copies of `accounts.db` in `backups/` do contain the keys. Say so.

### 3d. Settings → Users

- Add a user, set a new password, log them out everywhere, remove them. The list shows last seen and disk use.
- Users can change their own password, after typing the current one, and log out everywhere. A new password also ends
  their other logins.
- NewsNest sends no mail, so a forgotten password is reset by the owner.
- Removing asks for the name, ends the logins, waits for a running turn to stop, then deletes both folders and the
  account. The page offers that user's backup first.
- The page says that the owner can open every user's files.
- Update `docs/install.md` ("a single shared password"), `docs/configuration.md` and the README. Switch the page off in
  the demo.

### What building step 3 changed

- Logging out stays a link. What the last person left on a device is cleared by the login page.
- A user's database is updated when they or their turn first need it, so there is no "updating" page.
- Removing a user doesn't wait for a running turn: that turn ends with an error, and nothing of theirs stays.
- A new key is checked with the service first (its list of models, which is free). A key it refuses isn't saved.
- OpenAI models on the list: `gpt-6-luna` (scoring), `gpt-6.2-sol` (profile), `gpt-6.1-terra` and `gpt-6.3-astra`, with
  the official prices of 30 December 2026. Prices and names need a look now and then.
- Behind an outgoing proxy, users' feeds work only when NewsNest can look up names itself.

## Tests that must pass

- **No users:** same database, AI prompts, downloads, login and `/health` as the release before.
- **With users:** the owner's database, prompts and `/health` are still the same.
- **No leaks:** give each user different marked text, open every page as each, and fail if someone else's appears. Do
  every action as one user, all 20 Settings actions included, and check that the others' files didn't change.
- **Money:** a user without a key never causes an AI call. With a key, for Claude and for OpenAI, only that key is used.
- **Home network:** each row of the table in step 2 refuses a private address, a redirect to one, and a name that
  changes its address in between.
- **Failure:** a site that drips, a silent AI, a broken or locked user database, a broken `accounts.db`. The owner
  carries on each time.
- **Going back:** the release before starts with the new files present. A cookie from it still works after the update.
- **Before the merge to `main`:** all of this on a copy of the maintainer's real database, and a try on a Raspberry Pi with three
  users.

## Dropped from the earlier version

- Sharing the owner's AI key, with limits per user and a cost overview
- Sharing feed downloads between users
- Offering the owner's feeds to a new user
- Pausing users who are away. Their AI is their own money now

## Not in this plan

- More than one admin, public sign-up, email
- Sign-in through a proxy, and a local AI server for users. No promise: only if more people ask for them
- A tool for moving the household's own database over. Their layout is numbered 22. Before NewsNest's own gets to 20, it
  must learn to refuse such a database, or it would open it without a word
- Translating the interface
