"""Accounts (Layer 6): users, passwords, sessions, profiles and follows. Standard library only.

Passwords: scrypt (hashlib) with a random salt per user, compared in constant time.
Sessions: a random token in an HttpOnly cookie; the database stores only its SHA-256, so a stolen copy of the
database can't be used to log in. Nothing here is ever sent to a model.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

USERNAME = re.compile(r"[a-z0-9_]{3,20}")
MIN_PASSWORD, MAX_PASSWORD = 8, 200
MAX_DISPLAY, MAX_BIO = 60, 280
SESSION_DAYS = 30
# scrypt cost: 2^14 * 8 * 128 bytes = 16 MB of memory per guess, which makes guessing from a stolen hash slow.
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 14, 8, 1
NO_LOGIN = "!"            # password_hash of accounts that can't log in (the demo's fake users)
_EMAIL = re.compile(r"[^@\s]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


class AccountError(ValueError):
    """A readable reason an account action was refused."""


# --- passwords ---------------------------------------------------------------------------------------------

def hash_password(password: str) -> str:
    _check_password(password)
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, dklen=32)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt.hex()}${h.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, n, r, p, salt, want = stored.split("$")
    except ValueError:
        return False                                      # "!" or anything else unusable: never matches
    if algo != "scrypt" or len(password) > MAX_PASSWORD:
        return False
    got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    return hmac.compare_digest(got.hex(), want)


def _check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AccountError(f"use at least {MIN_PASSWORD} characters for the password")
    if len(password) > MAX_PASSWORD:
        raise AccountError("that password is too long")


# A real hash of a random password, checked when the username doesn't exist, so "no such user" takes as long as
# "wrong password" and response times don't reveal which usernames exist.
_DUMMY = None


def _dummy_hash() -> str:
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_hex(16))
    return _DUMMY


# --- users -------------------------------------------------------------------------------------------------

def clean_username(username: str) -> str:
    u = (username or "").strip().lstrip("@").lower()
    if not USERNAME.fullmatch(u):
        raise AccountError("a username is 3-20 letters, numbers or _")
    return u


def _clean_text(value: str, what: str, limit: int, required: bool = False) -> str:
    value = " ".join((value or "").split())
    if required and not value:
        raise AccountError(f"{what} can't be empty")
    if len(value) > limit:
        raise AccountError(f"{what} is too long (max {limit} characters)")
    return value


def clean_etransfer(value: str) -> str | None:
    """An Interac e-Transfer recipient: an email, or a 10-digit phone number (formatting allowed). '' -> None."""
    value = (value or "").strip()
    if not value:
        return None
    if _EMAIL.fullmatch(value) and len(value) <= 254:
        return value
    digits = re.sub(r"[\s().+-]", "", value)
    if digits.isdigit() and (len(digits) == 10 or (len(digits) == 11 and digits[0] == "1")):
        d = digits[-10:]
        return f"{d[:3]}-{d[3:6]}-{d[6:]}"
    raise AccountError("e-Transfer needs an email address or a 10-digit phone number")


def create_user(conn, username: str, password: str, display_name: str = "", *, password_hash: str | None = None,
                bio: str = "", etransfer: str = "") -> int:
    """Create an account. The first account also takes over everything made before accounts existed."""
    with conn:
        return _insert_user(conn, username, password, display_name, password_hash=password_hash, bio=bio,
                            etransfer=etransfer)


def _insert_user(conn, username: str, password: str, display_name: str = "", *, password_hash: str | None = None,
                 bio: str = "", etransfer: str = "") -> int:
    """create_user without its own transaction, so sign-up with an invite can claim the invite in the same one."""
    username = clean_username(username)
    display = _clean_text(display_name, "name", MAX_DISPLAY) or username
    stored = password_hash if password_hash is not None else hash_password(password)
    if conn.execute("SELECT 1 FROM users WHERE username = ?", (username,)).fetchone():
        raise AccountError(f"@{username} is taken")
    uid = conn.execute(
        "INSERT INTO users(username, display_name, password_hash, bio, etransfer) VALUES (?, ?, ?, ?, ?)",
        (username, display, stored, _clean_text(bio, "bio", MAX_BIO), clean_etransfer(etransfer))).lastrowid
    if uid == first_user_id(conn):
        conn.execute("UPDATE receipts SET owner_id = ? WHERE owner_id IS NULL", (uid,))
        conn.execute("UPDATE split_groups SET created_by = ? WHERE created_by IS NULL", (uid,))
    return uid


# --- invites -----------------------------------------------------------------------------------------------
# After the first account, signing up needs an invite link from someone who already has an account. Before,
# anyone who could reach the app (e.g. a guest on your Wi-Fi with `serve --lan`) could make an account.

INVITE_DAYS = 7
MAX_OPEN_INVITES = 20          # unused, unexpired invites per account


def create_invite(conn, created_by: int, now: datetime | None = None) -> str:
    """Returns the invite token (put it in a link). Only its hash is stored; it can't be shown again."""
    now = now or _now()
    if get_user(conn, created_by) is None:
        raise AccountError("no such account")
    if len(open_invites(conn, created_by, now)) >= MAX_OPEN_INVITES:
        raise AccountError(f"you have {MAX_OPEN_INVITES} unused invites: cancel some first")
    token = secrets.token_urlsafe(24)
    with conn:
        conn.execute("INSERT INTO invites(token_sha256, created_by, created_at, expires_at) VALUES (?, ?, ?, ?)",
                     (_token_hash(token), created_by, now.isoformat(), (now + timedelta(days=INVITE_DAYS)).isoformat()))
    return token


