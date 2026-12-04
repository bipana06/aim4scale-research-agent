"""Login for the app: one shared password, kept only as a salted PBKDF2-SHA256 hash.

Set APP_PASSWORD_HASH in backend/.env. To make one (asks for the password, prints the line):

    ../venv/bin/python -m app.auth

After a correct password the browser gets an HttpOnly cookie, signed with HMAC, valid for
SESSION_DAYS. Every /api route (except the login routes) and the API docs need it; the built
web page itself has no data in it and loads without it, then shows the login form.

Without APP_PASSWORD_HASH the app is open, but only to this computer (local use); requests
from anywhere else, including through a proxy or tunnel, are refused until it is set.
Changing the password, or APP_SECRET_KEY, signs everyone out.
"""

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time
from typing import Optional

from fastapi import Request

COOKIE = "aim_session"
SESSION_DAYS = 7
# Failed logins from one address: after MAX_FAILURES within WINDOW seconds, wait WINDOW seconds.
MAX_FAILURES = 5
WINDOW = 10 * 60
# PBKDF2 rounds (OWASP's recommendation for SHA-256; a fraction of a second per check).
ROUNDS = 600_000

OPEN_PATHS = {"/api/auth/login", "/api/auth/logout", "/api/auth/status"}
LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}


# ─── Passwords ───────────────────────────────────────────────────────────────────────────

def hash_password(password: str, rounds: int = ROUNDS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    b64 = lambda b: base64.b64encode(b).decode()
    return f"pbkdf2_sha256:{rounds}:{b64(salt)}:{b64(digest)}"


def check_password(password: str, stored: str) -> bool:
    try:
        kind, rounds, salt, digest = stored.split(":")
        if kind != "pbkdf2_sha256":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), base64.b64decode(salt), int(rounds))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def password_hash() -> str:
    return os.environ.get("APP_PASSWORD_HASH", "").strip()


# ─── Session cookie ──────────────────────────────────────────────────────────────────────

def _secret() -> bytes:
    explicit = os.environ.get("APP_SECRET_KEY", "").strip()
    # Without an explicit key, one is derived from the password hash, so a new password signs everyone out.
    return hashlib.sha256((explicit or "aim-cookie:" + password_hash()).encode()).digest()


def make_token(days: int = SESSION_DAYS) -> str:
    expires = int(time.time()) + days * 86400
    signature = hmac.new(_secret(), str(expires).encode(), hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def token_valid(token: Optional[str]) -> bool:
    if not token or "." not in token:
        return False
    expires, signature = token.split(".", 1)
    expected = hmac.new(_secret(), expires.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature, expected) and expires.isdigit() and int(expires) > time.time()


# ─── Requests ────────────────────────────────────────────────────────────────────────────

def is_local(request: Request) -> bool:
    """A request made on this computer, not passed on by a proxy or tunnel."""
    proxied = any(h in request.headers for h in ("x-forwarded-for", "forwarded", "x-real-ip", "cf-connecting-ip"))
    return not proxied and (request.client.host if request.client else "") in LOCAL_HOSTS


def client_key(request: Request) -> str:
    forwarded = request.headers.get("cf-connecting-ip") or request.headers.get("x-forwarded-for", "").split(",")[0]
    return forwarded.strip() or (request.client.host if request.client else "unknown")


def is_https(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto", "") == "https"


def needs_login(path: str) -> bool:
    if path in OPEN_PATHS:
        return False
    return path.startswith("/api/") or path in ("/docs", "/redoc", "/openapi.json") or path.startswith("/docs/")


def status(request: Request) -> dict:
    """{"required": a password is set, "authenticated": this browser may use the app}."""
    if not password_hash():
        return {"required": False, "authenticated": is_local(request)}
    return {"required": True, "authenticated": token_valid(request.cookies.get(COOKIE))}


# ─── Failed attempts ─────────────────────────────────────────────────────────────────────

_failures: dict[str, list[float]] = {}
_lock = threading.Lock()


def locked_for(key: str) -> int:
    """Seconds this address must wait before trying again (0 if it may try now)."""
    now = time.time()
    with _lock:
        recent = [t for t in _failures.get(key, []) if now - t < WINDOW]
        _failures[key] = recent
        return int(WINDOW - (now - recent[-MAX_FAILURES])) + 1 if len(recent) >= MAX_FAILURES else 0


def record_failure(key: str) -> None:
    with _lock:
        _failures.setdefault(key, []).append(time.time())


def clear_failures(key: str) -> None:
    with _lock:
        _failures.pop(key, None)


if __name__ == "__main__":
    import getpass

    first = getpass.getpass("New password: ")
    if len(first) < 10:
        raise SystemExit("Use at least 10 characters.")
    if getpass.getpass("Repeat it: ") != first:
        raise SystemExit("The passwords don't match.")
    print("\nAdd this line to backend/.env (it holds only the hash, not the password):\n")
    print(f"APP_PASSWORD_HASH={hash_password(first)}")
