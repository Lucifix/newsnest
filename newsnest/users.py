"""Who the code is working for. That decides which config folder and database it uses (newsnest.bootstrap).

Today there is only the owner. There is no default: code that forgets to say who it works for stops with
NoCurrentUser and never quietly uses the owner's files. A request's user is set after the login check
(newsnest.web); the scheduler, startup and the command-line tools say it themselves.
"""

from __future__ import annotations

import re
import threading
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from typing import Callable, Generic, Iterator, TypeVar

T = TypeVar("T")
_ID = re.compile(r"[a-z0-9]{1,32}")


class NoCurrentUser(RuntimeError):
    """A bug: this code reads someone's files or settings without saying whose."""


@dataclass(frozen=True)
class User:
    id: str   # names the user's folders, so only plain letters and digits

    def __post_init__(self) -> None:
        if not _ID.fullmatch(self.id):
            raise ValueError(f"not a user id: {self.id!r}")


MAX_FEEDS = 100   # for everyone but the owner, feeds on trial included
OWNER = User("owner")   # whoever runs the server; their files are where they have always been

_current: ContextVar[User] = ContextVar("newsnest_user")


def current_user() -> User:
    try:
        return _current.get()
    except LookupError:
        raise NoCurrentUser("no current user: wrap this code in users.acting_as(...)") from None


def is_owner() -> bool:
    return current_user() == OWNER


def others() -> list[User]:
    """Everyone but the owner, whose news the second job collects. Nobody yet."""
    return []


@contextmanager
def acting_as(user: User) -> Iterator[None]:
    token = _current.set(user)
    try:
        yield
    finally:
        _current.reset(token)


def start_thread(target: Callable, *args, name: str | None = None, **kwargs) -> threading.Thread:
    """Run target in the background for the current user. A plain Thread starts without one."""
    current_user()   # fail here, where the mistake is, not later inside the thread
    thread = threading.Thread(target=copy_context().run, args=(target, *args), kwargs=kwargs, daemon=True, name=name)
    thread.start()
    return thread


class PerUser(Generic[T]):
    """One value for each user, made when first asked for: a lock, say, so users don't wait for each other."""

    def __init__(self, make: Callable[[], T]):
        self._make = make
        self._values: dict[str, T] = {}
        self._guard = threading.Lock()

    def get(self) -> T:
        """The current user's."""
        with self._guard:
            return self._values.setdefault(current_user().id, self._make())
