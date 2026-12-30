"""Users other than the owner: names, passwords, logins and AI keys, in data/accounts.db.

The file is made when the first user is added and goes with the last one. The owner isn't in it, and nothing the owner does depends on it:
their password stays NEWSNEST_PASSWORD, and when this file is broken they carry on while the others can't log in
(AccountsUnavailable). It is never part of someone's own news database.

Passwords are kept as scrypt hashes and logins as hashes of a random token, so a copy of the file lets nobody in.
AI keys have to be kept as they are; the file is readable by the app's own system user only.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from newsnest.bootstrap import EXAMPLE_DIR, config_dir, data_dir, env_folder
from newsnest.config import load_config
from newsnest.config_edit import edit_config
from newsnest.db import iso, migrate, parse_iso, session, transaction, utcnow
from newsnest.users import OWNER, PerUser, User, acting_as, current_user

log = logging.getLogger(__name__)

# As db.MIGRATIONS: append only. The first change also has to back the file up before it runs
LAYOUTS: list[str] = [
    """
    CREATE TABLE users (id TEXT PRIMARY KEY, name TEXT NOT NULL, name_key TEXT NOT NULL UNIQUE,
                        password TEXT NOT NULL, created_at TEXT NOT NULL, last_seen_at TEXT);
    CREATE TABLE sessions (token TEXT PRIMARY KEY, created_at TEXT NOT NULL,
                           user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE);
    CREATE TABLE ai_keys (user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                          provider TEXT NOT NULL, key TEXT NOT NULL)
    """,
]

SESSION_DAYS = 365
NAME_MAX = 40
OWNER_NAME = "admin"   # what the owner types on the login page once there are other users
PASSWORD_MIN, PASSWORD_MAX = 8, 200


class AccountsUnavailable(Exception):
    """accounts.db can't be read: broken, locked, or written by a newer release."""


class AccountError(Exception):
    """A reason, worded for the page, why a change can't be made."""


@dataclass(frozen=True)
class Account:
    id: str
    name: str
    created_at: str
    last_seen_at: str | None

    @property
    def user(self) -> User:
        return User(self.id)


def path() -> Path:
    return env_folder("DATA_DIR") / "accounts.db"


def in_use() -> bool:
    """Whether NewsNest has more than one user. Only looks for the file, so it is cheap and can't fail."""
    return path().exists()


@contextmanager
def _open() -> Iterator[sqlite3.Connection]:
    try:
        conn = sqlite3.connect(f"file:{quote(str(path()))}?mode=rw", uri=True, timeout=5, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA secure_delete=ON")   # a removed key or password leaves nothing in the file
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > len(LAYOUTS):
                raise AccountsUnavailable(f"accounts.db was written by a newer release (layout {version})")
            for number, sql in enumerate(LAYOUTS[version:], start=version + 1):
                with transaction(conn):
                    for statement in sql.split(";"):
                        conn.execute(statement)
                    conn.execute(f"PRAGMA user_version = {number}")
            yield conn
        finally:
            conn.close()
    except sqlite3.IntegrityError:
        raise
    except sqlite3.Error as e:
        raise AccountsUnavailable(f"accounts.db can't be read: {e}") from e


# ---------- passwords ----------

_N, _R, _P = 2 ** 15, 8, 3   # one of the settings OWASP recommends; takes 32 MB
# One at a time, and only a few waiting: enough for a household, and many tries at once can't fill the memory
_hashing = threading.Lock()
_waiting = threading.BoundedSemaphore(4)


class Busy(Exception):
    pass


def _scrypt(password: str, salt: bytes) -> bytes:
    password = unicodedata.normalize("NFC", password)   # some devices send "š" as two characters
    if not _waiting.acquire(blocking=False):
        raise Busy
    try:
        with _hashing:
            return hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, maxmem=64 * 2 ** 20 + 2 ** 16, dklen=32)
    finally:
        _waiting.release()


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${_scrypt(password, salt).hex()}"


def _password_matches(password: str, stored: str) -> bool:
    _, salt, digest = stored.split("$")
    return hmac.compare_digest(_scrypt(password, bytes.fromhex(salt)), bytes.fromhex(digest))


# Compared when the name doesn't exist, so that takes as long as a wrong password
_NOBODY = f"scrypt${'00' * 16}${'00' * 32}"


def _checked_password(password: str) -> str:
    if len(password) < PASSWORD_MIN:
        raise AccountError(f"a password needs at least {PASSWORD_MIN} characters")
    if len(password) > PASSWORD_MAX:
        raise AccountError(f"a password can have at most {PASSWORD_MAX} characters")
    return password


# ---------- logging in ----------

TRIES = 5
PAUSE_SECONDS = 30.0


