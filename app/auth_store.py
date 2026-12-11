"""Store accounts, invite links, sessions and login failures in SQLite."""

from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
from time import monotonic, sleep, time

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError


SESSION_SECONDS = 30 * 24 * 60 * 60
INVITE_SECONDS = 24 * 60 * 60
LOGIN_WINDOW_SECONDS = 15 * 60
LOGIN_FAILURE_LIMIT = 8
DB_TIMEOUT_SECONDS = 10
PASSWORD_HASHER = PasswordHasher()

SCHEMA = """
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE,
    password_hash TEXT,
    disabled INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS invites (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL UNIQUE REFERENCES users(id),
    expires_at REAL NOT NULL,
    used_at REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_user_id ON sessions(user_id);
CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
CREATE TABLE IF NOT EXISTS login_failures (
    email TEXT NOT NULL,
    address TEXT NOT NULL,
    failed_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS login_failures_email ON login_failures(email, failed_at);
CREATE INDEX IF NOT EXISTS login_failures_address ON login_failures(address, failed_at);
CREATE INDEX IF NOT EXISTS login_failures_time ON login_failures(failed_at);
CREATE TABLE IF NOT EXISTS saved_items (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    kind TEXT NOT NULL CHECK(kind IN ('presets', 'places')),
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS saved_items_owner ON saved_items(user_id, kind);
CREATE TABLE IF NOT EXISTS user_defaults (
    user_id INTEGER PRIMARY KEY REFERENCES users(id),
    payload TEXT NOT NULL
);
COMMIT;
"""


class UserConflict(Exception):
    """Signal that an operation would remove protected admin access."""


class AdminRequired(Exception):
    """Signal that an actor no longer has admin access."""


class UserNotFound(Exception):
    """Signal that the target account does not exist."""


def enable_wal(db: sqlite3.Connection) -> None:
    deadline = monotonic() + DB_TIMEOUT_SECONDS
    while True:
        try:
            db.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                raise
            sleep(0.01)


@contextmanager
def connect(path: Path, *, write: bool = False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=DB_TIMEOUT_SECONDS)) as db, db:
        db.row_factory = sqlite3.Row
        enable_wal(db)
        db.execute("PRAGMA foreign_keys = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            db.executescript(SCHEMA)
        if version < 2:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] < 2:
                    db.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
                    db.execute("ALTER TABLE users ADD COLUMN created_at REAL NOT NULL DEFAULT 0")
                    db.execute("UPDATE users SET created_at = ?", (time(),))
                    db.execute("PRAGMA user_version = 2")
        if version < 3:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if db.execute("PRAGMA user_version").fetchone()[0] < 3:
                    db.execute("""CREATE TABLE user_llm_keys (
                        user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                        provider TEXT NOT NULL CHECK(provider IN ('deepseek', 'polza')),
                        ciphertext BLOB NOT NULL,
                        last4 TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )""")
                    db.execute("PRAGMA user_version = 3")
        if write:
            db.execute("BEGIN IMMEDIATE")
        yield db


def normalize_email(email: str) -> str:
    return email.strip().lower()


def valid_email(email: str) -> bool:
    return email.count("@") == 1 and all(email.split("@")) and not any(char.isspace() for char in email)


