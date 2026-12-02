"""Principals and the password-file authentication provider.

Login uses a local users file (JSON, mode 0600) that stores PBKDF2-SHA256 password
hashes plus a password policy. Plaintext passwords are never stored or logged.
Accounts are created by an operator with `superbuildtiger user add` (interactive
prompt); this code never creates credentials on its own.

A client-supplied customer_id or header is never identity. Authorization is done in
`store.py` against per-customer grants.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Callable

ROLES = ("admin", "user")
USERNAME_RE = re.compile(r"^[a-z][a-z0-9._-]{2,31}$")
SESSION_COOKIE = "sbt_session"
USERS_SCHEMA = "playce.superbuildtiger.users/v1"

DEFAULT_POLICY = {
    "min_length": 8,
    "min_character_classes": 2,      # of: lower, upper, digit, symbol (e.g. letters + digits)
    "max_age_days": 90,              # 0 disables expiry
    "history": 1,                    # reject reuse of the last N passwords (1 = must differ from the current one)
    "lockout_threshold": 5,          # consecutive failures
    "lockout_minutes": 15,
    "session_idle_minutes": 30,
    "session_max_hours": 8,
    "pbkdf2_iterations": 600_000,
}


@dataclass(frozen=True)
class Principal:
    id: str
    tenant_id: str = "dev"
    can_create_customers: bool = False
    role: str = "user"               # admin: every customer in tenant; user: per-customer grants
    authenticated_by: str = "none"

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


ProviderFn = Callable[[object], "Principal | None"]


class AccessDenied(Exception):
    """Raised when a principal may not see/act on a customer-scoped resource."""


class AuthError(Exception):
    def __init__(self, code: str, message: str, status: int = 401):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


class PolicyError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


# ------------------------------------------------------------------ hashing
def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


def hash_password(password: str, iterations: int = DEFAULT_POLICY["pbkdf2_iterations"]) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return f"pbkdf2_sha256${iterations}${_b64(salt)}${_b64(dk)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algo, it, salt, digest = encoded.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), base64.b64decode(salt), int(it))
        return hmac.compare_digest(dk, base64.b64decode(digest))
    except (ValueError, TypeError):
        return False


def check_password_policy(username: str, password: str, policy: dict) -> list[str]:
    p = {**DEFAULT_POLICY, **(policy or {})}
    problems = []
    if len(password) < p["min_length"]:
        problems.append(f"at least {p['min_length']} characters required")
    classes = sum(bool(re.search(rx, password)) for rx in (r"[a-z]", r"[A-Z]", r"[0-9]", r"[^A-Za-z0-9]"))
    if classes < p["min_character_classes"]:
        problems.append(f"use at least {p['min_character_classes']} of lowercase/uppercase/digit/symbol")
    if username and username.lower() in password.lower():
        problems.append("password must not contain the username")
    if len(set(password)) < 4:
        problems.append("too few distinct characters")
    return problems


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------- users file
class UsersFile:
    """JSON users file. Refuses to load if group/other can read or write it."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._mtime = None
        self._data = None

    @staticmethod
    def empty() -> dict:
        return {"schema": USERS_SCHEMA, "policy": dict(DEFAULT_POLICY), "users": []}

    def _check_mode(self) -> None:
        mode = self.path.stat().st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError(f"{self.path}: permissions too open ({oct(mode & 0o777)}); run chmod 600")

    def load(self) -> dict:
        with self._lock:
            if not self.path.exists():
                raise FileNotFoundError(str(self.path))
            mtime = self.path.stat().st_mtime_ns
            if self._data is None or mtime != self._mtime:
                self._check_mode()
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if data.get("schema") != USERS_SCHEMA or not isinstance(data.get("users"), list):
                    raise ValueError(f"{self.path}: not a {USERS_SCHEMA} file")
                data["policy"] = {**DEFAULT_POLICY, **(data.get("policy") or {})}
                self._data, self._mtime = data, mtime
            return self._data

    def load_or_empty(self) -> dict:
        return self.load() if self.path.exists() else self.empty()

    def save(self, data: dict) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.parent.stat().st_uid == os.getuid():
                os.chmod(self.path.parent, 0o700)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.write("\n")
            os.replace(tmp, self.path)
            os.chmod(self.path, 0o600)
            self._data, self._mtime = None, None

    def get(self, username: str) -> dict | None:
        return next((u for u in self.load().get("users", []) if u.get("username") == username), None)

    # -- operator commands (used by the CLI; passwords come from an interactive prompt)
    def add_user(self, username: str, password: str, role: str = "user", can_create_customers: bool = False) -> dict:
        if not USERNAME_RE.match(username):
            raise PolicyError(["username: 3-32 chars, lowercase letter first, [a-z0-9._-]"])
        if role not in ROLES:
            raise PolicyError([f"role must be one of {ROLES}"])
        data = self.load_or_empty()
        if any(u["username"] == username for u in data["users"]):
            raise PolicyError([f"user '{username}' already exists"])
        problems = check_password_policy(username, password, data["policy"])
        if problems:
            raise PolicyError(problems)
        user = {
            "username": username, "role": role, "can_create_customers": bool(can_create_customers or role == "admin"),
            "disabled": False, "password_hash": hash_password(password, data["policy"]["pbkdf2_iterations"]),
            "password_changed_at": _now_iso(), "password_history": [], "created_at": _now_iso(),
        }
        data["users"].append(user)
        self.save(data)
        return {k: v for k, v in user.items() if k not in ("password_hash", "password_history")}

    def set_password(self, username: str, password: str) -> None:
        data = self.load()
        user = next((u for u in data["users"] if u["username"] == username), None)
        if user is None:
            raise PolicyError([f"user '{username}' not found"])
        problems = check_password_policy(username, password, data["policy"])
        history = [user["password_hash"], *user.get("password_history", [])][: data["policy"]["history"]]
        if any(verify_password(password, h) for h in history):
            problems.append(f"must not reuse any of the last {data['policy']['history']} passwords")
        if problems:
            raise PolicyError(problems)
        user["password_history"] = history
        user["password_hash"] = hash_password(password, data["policy"]["pbkdf2_iterations"])
        user["password_changed_at"] = _now_iso()
        self.save(data)

    POLICY_KEYS = ("min_length", "min_character_classes", "max_age_days", "history")

    def set_policy(self, **changes) -> dict:
        """Change password-policy values in an existing users file (operator CLI). min_length stays >= 8."""
        data = self.load()
        problems = []
        for k, v in changes.items():
            if v is None:
                continue
            if k not in self.POLICY_KEYS or not isinstance(v, int) or v < 0:
                problems.append(f"{k}: invalid")
            elif k == "min_length" and v < 8:
                problems.append("min_length: at least 8")
            elif k == "min_character_classes" and not 1 <= v <= 4:
                problems.append("min_character_classes: 1-4")
            elif k == "history" and v < 1:
                problems.append("history: at least 1")
            else:
                data["policy"][k] = v
        if problems:
            raise PolicyError(problems)
        self.save(data)
        return {k: data["policy"][k] for k in self.POLICY_KEYS}

    def set_disabled(self, username: str, disabled: bool) -> None:
        data = self.load()
        user = next((u for u in data["users"] if u["username"] == username), None)
        if user is None:
            raise PolicyError([f"user '{username}' not found"])
        user["disabled"] = bool(disabled)
        self.save(data)

    def list_users(self) -> list[dict]:
        return [{k: u.get(k) for k in ("username", "role", "can_create_customers", "disabled", "password_changed_at")}
                for u in self.load_or_empty()["users"]]


