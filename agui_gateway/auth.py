"""Password login for the dashboard: hashed password, signed session cookie, lockout.

Configured from the environment only (CLAUDE.md rule 2), read on every request:

  AGUI_LOGIN_USER           the one username
  AGUI_LOGIN_PASSWORD_HASH  `pbkdf2_sha256$<iterations>$<salt>$<hash>`, made by
                            `python -m agui_gateway.set_password` (the password itself is never
                            stored, logged or passed on a command line)
  AGUI_SESSION_SECRET       >= 32 characters, signs the session cookie
  AGUI_COOKIE_SECURE        true (default): cookie only over HTTPS. `false` for local http only
  AGUI_SESSION_HOURS        12 (default)

All three of the first must be set or login is off (the page says so; nothing is served open).

The cookie is `user|expiry|signature`, HMAC-SHA256 over the user, the expiry and a fingerprint of
the stored password hash, so changing the password signs everyone out. HttpOnly, SameSite=Strict,
Secure. Wrong passwords are throttled per client address (5 in 15 minutes locks that address for
15 minutes) and overall (30 in 15 minutes locks login for everyone for 15 minutes), so a slow
spread-out guesser is stopped too. The throttle is in memory: a restart clears it, which is fine
for one process behind one tunnel.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass

COOKIE = "agui_session"
ALGO = "pbkdf2_sha256"
ITERATIONS = 600_000
MIN_SECRET = 32

PER_CLIENT_FAILURES = 5
GLOBAL_FAILURES = 30
WINDOW_SECONDS = 15 * 60
LOCK_SECONDS = 15 * 60


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, iterations: int = ITERATIONS, salt: bytes | None = None) -> str:
    if not password:
        raise ValueError("empty password")
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"{ALGO}${iterations}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, iterations, salt, digest = encoded.split("$")
        if algo != ALGO:
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iterations))
        return hmac.compare_digest(got, _unb64(digest))
    except (ValueError, TypeError):
        return False


@dataclass(frozen=True)
class LoginConfig:
    user: str
    password_hash: str
    secret: str
    secure: bool
    hours: float

    @property
    def enabled(self) -> bool:
        return bool(self.user and self.password_hash.startswith(ALGO + "$")
                    and len(self.secret) >= MIN_SECRET)

    @classmethod
    def from_env(cls) -> "LoginConfig":
        try:
            hours = float(os.getenv("AGUI_SESSION_HOURS", "").strip() or 12)
        except ValueError:
            hours = 12.0
        return cls(user=os.getenv("AGUI_LOGIN_USER", "").strip(),
                   password_hash=os.getenv("AGUI_LOGIN_PASSWORD_HASH", "").strip(),
                   secret=os.getenv("AGUI_SESSION_SECRET", "").strip(),
                   secure=os.getenv("AGUI_COOKIE_SECURE", "true").strip().lower()
                   not in ("0", "false", "no"),
                   hours=max(0.25, min(hours, 24 * 7)))


def _sign(cfg: LoginConfig, user: str, expiry: int) -> str:
    fingerprint = hashlib.sha256(cfg.password_hash.encode()).hexdigest()[:16]
    msg = f"{user}|{expiry}|{fingerprint}".encode()
    return _b64(hmac.new(cfg.secret.encode(), msg, hashlib.sha256).digest())


def make_session(cfg: LoginConfig, *, now: float | None = None) -> tuple[str, int]:
    """(cookie value, max-age seconds)."""
    max_age = int(cfg.hours * 3600)
    expiry = int((now or time.time()) + max_age)
    return f"{_b64(cfg.user.encode())}|{expiry}|{_sign(cfg, cfg.user, expiry)}", max_age


def session_user(cfg: LoginConfig, value: str | None, *, now: float | None = None) -> str:
    """The signed-in user, or "" for a missing, forged, stale or expired cookie."""
    if not cfg.enabled or not value:
        return ""
    try:
        user_b64, expiry_text, sig = value.split("|")
        user, expiry = _unb64(user_b64).decode(), int(expiry_text)
    except (ValueError, UnicodeDecodeError):
        return ""
    if user != cfg.user or expiry < (now or time.time()):
        return ""
    return user if hmac.compare_digest(sig, _sign(cfg, user, expiry)) else ""


def check_login(cfg: LoginConfig, user: str, password: str) -> bool:
    """Constant-time on the username too; the hash is computed even for a wrong user."""
    user_ok = hmac.compare_digest(user.encode(), cfg.user.encode())
    password_ok = verify_password(password, cfg.password_hash)
    return cfg.enabled and user_ok and password_ok


class Throttle:
    """Failed-login limiter: per client and overall, sliding window, then a fixed lock."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: dict[str, deque[float]] = {}
        self._all: deque[float] = deque()
        self._locked_until: dict[str, float] = {}

    def locked(self, client: str, *, now: float | None = None) -> bool:
        now = now or time.time()
        with self._lock:
            return any(self._locked_until.get(k, 0) > now for k in (client, "*"))

    def fail(self, client: str, *, now: float | None = None) -> None:
        now = now or time.time()
        with self._lock:
            for key, q, limit in ((client, self._fails.setdefault(client, deque()),
                                   PER_CLIENT_FAILURES), ("*", self._all, GLOBAL_FAILURES)):
                q.append(now)
                while q and q[0] < now - WINDOW_SECONDS:
                    q.popleft()
                if len(q) >= limit:
                    self._locked_until[key] = now + LOCK_SECONDS
                    q.clear()

    def succeed(self, client: str) -> None:
        with self._lock:
            self._fails.pop(client, None)