def token_hash(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def require_admin(db: sqlite3.Connection, actor_id: int | None) -> None:
    if actor_id is not None and db.execute(
        "SELECT 1 FROM users WHERE id = ? AND is_admin = 1 AND disabled = 0 AND password_hash IS NOT NULL",
        (actor_id,),
    ).fetchone() is None:
        raise AdminRequired


def protect_admin(db: sqlite3.Connection, user: sqlite3.Row, actor_id: int | None, *, protect_self: bool = True) -> None:
    if not user["is_admin"]:
        return
    if protect_self and user["id"] == actor_id:
        raise UserConflict("You cannot disable or demote your own account")
    if not user["disabled"] and user["password_hash"] is not None and db.execute(
        "SELECT 1 FROM users WHERE id != ? AND is_admin = 1 AND disabled = 0 AND password_hash IS NOT NULL",
        (user["id"],),
    ).fetchone() is None:
        raise UserConflict("This operation would remove the last active admin")


def find_user(db: sqlite3.Connection, email: str) -> sqlite3.Row | None:
    return db.execute("SELECT id, is_admin, disabled, password_hash FROM users WHERE email = ?", (email,)).fetchone()


def issue_invite(path: Path, email: str, *, reset: bool = False, is_admin: bool | None = None,
                 actor_id: int | None = None) -> str:
    token = token_urlsafe(32)
    with connect(path, write=True) as db:
        require_admin(db, actor_id)
        user = find_user(db, email)
        now = time()
        if user is None:
            if reset and actor_id is not None:
                raise UserNotFound
            user_id = db.execute("INSERT INTO users(email, is_admin, created_at) VALUES (?, ?, ?)",
                                 (email, bool(is_admin), now)).lastrowid
        else:
            user_id = user["id"]
            if is_admin is False or reset:
                protect_admin(db, user, actor_id, protect_self=is_admin is False)
            if is_admin is not None:
                db.execute("UPDATE users SET is_admin = ? WHERE id = ?", (is_admin, user_id))
        db.execute("DELETE FROM invites WHERE user_id = ?", (user_id,))
        if reset:
            db.execute("UPDATE users SET password_hash = NULL WHERE id = ?", (user_id,))
            db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        db.execute("INSERT INTO invites(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                   (token_hash(token), user_id, now + INVITE_SECONDS))
    return token


def list_users(path: Path) -> list[sqlite3.Row]:
    with connect(path) as db:
        return db.execute(
            "SELECT email, is_admin, disabled, password_hash IS NULL AS pending, created_at FROM users ORDER BY email"
        ).fetchall()


def disable_user(path: Path, email: str, *, actor_id: int | None = None) -> bool:
    with connect(path, write=True) as db:
        require_admin(db, actor_id)
        user = find_user(db, email)
        if user is None:
            return False
        protect_admin(db, user, actor_id)
        db.execute("UPDATE users SET disabled = 1 WHERE id = ?", (user["id"],))
        db.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        db.execute("DELETE FROM invites WHERE user_id = ?", (user["id"],))
    return True


def set_admin(path: Path, email: str, is_admin: bool, *, actor_id: int | None = None) -> bool:
    with connect(path, write=True) as db:
        require_admin(db, actor_id)
        user = find_user(db, email)
        if user is None:
            return False
        if not is_admin:
            protect_admin(db, user, actor_id)
        db.execute("UPDATE users SET is_admin = ? WHERE id = ?", (is_admin, user["id"]))
    return True


def valid_invite(db: sqlite3.Connection, digest: str, now: float) -> sqlite3.Row | None:
    return db.execute(
        """SELECT users.id, users.email FROM invites JOIN users ON users.id = invites.user_id
           WHERE invites.token_hash = ? AND invites.expires_at > ? AND invites.used_at IS NULL""",
        (digest, now),
    ).fetchone()


def invite_email(path: Path, token: str) -> str | None:
    with connect(path) as db:
        user = valid_invite(db, token_hash(token), time())
    return user["email"] if user else None


def redeem_invite(path: Path, token: str, password: str) -> tuple[str, str] | None:
    digest = token_hash(token)
    with connect(path) as db:
        if valid_invite(db, digest, time()) is None:
            return None

    password_hash = PASSWORD_HASHER.hash(password)
    with connect(path, write=True) as db:
        now = time()
        user = valid_invite(db, digest, now)
        if user is None:
            return None
        db.execute("UPDATE users SET password_hash = ?, disabled = 0 WHERE id = ?",
                   (password_hash, user["id"]))
        db.execute("UPDATE invites SET used_at = ? WHERE token_hash = ?", (now, digest))
        db.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        return user["email"], create_session(db, user["id"], now)


@lru_cache(maxsize=1)
def dummy_password_hash() -> str:
    return PASSWORD_HASHER.hash(token_urlsafe(32))


def rate_limited(db: sqlite3.Connection, email: str, address: str, cutoff: float) -> bool:
    return db.execute(
        """SELECT (SELECT count(*) FROM login_failures WHERE email = ? AND failed_at > ?) >= ?
               OR (SELECT count(*) FROM login_failures WHERE address = ? AND failed_at > ?) >= ?""",
        (email, cutoff, LOGIN_FAILURE_LIMIT, address, cutoff, LOGIN_FAILURE_LIMIT),
    ).fetchone()[0]


class TooManyAttempts(Exception):
    """Signal that an email address or client address reached its failure limit."""


def login(path: Path, email: str, password: str, address: str) -> tuple[str, str] | None:
    email = normalize_email(email)
    with connect(path) as db:
        if rate_limited(db, email, address, time() - LOGIN_WINDOW_SECONDS):
            raise TooManyAttempts
        user = db.execute("SELECT id, email, password_hash FROM users WHERE email = ? AND disabled = 0",
                          (email,)).fetchone()
    stored_hash = user["password_hash"] if user else None
    try:
        verified = PASSWORD_HASHER.verify(stored_hash or dummy_password_hash(), password)
    except VerifyMismatchError:
        verified = False

    with connect(path, write=True) as db:
        now = time()
        cutoff = now - LOGIN_WINDOW_SECONDS
        if rate_limited(db, email, address, cutoff):
            raise TooManyAttempts
        db.execute("DELETE FROM login_failures WHERE failed_at <= ?", (cutoff,))
        if stored_hash and verified:
            current = db.execute("SELECT 1 FROM users WHERE id = ? AND password_hash = ? AND disabled = 0",
                                 (user["id"], stored_hash)).fetchone()
            if current:
                return user["email"], create_session(db, user["id"], now)
        db.execute("INSERT INTO login_failures(email, address, failed_at) VALUES (?, ?, ?)",
                   (email, address, now))
    return None


def create_session(db: sqlite3.Connection, user_id: int, now: float) -> str:
    token = token_urlsafe(32)
    db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
    db.execute("INSERT INTO sessions(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
               (token_hash(token), user_id, now + SESSION_SECONDS))
    return token


def change_password(path: Path, user_id: int, session: str, current_password: str,
                    new_password: str, address: str) -> str | None:
    with connect(path) as db:
        user = db.execute("SELECT email, password_hash FROM users WHERE id = ? AND disabled = 0",
                          (user_id,)).fetchone()
        if user is None or not user["password_hash"]:
            return None
        if rate_limited(db, user["email"], address, time() - LOGIN_WINDOW_SECONDS):
            raise TooManyAttempts
    try:
        verified = PASSWORD_HASHER.verify(user["password_hash"], current_password)
    except VerifyMismatchError:
        verified = False
    new_hash = PASSWORD_HASHER.hash(new_password) if verified else None
    with connect(path, write=True) as db:
        now = time()
        if rate_limited(db, user["email"], address, now - LOGIN_WINDOW_SECONDS):
            raise TooManyAttempts
        if not verified:
            db.execute("INSERT INTO login_failures(email, address, failed_at) VALUES (?, ?, ?)",
                       (user["email"], address, now))
            return None
        active = db.execute("""SELECT 1 FROM sessions JOIN users ON users.id = sessions.user_id
            WHERE sessions.token_hash = ? AND sessions.user_id = ? AND sessions.expires_at > ?
            AND users.disabled = 0 AND users.password_hash = ?""",
            (token_hash(session), user_id, now, user["password_hash"])).fetchone()
        if active is None:
            return None
        db.execute("UPDATE users SET password_hash = ? WHERE id = ?", (new_hash, user_id))
        db.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
        db.execute("DELETE FROM invites WHERE user_id = ?", (user_id,))
        return create_session(db, user_id, now)


def session_user(path: Path, token: str) -> sqlite3.Row | None:
    with connect(path) as db:
        return db.execute(
            """SELECT users.id, users.email, users.is_admin FROM sessions JOIN users ON users.id = sessions.user_id
               WHERE sessions.token_hash = ? AND sessions.expires_at > ? AND users.disabled = 0""",
            (token_hash(token), time()),
        ).fetchone()


def delete_session(path: Path, token: str) -> None:
    with connect(path, write=True) as db:
        db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash(token),))