def invite_for(conn, token: str | None, now: datetime | None = None):
    """The unused, unexpired invite with this token (plus who made it), else None."""
    if not token or len(token) > 100:
        return None
    row = conn.execute("""SELECT i.*, u.username AS inviter, u.display_name AS inviter_name FROM invites i
                          JOIN users u ON u.id = i.created_by WHERE i.token_sha256 = ?""",
                       (_token_hash(token),)).fetchone()
    if row is None or row["used_by"] is not None or row["used_at"] is not None:
        return None
    if datetime.fromisoformat(row["expires_at"]) <= (now or _now()):
        return None
    return row


def open_invites(conn, user_id: int, now: datetime | None = None):
    now = (now or _now()).isoformat()
    return conn.execute("""SELECT id, created_at, expires_at FROM invites
                           WHERE created_by = ? AND used_at IS NULL AND expires_at > ? ORDER BY id DESC""",
                        (user_id, now)).fetchall()


def used_invites(conn, user_id: int):
    return conn.execute("""SELECT i.id, i.used_at, u.username, u.display_name FROM invites i
                           JOIN users u ON u.id = i.used_by WHERE i.created_by = ? ORDER BY i.used_at DESC""",
                        (user_id,)).fetchall()


def cancel_invite(conn, invite_id: int, user_id: int) -> None:
    with conn:
        if conn.execute("DELETE FROM invites WHERE id = ? AND created_by = ? AND used_at IS NULL",
                        (invite_id, user_id)).rowcount == 0:
            raise AccountError("that invite can't be cancelled")


def sign_up(conn, username: str, password: str, display_name: str = "", invite: str | None = None,
            now: datetime | None = None) -> int:
    """Web sign-up. The very first account needs no invite (it sets the app up); every later one does. The invite
    is claimed and the account created in one transaction, so one link makes exactly one account, even if two
    people use it at the same moment. The new account and the inviter follow each other: both chose to connect."""
    now = now or _now()
    _check_password(password)                     # a readable error before anything is written
    with conn:
        if first_user_id(conn) is None:
            uid = _insert_user(conn, username, password, display_name)
            if uid != first_user_id(conn):           # someone else set it up at the same moment: roll back
                raise AccountError("this app was just set up by someone else: ask them for an invite link")
            return uid
        if not invite:
            raise AccountError("you need an invite link from someone who already has an account")
        claimed = conn.execute(
            """UPDATE invites SET used_at = ? WHERE token_sha256 = ? AND used_at IS NULL AND expires_at > ?
               RETURNING id, created_by""", (now.isoformat(), _token_hash(invite), now.isoformat())).fetchone()
        if claimed is None:
            raise AccountError("that invite link has expired or was already used: ask for a new one")
        uid = _insert_user(conn, username, password, display_name)
        conn.execute("UPDATE invites SET used_by = ? WHERE id = ?", (uid, claimed["id"]))
        conn.executemany("INSERT OR IGNORE INTO follows(follower_id, followee_id) VALUES (?, ?)",
                         [(uid, claimed["created_by"]), (claimed["created_by"], uid)])
    return uid