class _Tries:
    """Wrong passwords per name and network address. After TRIES of them come PAUSE_SECONDS of no answer. Never
    longer, so nobody can lock someone out for good. Counted before the check, so many at once count too."""

    def __init__(self):
        self._lock = threading.Lock()
        self._seen: dict[tuple[str, str], tuple[int, float]] = {}   # tries, time of the last one

    def allowed(self, who: tuple[str, str]) -> bool:
        now = time.monotonic()
        with self._lock:
            if len(self._seen) > 1000:
                self._seen = {k: v for k, v in self._seen.items() if now - v[1] < PAUSE_SECONDS}
            count, last = self._seen.get(who, (0, now))
            if now - last >= PAUSE_SECONDS:
                count = 0
            if count >= TRIES:
                return False
            self._seen[who] = (count + 1, now)
            return True

    def forget(self, who: tuple[str, str]) -> None:
        with self._lock:
            self._seen.pop(who, None)


_tries = _Tries()


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", " ".join(name.split()).casefold())


def is_owners_name(name: str) -> bool:
    return _name_key(name[:200]) == OWNER_NAME


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def log_in(name: str, password: str, address: str) -> tuple[User, str] | None:
    """The user and a new token for this device, or None for a wrong name or password. Raises Busy when it was
    tried too often, or too many people are logging in at once."""
    who = (_name_key(name[:200]), address)
    if not _tries.allowed(who):
        raise Busy
    with _open() as conn:
        row = conn.execute("SELECT id, password FROM users WHERE name_key = ?", (who[0],)).fetchone()
        if not _password_matches(password[:PASSWORD_MAX], row["password"] if row else _NOBODY) or row is None:
            return None
        _tries.forget(who)
        user = User(row["id"])
    return user, new_session(user)


def new_session(user: User) -> str:
    """A token for one more device."""
    token = secrets.token_urlsafe(32)
    with _open() as conn:
        conn.execute("DELETE FROM sessions WHERE created_at <= ?", (iso(utcnow() - timedelta(days=SESSION_DAYS)),))
        conn.execute("INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
                     (_token_hash(token), user.id, iso(utcnow())))
    return token


SEEN_EVERY = timedelta(minutes=10)


def user_of(token: str) -> User | None:
    """Whose device this is, or None. Notes that they were here, now and then."""
    if not token or not in_use():
        return None
    now = utcnow()
    with _open() as conn:
        row = conn.execute("SELECT u.id, u.last_seen_at FROM sessions s JOIN users u ON u.id = s.user_id "
                           "WHERE s.token = ? AND s.created_at > ?",
                           (_token_hash(token), iso(now - timedelta(days=SESSION_DAYS)))).fetchone()
        if row is None:
            return None
        seen = parse_iso(row["last_seen_at"])
        if seen is None or now - seen >= SEEN_EVERY:
            conn.execute("UPDATE users SET last_seen_at = ? WHERE id = ?", (iso(now), row["id"]))
        return User(row["id"])


def log_out(token: str) -> None:
    if token and in_use():
        with _open() as conn:
            conn.execute("DELETE FROM sessions WHERE token = ?", (_token_hash(token),))


def log_out_everywhere(user: User) -> None:
    with _open() as conn:
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user.id,))


# ---------- users ----------

def everyone() -> list[Account]:
    """Everyone but the owner, by name."""
    if not in_use():
        return []
    with _open() as conn:
        return [Account(r["id"], r["name"], r["created_at"], r["last_seen_at"])
                for r in conn.execute("SELECT * FROM users ORDER BY name_key")]


def others() -> list[User]:
    """Whose news the second job collects."""
    return [a.user for a in everyone()]


def find(user: User) -> Account | None:
    return next((a for a in everyone() if a.id == user.id), None)


_changing = threading.Lock()   # adding and removing, so the file never goes while someone is being added


def _drop_if_empty() -> None:
    """Without anyone in it the file goes, and NewsNest is as it was before the first user."""
    if in_use() and not everyone():
        path().unlink()


def add_user(name: str, password: str) -> User:
    with _changing:
        try:
            return _add_user(name, password)
        except BaseException:
            try:
                _drop_if_empty()
            except (AccountsUnavailable, OSError):   # the first error is the one to show
                pass
            raise


def _add_user(name: str, password: str) -> User:
    name = " ".join(name.split())
    if not name or len(name) > NAME_MAX or not name.isprintable():
        raise AccountError(f"a name needs 1 to {NAME_MAX} letters")
    if is_owners_name(name):
        raise AccountError(f"{OWNER_NAME} is your own name; choose another")
    _checked_password(password)
    if _name_key(name) in {_name_key(a.name) for a in everyone()}:
        raise AccountError(f"there already is a user called {name}")
    if not in_use():
        path().parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(path(), os.O_CREAT | os.O_WRONLY, 0o600))   # before anything is in it
    owners = load_config(env_folder("CONFIG_DIR")).config   # the owner's: people in one household read the same clock
    user = User(secrets.token_hex(6))
    with acting_as(user):
        folders = config_dir(), data_dir()
    try:
        # The folders first: an account always has its files
        shutil.copytree(EXAMPLE_DIR, folders[0])
        folders[1].mkdir(parents=True)
        with acting_as(user):
            prepare()
            if owners:
                edit_config(lambda data: data.__setitem__("timezone", owners.timezone))
        with _open() as conn:
            conn.execute("INSERT INTO users (id, name, name_key, password, created_at) VALUES (?, ?, ?, ?, ?)",
                         (user.id, name, _name_key(name), _hash_password(password), iso(utcnow())))
    except BaseException as e:
        for folder in folders:
            shutil.rmtree(folder, ignore_errors=True)
        if isinstance(e, sqlite3.IntegrityError):   # added twice at the same moment
            raise AccountError(f"there already is a user called {name}") from e
        if isinstance(e, (OSError, NotReady)):
            raise AccountError(f"their folders can't be made: {e}") from e
        raise
    return user


