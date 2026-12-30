"""Password verification and bounded admission for the single API process."""

import secrets
from collections import deque
from contextlib import contextmanager
from functools import lru_cache
from hashlib import sha256
from math import ceil
from threading import BoundedSemaphore, Lock
from time import monotonic

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

PASSWORDS = PasswordHasher(type=Type.ID)
MAX_PASSWORD_LENGTH = 256


@lru_cache(maxsize=1)
def dummy_hash() -> str:
    return PASSWORDS.hash(secrets.token_bytes(32))


def verify_password(stored_hash: str | None, password: str) -> bool:
    # Unknown users still incur the normal Argon2id verification cost.
    usable = bool(stored_hash and stored_hash.startswith("$argon2id$"))
    try:
        return PASSWORDS.verify(stored_hash if usable else dummy_hash(), password) and usable
    except (InvalidHashError, VerificationError):
        return False


class Throttled(Exception):
    def __init__(self, retry_after: int):
        self.retry_after = retry_after


class LoginThrottle:
    """A global sliding window bounds both memory and attempts across varied logins."""

    WINDOW = 60
    PER_LOGIN = 5
    TOTAL = 30

    def __init__(self):
        self._attempts: deque[tuple[float, bytes]] = deque()
        self._lock = Lock()
        self._slots = BoundedSemaphore(2)

    @contextmanager
    def admit(self, login: str):
        key = sha256(login.encode()).digest()
        with self._lock:
            now = monotonic()
            while self._attempts and self._attempts[0][0] <= now:
                self._attempts.popleft()
            if len(self._attempts) >= self.TOTAL:
                raise Throttled(ceil(self._attempts[0][0] - now))
            matching = [expiry for expiry, digest in self._attempts if digest == key]
            if len(matching) >= self.PER_LOGIN:
                raise Throttled(ceil(matching[0] - now))
            if not self._slots.acquire(blocking=False):
                raise Throttled(1)
            self._attempts.append((now + self.WINDOW, key))
        try:
            yield
        finally:
            self._slots.release()