def first_user_id(conn) -> int | None:
    return conn.execute("SELECT MIN(id) FROM users").fetchone()[0]


def get_user(conn, user_id: int):
    return conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()


def by_username(conn, username: str):
    return conn.execute("SELECT * FROM users WHERE username = ?", ((username or "").lstrip("@"),)).fetchone()


def authenticate(conn, username: str, password: str):
    """The user row if the password is right, else None. Same work either way (no username probing)."""
    row = by_username(conn, (username or "").strip().lower())
    ok = check_password(password or "", row["password_hash"] if row else _dummy_hash())
    return row if row and ok else None


def update_profile(conn, user_id: int, *, display_name: str, bio: str, etransfer: str) -> None:
    display = _clean_text(display_name, "name", MAX_DISPLAY, required=True)
    with conn:
        conn.execute("UPDATE users SET display_name = ?, bio = ?, etransfer = ? WHERE id = ?",
                     (display, _clean_text(bio, "bio", MAX_BIO), clean_etransfer(etransfer), user_id))
        conn.execute("UPDATE people SET name = ? WHERE user_id = ?", (display, user_id))  # keep groups in sync


def change_password(conn, user_id: int, current: str, new: str) -> None:
    row = get_user(conn, user_id)
    if row is None or not check_password(current, row["password_hash"]):
        raise AccountError("the current password is wrong")
    with conn:
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new), user_id))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))   # log out everywhere else


def set_avatar(conn, user_id: int, sha256: str | None) -> None:
    with conn:
        conn.execute("UPDATE users SET avatar_sha256 = ? WHERE id = ?", (sha256, user_id))


def set_food_type(conn, user_id: int, code: str | None) -> None:
    """The food type quiz result shown on the profile picture; None takes it off."""
    from .foodtype import TYPES
    if code is not None and code not in TYPES:
        raise AccountError("unknown food type")
    with conn:
        conn.execute("UPDATE users SET food_type = ? WHERE id = ?", (code, user_id))


# --- sessions ----------------------------------------------------------------------------------------------

def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def start_session(conn, user_id: int, now: datetime | None = None) -> str:
    """Returns the cookie value. Only its hash is stored."""
    token = secrets.token_urlsafe(32)
    expires = (now or _now()) + timedelta(days=SESSION_DAYS)
    with conn:
        conn.execute("INSERT INTO sessions(token_sha256, user_id, expires_at) VALUES (?, ?, ?)",
                     (_token_hash(token), user_id, expires.isoformat()))
    return token


def session_user(conn, token: str | None, now: datetime | None = None):
    if not token or len(token) > 100:
        return None
    row = conn.execute("""SELECT u.*, s.expires_at FROM sessions s JOIN users u ON u.id = s.user_id
                          WHERE s.token_sha256 = ?""", (_token_hash(token),)).fetchone()
    if row is None or datetime.fromisoformat(row["expires_at"]) <= (now or _now()):
        return None
    return row


def end_session(conn, token: str | None) -> None:
    if token:
        with conn:
            conn.execute("DELETE FROM sessions WHERE token_sha256 = ?", (_token_hash(token),))


# --- follows -----------------------------------------------------------------------------------------------

def follow(conn, follower_id: int, followee_id: int) -> None:
    if follower_id == followee_id:
        raise AccountError("you can't follow yourself")
    if get_user(conn, followee_id) is None:
        raise AccountError("no such account")
    with conn:
        conn.execute("INSERT OR IGNORE INTO follows(follower_id, followee_id) VALUES (?, ?)", (follower_id, followee_id))


