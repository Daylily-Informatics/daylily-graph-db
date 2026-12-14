"""Private, expiring sign-in attempts for one standalone TapDB server."""

from dataclasses import dataclass, field
from heapq import heappop, heappush
from threading import Lock
from time import time

from daylily_auth_cognito.browser import Transaction


@dataclass(frozen=True, slots=True)
class PasswordChallenge:
    target: str
    email: str = field(repr=False)
    username: str = field(repr=False)
    session: str = field(repr=False)
    expires_at: int


class Attempts[T: (Transaction, PasswordChallenge)]:
    """One instance per app and flow. Retrieval consumes a transaction exactly once."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._entries: dict[str, T] = {}
        self._expiry: list[tuple[int, str]] = []

    def _expire(self) -> None:
        now = time()
        while self._expiry and self._expiry[0][0] <= now:
            expiry, key = heappop(self._expiry)
            entry = self._entries.get(key)
            if entry is not None and entry.expires_at == expiry:
                del self._entries[key]

    def put(self, key: str, transaction: T) -> None:
        with self._lock:
            self._expire()
            if key in self._entries:
                raise ValueError("Duplicate login transaction")
            self._entries[key] = transaction
            heappush(self._expiry, (transaction.expires_at, key))

    def peek(self, key: str) -> T | None:
        with self._lock:
            self._expire()
            return self._entries.get(key)

    def take(self, key: str) -> T | None:
        with self._lock:
            self._expire()
            return self._entries.pop(key, None)
