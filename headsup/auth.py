"""Settings-page password. Stored hashed in the data folder; sessions are signed cookies.

Forgot the password?  docker exec headsup rm /data/admin.json   (then set a new one on the page)
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path

COOKIE = "headsup_session"
SESSION_DAYS = 30
ITERATIONS = 200_000
MIN_LENGTH = 8


class Auth:
    def __init__(self, data_dir: str | Path):
        self.path = Path(data_dir) / "admin.json"
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}

    # ---------------------------------------------------------------- store
    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _write(self, d: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    @property
    def setup_needed(self) -> bool:
        return "hash" not in self._read()

    @staticmethod
    def _hash(password: str, salt: str) -> str:
        return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), ITERATIONS).hex()

    def set_password(self, password: str) -> str:
        """Sets the password (signs everyone out) and returns a fresh session token."""
        if len(password) < MIN_LENGTH:
            raise ValueError(f"Use at least {MIN_LENGTH} characters")
        if len(password) > 200:
            raise ValueError("That password is too long")
        salt = secrets.token_hex(16)
        with self._lock:
            self._write({"salt": salt, "hash": self._hash(password, salt), "secret": secrets.token_hex(32)})
        return self.new_session()

    def check_password(self, password: str) -> bool:
        d = self._read()
        if "hash" not in d:
            return False
        return hmac.compare_digest(self._hash(password[:200], d["salt"]), d["hash"])

    # -------------------------------------------------------------- sessions
    def new_session(self) -> str:
        secret = self._read().get("secret", "")
        expires = str(int(time.time()) + SESSION_DAYS * 86400)
        sig = hmac.new(secret.encode(), expires.encode(), hashlib.sha256).hexdigest()
        return f"{expires}.{sig}"

    def valid(self, token: str | None) -> bool:
        secret = self._read().get("secret")
        if not token or not secret or "." not in token:
            return False
        expires, sig = token.split(".", 1)
        good = hmac.new(secret.encode(), expires.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and expires.isdigit() and int(expires) > time.time()

    # ------------------------------------------------------- slow guessing
    def blocked_for(self, ip: str) -> int:
        """Seconds this address must wait (5 wrong tries in 5 minutes = 5 minute wait)."""
        now = time.time()
        fails = [t for t in self._fails.get(ip, []) if now - t < 300]
        self._fails[ip] = fails
        return int(300 - (now - fails[0])) + 1 if len(fails) >= 5 else 0

    def failed(self, ip: str):
        self._fails.setdefault(ip, []).append(time.time())

    def succeeded(self, ip: str):
        self._fails.pop(ip, None)