def unfollow(conn, follower_id: int, followee_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM follows WHERE follower_id = ? AND followee_id = ?", (follower_id, followee_id))


def is_following(conn, follower_id: int, followee_id: int) -> bool:
    return conn.execute("SELECT 1 FROM follows WHERE follower_id = ? AND followee_id = ?",
                        (follower_id, followee_id)).fetchone() is not None


def are_friends(conn, a: int, b: int) -> bool:
    """Both follow each other. Needed before one can put the other in a split group: being in a group shows your
    e-Transfer details to its members, so the other person must have chosen to connect too."""
    return a == b or (is_following(conn, a, b) and is_following(conn, b, a))


def followers(conn, user_id: int):
    return conn.execute("""SELECT u.* FROM follows f JOIN users u ON u.id = f.follower_id
                           WHERE f.followee_id = ? ORDER BY u.display_name COLLATE NOCASE""", (user_id,)).fetchall()


def following(conn, user_id: int):
    return conn.execute("""SELECT u.* FROM follows f JOIN users u ON u.id = f.followee_id
                           WHERE f.follower_id = ? ORDER BY u.display_name COLLATE NOCASE""", (user_id,)).fetchall()


def counts(conn, user_id: int) -> dict:
    one = lambda sql: conn.execute(sql, (user_id,)).fetchone()[0]
    return {"followers": one("SELECT COUNT(*) FROM follows WHERE followee_id = ?"),
            "following": one("SELECT COUNT(*) FROM follows WHERE follower_id = ?")}


def share_a_group(conn, a: int, b: int) -> bool:
    """True if both accounts are members of at least one group (they can see each other's e-Transfer)."""
    return a == b or conn.execute(
        """SELECT 1 FROM group_members ga JOIN people pa ON pa.id = ga.person_id AND pa.user_id = ?
           JOIN group_members gb ON gb.group_id = ga.group_id
           JOIN people pb ON pb.id = gb.person_id AND pb.user_id = ? LIMIT 1""", (a, b)).fetchone() is not None


# --- login throttling --------------------------------------------------------------------------------------

@dataclass
class LoginThrottle:
    """After `free` wrong passwords for a username, each further try must wait: 2 s, 4 s, 8 s ... up to 15 min.
    Kept in memory (a restart forgets it), which is enough to make guessing a password over the network slow."""
    MAX_TRACKED = 10_000          # usernames remembered at once, so a flood of made-up names can't fill memory
    free: int = 5
    cap: float = 900.0
    clock: object = time.monotonic
    _fails: dict = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    @staticmethod
    def _key(username: str) -> str:
        # The same normalization the login lookup uses: "@alex", "@@alex" and " ALEX " are all one account,
        # so they must share one counter (otherwise each spelling would get its own 5 free guesses).
        return (username or "").strip().lstrip("@").lower()

    def wait(self, username: str) -> float:
        """Seconds until this username may try again (0 = now)."""
        with self._lock:
            n, last = self._fails.get(self._key(username), (0, 0.0))
            if n < self.free:
                return 0.0
            return max(0.0, last + min(self.cap, 2.0 ** (n - self.free + 1)) - self.clock())

    def failed(self, username: str) -> None:
        key = self._key(username)
        with self._lock:
            n, _ = self._fails.pop(key, (0, 0.0))
            if len(self._fails) >= self.MAX_TRACKED:
                self._evict()
            self._fails[key] = (n + 1, self.clock())

    def _evict(self) -> None:
        """Forget the oldest name that isn't being slowed down yet. Only if every name is, forget the oldest one:
        flooding with new names can't cheaply reset the counter of an account under attack."""
        victim = next((k for k, (n, _) in self._fails.items() if n < self.free), None)
        self._fails.pop(victim if victim is not None else next(iter(self._fails)))

    def succeeded(self, username: str) -> None:
        with self._lock:
            self._fails.pop(self._key(username), None)