def set_password(user: User, password: str) -> None:
    """Also logs them out on every device."""
    hashed = _hash_password(_checked_password(password))
    with _open() as conn, transaction(conn):
        conn.execute("UPDATE users SET password = ? WHERE id = ?", (hashed, user.id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user.id,))


def password_is(user: User, password: str) -> bool:
    if not _tries.allowed((user.id, "")):
        raise Busy
    with _open() as conn:
        row = conn.execute("SELECT password FROM users WHERE id = ?", (user.id,)).fetchone()
    right = row is not None and _password_matches(password[:PASSWORD_MAX], row["password"])
    if right:
        _tries.forget((user.id, ""))
    return right


def remove_user(user: User) -> None:
    """Their account, logins, AI key, settings and news. A turn that is running for them ends with an error."""
    if user == OWNER or find(user) is None:
        raise AccountError("no such user")
    with acting_as(user):
        folders = config_dir(), data_dir()
    with _changing:
        with _open() as conn:
            conn.execute("DELETE FROM users WHERE id = ?", (user.id,))
        _drop_if_empty()
    for folder in folders:
        for _ in range(3):   # a running turn may write one more file meanwhile
            shutil.rmtree(folder, ignore_errors=True)
        if folder.exists():
            raise AccountError(f"the account is gone, but {folder} could not be deleted: delete it on the server")


# ---------- AI keys ----------

@dataclass(frozen=True)
class AIKey:
    provider: str
    key: str

    def __repr__(self) -> str:   # never in a log or an error page
        return f"AIKey({self.provider!r}, ...)"


def ai_key() -> AIKey | None:
    """The current user's own key. Never the owner's: that one is in the environment (newsnest.ai)."""
    user = current_user()
    if user == OWNER or not in_use():
        return None
    with _open() as conn:
        row = conn.execute("SELECT provider, key FROM ai_keys WHERE user_id = ?", (user.id,)).fetchone()
    return AIKey(row["provider"], row["key"]) if row and row["key"] else None


def check_ai_key(key: str) -> None:
    if not re.fullmatch(r"[\x21-\x7e]{8,500}", key):
        raise AccountError("that doesn't look like an AI key")


def set_ai_key(provider: str, key: str) -> None:
    check_ai_key(key)
    with _open() as conn:
        conn.execute("INSERT INTO ai_keys (user_id, provider, key) VALUES (?, ?, ?) "
                     "ON CONFLICT(user_id) DO UPDATE SET provider = excluded.provider, key = excluded.key",
                     (current_user().id, provider, key))


def remove_ai_key() -> None:
    with _open() as conn:
        conn.execute("DELETE FROM ai_keys WHERE user_id = ?", (current_user().id,))


# ---------- a user's database ----------

class NotReady(Exception):
    """This user's database can't be used now; everyone else's still can."""


RETRY_SECONDS = 300.0
_prepare_locks = PerUser(threading.Lock)
_prepared: set[str] = set()
_failed: dict[str, tuple[float, str]] = {}


def prepare() -> None:
    """Bring the current user's database to this release's layout, once per start, when it is first needed. The
    owner's is done at startup. Raises NotReady; tried again after RETRY_SECONDS."""
    user = current_user()
    if user.id in _prepared:
        return
    with _prepare_locks.get():
        if user.id in _prepared:
            return
        failed = _failed.get(user.id)
        if failed and time.monotonic() - failed[0] < RETRY_SECONDS:
            raise NotReady(failed[1])
        try:
            with session() as conn:
                migrate(conn)
        except Exception as e:   # broken, no disk space, a newer layout: theirs alone
            log.exception("a user's database can't be used", extra={"user": user.id})
            _failed[user.id] = (time.monotonic(), str(e))
            raise NotReady(str(e)) from e
        _failed.pop(user.id, None)
        _prepared.add(user.id)


def folder_size(user: User) -> int:
    with acting_as(user):
        folders = config_dir(), data_dir()
    total = 0
    for folder in folders:
        for file in folder.rglob("*"):
            try:
                total += file.stat().st_size if file.is_file() else 0
            except OSError:   # gone meanwhile
                pass
    return total