# -------------------------------------------------------------- provider
@dataclass
class _Session:
    username: str
    created: float
    last_seen: float


@dataclass
class _Failures:
    count: int = 0
    locked_until: float = 0.0


class PasswordFileAuth:
    """Session-cookie provider backed by `UsersFile`. Sessions/lockouts live in memory."""

    def __init__(self, users: UsersFile, tenant_id: str = "dev", clock: Callable[[], float] = time.time):
        self.users = users
        self.tenant_id = tenant_id
        self.clock = clock
        self._sessions: dict[str, _Session] = {}
        self._failures: dict[str, _Failures] = {}
        self._lock = threading.Lock()
        self._dummy = hash_password("dummy-password-for-timing", 1000)
        users.load()  # fail fast on missing file / bad permissions

    @property
    def policy(self) -> dict:
        return self.users.load()["policy"]

    def _principal(self, user: dict) -> Principal:
        return Principal(id=user["username"], tenant_id=self.tenant_id, role=user.get("role", "user"),
                         can_create_customers=bool(user.get("can_create_customers")),
                         authenticated_by="password-file")

    def login(self, username: str, password: str) -> tuple[str, Principal]:
        if not isinstance(username, str) or not isinstance(password, str) or len(password) > 1024:
            raise AuthError("INVALID_CREDENTIALS", "invalid username or password")
        pol, now = self.policy, self.clock()
        with self._lock:
            f = self._failures.setdefault(username, _Failures())
            if f.locked_until > now:
                raise AuthError("ACCOUNT_LOCKED", "too many failed attempts; try again later", 429)
        user = self.users.get(username)
        ok = verify_password(password, user["password_hash"] if user else self._dummy)
        if not ok or user is None or user.get("disabled"):
            with self._lock:
                f.count += 1
                if f.count >= pol["lockout_threshold"]:
                    f.locked_until, f.count = now + pol["lockout_minutes"] * 60, 0
            raise AuthError("INVALID_CREDENTIALS", "invalid username or password")
        if pol["max_age_days"]:
            changed = datetime.fromisoformat(user["password_changed_at"]).timestamp()
            if now - changed > pol["max_age_days"] * 86400:
                raise AuthError("PASSWORD_EXPIRED", "password expired; an operator must run `superbuildtiger user passwd`", 403)
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._failures.pop(username, None)
            self._sessions[hashlib.sha256(token.encode()).hexdigest()] = _Session(username, now, now)
        return token, self._principal(user)

    def change_password(self, username: str, current: str, new: str, keep_token: str | None = None) -> None:
        """Self-service password change (also for an expired password). The current password is verified with the
        same lockout as login; the new one must satisfy the policy (min 8 chars …) and not reuse recent ones.
        Every other session of the user is ended."""
        if not all(isinstance(x, str) for x in (username, current, new)) or len(current) > 1024 or len(new) > 1024:
            raise AuthError("INVALID_CREDENTIALS", "invalid username or password")
        pol, now = self.policy, self.clock()
        with self._lock:
            f = self._failures.setdefault(username, _Failures())
            if f.locked_until > now:
                raise AuthError("ACCOUNT_LOCKED", "too many failed attempts; try again later", 429)
        user = self.users.get(username)
        if not verify_password(current, user["password_hash"] if user else self._dummy) or user is None or user.get("disabled"):
            with self._lock:
                f.count += 1
                if f.count >= pol["lockout_threshold"]:
                    f.locked_until, f.count = now + pol["lockout_minutes"] * 60, 0
            raise AuthError("INVALID_CREDENTIALS", "current password is incorrect", 403)
        if new == current:
            raise PolicyError(["new password must differ from the current one"])
        self.users.set_password(username, new)      # raises PolicyError with the policy problems
        keep = hashlib.sha256(keep_token.encode()).hexdigest() if keep_token else None
        with self._lock:
            self._failures.pop(username, None)
            for k in [k for k, s in self._sessions.items() if s.username == username and k != keep]:
                self._sessions.pop(k, None)

    def logout(self, token: str | None) -> None:
        if token:
            with self._lock:
                self._sessions.pop(hashlib.sha256(token.encode()).hexdigest(), None)

    @staticmethod
    def token_from(headers) -> str | None:
        raw = headers.get("Cookie") if headers is not None else None
        if not raw:
            return None
        c = SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return None
        m = c.get(SESSION_COOKIE)
        return m.value if m else None

    def __call__(self, headers) -> Principal | None:
        token = self.token_from(headers)
        if not token:
            return None
        key, now, pol = hashlib.sha256(token.encode()).hexdigest(), self.clock(), self.policy
        with self._lock:
            s = self._sessions.get(key)
            if s is None:
                return None
            if now - s.last_seen > pol["session_idle_minutes"] * 60 or now - s.created > pol["session_max_hours"] * 3600:
                self._sessions.pop(key, None)
                return None
            s.last_seen = now
        user = self.users.get(s.username)
        if user is None or user.get("disabled"):
            with self._lock:
                self._sessions.pop(key, None)
            return None
        return self._principal(user)

    def cookie_header(self, token: str) -> str:
        return f"{SESSION_COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={int(self.policy['session_max_hours'] * 3600)}"

    @staticmethod
    def clear_cookie_header() -> str:
        return f"{SESSION_COOKIE}=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
