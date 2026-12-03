"""Dual-engine persistence layer (SQLite local / PostgreSQL cloud) with multi-user tenant isolation."""
import concurrent.futures
import copy
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from .classifier import CATEGORIES, classify_message
from .config import ATTACHMENTS_DIR, DATABASE_URL, DB_PATH, USE_POSTGRES, ensure_directories
from .crypto import decrypt_secret, encrypt_secret, hash_password, verify_password
from .providers import get_provider
from .security import validate_access_password, validate_safe_regex

if USE_POSTGRES:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:
        raise RuntimeError(
            "DATABASE_URL is configured for PostgreSQL, but 'psycopg' is not installed. "
            "Run: pip install \"psycopg[binary]>=3.2,<4\""
        ) from exc
    _INTEGRITY_ERRORS: Tuple[type, ...] = (sqlite3.IntegrityError, psycopg.IntegrityError)
    _PG_CONN_ERRORS: Tuple[type, ...] = (psycopg.OperationalError, psycopg.InterfaceError)
else:
    psycopg = None  # type: ignore[assignment]
    dict_row = None  # type: ignore[assignment]
    _INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
    _PG_CONN_ERRORS = ()

_WRITE_LOCK = threading.RLock()
_THREAD_LOCAL = threading.local()
_DIRS_ENSURED = False

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{2,31}$")
_PG_ID_TABLES = {"users", "accounts", "messages", "attachments", "drafts", "rules", "sync_logs"}
_INSERT_TABLE_RE = re.compile(r"^\s*INSERT\s+(?:OR\s+IGNORE\s+)?INTO\s+([a-zA-Z_][a-zA-Z0-9_]*)\b", re.IGNORECASE)
_INSERT_OR_IGNORE_RE = re.compile(r"^\s*INSERT\s+OR\s+IGNORE\s+INTO\b", re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _convert_sql_for_pg(sql: str) -> Tuple[str, bool]:
    """Translate SQLite-flavored SQL (`?`, `INSERT OR IGNORE`, `lastrowid`) into PostgreSQL SQL."""
    s = sql.strip()
    is_ignore = bool(_INSERT_OR_IGNORE_RE.match(s))
    if is_ignore:
        s = _INSERT_OR_IGNORE_RE.sub("INSERT INTO", s, count=1)

    # Convert `?` placeholders to `%s` and escape literal `%` -> `%%` outside single-quoted literals
    out: List[str] = []
    in_quote = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch == "'":
            out.append(ch)
            if in_quote and i + 1 < n and s[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            in_quote = not in_quote
        elif not in_quote and ch == "?":
            out.append("%s")
        elif not in_quote and ch == "%":
            out.append("%%")
        else:
            out.append(ch)
        i += 1
    pg_sql = "".join(out).rstrip().rstrip(";")

    if is_ignore and "ON CONFLICT" not in pg_sql.upper():
        pg_sql = f"{pg_sql} ON CONFLICT DO NOTHING"

    wants_id = False
    m_ins = _INSERT_TABLE_RE.match(pg_sql)
    if m_ins and not is_ignore:
        tbl = m_ins.group(1).lower()
        upper = pg_sql.upper()
        if tbl in _PG_ID_TABLES and "RETURNING" not in upper and "ON CONFLICT" not in upper:
            pg_sql = f"{pg_sql} RETURNING id"
            wants_id = True
    return pg_sql, wants_id


class _PGCursorWrapper:
    """SQLite-compatible cursor facade over a psycopg dict_row cursor."""

    def __init__(self, cur: Any, lastrowid: Optional[int] = None) -> None:
        self._cur = cur
        self.lastrowid = lastrowid
        self.rowcount = cur.rowcount

    def fetchone(self) -> Optional[Dict[str, Any]]:
        return self._cur.fetchone()

    def fetchall(self) -> List[Dict[str, Any]]:
        return self._cur.fetchall()


class _PGConnWrapper:
    """SQLite-compatible connection facade over psycopg with NUL-byte sanitization."""

    def __init__(self, raw_conn: Any) -> None:
        self._conn = raw_conn

    def execute(self, sql: str, params: Any = ()) -> _PGCursorWrapper:
        pg_sql, wants_id = _convert_sql_for_pg(sql)
        if params:
            clean_params = tuple(
                p.replace("\x00", "") if isinstance(p, str) else p for p in params
            )
        else:
            clean_params = None
        cur = self._conn.cursor()
        cur.execute(pg_sql, clean_params)
        lastrowid = None
        if wants_id:
            row = cur.fetchone()
            if row and "id" in row:
                lastrowid = int(row["id"])
        return _PGCursorWrapper(cur, lastrowid=lastrowid)

    def commit(self) -> None:
        self._conn.commit()

    def rollback(self) -> None:
        self._conn.rollback()


def _normalize_pg_dsn(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


class _PGPool:
    """Tiny thread-safe PostgreSQL connection pool (stdlib only; works with Neon scale-to-zero)."""

    def __init__(self, max_size: int = 8, max_idle: float = 240.0, autocommit: bool = False) -> None:
        self._idle: List[Tuple[Any, float]] = []
        self._lock = threading.Lock()
        self._sem = threading.BoundedSemaphore(max_size)
        self._max_idle = max_idle
        self._autocommit = autocommit

    def _connect(self) -> Any:
        return psycopg.connect(
            _normalize_pg_dsn(DATABASE_URL),
            row_factory=dict_row,
            autocommit=self._autocommit,
            connect_timeout=15,
            keepalives=1,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=3,
        )

    @staticmethod
    def _close(raw: Any) -> None:
        try:
            raw.close()
        except Exception:
            pass

    def acquire(self) -> Any:
        if not self._sem.acquire(timeout=30):
            raise RuntimeError("数据库连接繁忙，请稍后重试")
        try:
            now = time.monotonic()
            while True:
                with self._lock:
                    item = self._idle.pop() if self._idle else None
                if item is None:
                    return self._connect()
                raw, last_used = item
                if getattr(raw, "closed", False) or getattr(raw, "broken", False):
                    self._close(raw)
                    continue
                if now - last_used > self._max_idle:
                    self._close(raw)
                    continue
                if now - last_used > 120.0:
                    try:
                        with raw.cursor() as cur:
                            cur.execute("SELECT 1")
                        if not self._autocommit:
                            raw.rollback()
                    except Exception:
                        self._close(raw)
                        continue
                return raw
        except Exception:
            self._sem.release()
            raise

    def release(self, raw: Any, broken: bool = False) -> None:
        try:
            if broken or getattr(raw, "closed", False) or getattr(raw, "broken", False):
                self._close(raw)
            else:
                with self._lock:
                    self._idle.append((raw, time.monotonic()))
        finally:
            self._sem.release()


_PG_RO_POOL: Optional[_PGPool] = _PGPool(max_size=10, autocommit=True) if USE_POSTGRES else None
_PG_RW_POOL: Optional[_PGPool] = _PGPool(max_size=6, autocommit=False) if USE_POSTGRES else None

# Thread-safe short-TTL read cache (auto-invalidated on every local write commit)
_CACHE_LOCK = threading.Lock()
_CACHE_VER = 0
_CACHE_STORE: Dict[Any, Tuple[int, float, Any]] = {}
_CACHE_MISS = object()


def invalidate_read_cache() -> None:
    global _CACHE_VER
    with _CACHE_LOCK:
        _CACHE_VER += 1
        _CACHE_STORE.clear()


def _cache_get(key: Any) -> Any:
    now = time.monotonic()
    with _CACHE_LOCK:
        entry = _CACHE_STORE.get(key)
        if not entry:
            return _CACHE_MISS
        ver, exp, val = entry
        if ver != _CACHE_VER or now >= exp:
            _CACHE_STORE.pop(key, None)
            return _CACHE_MISS
        return copy.deepcopy(val)


def _cache_set(key: Any, val: Any, ttl: float) -> None:
    now = time.monotonic()
    with _CACHE_LOCK:
        if len(_CACHE_STORE) > 512:
            _CACHE_STORE.clear()
        _CACHE_STORE[key] = (_CACHE_VER, now + ttl, copy.deepcopy(val))


def prewarm_db_pool() -> None:
    """Warm up 2 read-only PostgreSQL connections in the background at server startup."""
    if not USE_POSTGRES or _PG_RO_POOL is None:
        return

    def _warm_one() -> None:
        raw = None
        broken = False
        try:
            raw = _PG_RO_POOL.acquire()
            with raw.cursor() as cur:
                cur.execute("SELECT 1")
        except Exception:
            broken = True
        finally:
            if raw is not None:
                _PG_RO_POOL.release(raw, broken=broken)

    for _ in range(4):
        threading.Thread(target=_warm_one, daemon=True).start()


@contextmanager
def _pg_session(write: bool):
    """Reentrant per-thread PG session. Read-only uses autocommit=True (zero ROLLBACK RTT)."""
    depth = getattr(_THREAD_LOCAL, "pg_depth", 0)
    outer_is_write = getattr(_THREAD_LOCAL, "pg_is_write", False)
    if depth > 0 and (not write or outer_is_write):
        _THREAD_LOCAL.pg_depth = depth + 1
        try:
            yield _THREAD_LOCAL.pg_wrapper
        finally:
            _THREAD_LOCAL.pg_depth -= 1
        return

    pool = _PG_RW_POOL if write else _PG_RO_POOL
    raw = pool.acquire()
    wrapper = _PGConnWrapper(raw)
    prev_depth = depth
    prev_wrapper = getattr(_THREAD_LOCAL, "pg_wrapper", None)
    prev_is_write = outer_is_write
    _THREAD_LOCAL.pg_depth = 1
    _THREAD_LOCAL.pg_wrapper = wrapper
    _THREAD_LOCAL.pg_is_write = write
    broken = False
    try:
        yield wrapper
        if write:
            raw.commit()
    except _PG_CONN_ERRORS:
        broken = True
        raise
    except BaseException:
        if write:
            try:
                raw.rollback()
            except Exception:
                broken = True
        raise
    finally:
        _THREAD_LOCAL.pg_depth = prev_depth
        _THREAD_LOCAL.pg_wrapper = prev_wrapper
        _THREAD_LOCAL.pg_is_write = prev_is_write
        pool.release(raw, broken=broken)


def _get_thread_conn() -> sqlite3.Connection:
    global _DIRS_ENSURED
    if not _DIRS_ENSURED:
        ensure_directories()
        _DIRS_ENSURED = True

    conn = getattr(_THREAD_LOCAL, "conn", None)
    if conn is not None:
        return conn

    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA cache_size = -16000;")
    conn.execute("PRAGMA busy_timeout = 10000;")
    _THREAD_LOCAL.conn = conn
    return conn


@contextmanager
def get_readonly_conn():
    """Lock-free read connection reused per worker thread (SQLite WAL or PostgreSQL autocommit)."""
    if USE_POSTGRES:
        with _pg_session(write=False) as conn:
            yield conn
        return

    yield _get_thread_conn()


@contextmanager
def get_conn():
    """Write transaction reusing the thread-local connection (SQLite serialized / PostgreSQL MVCC)."""
    if USE_POSTGRES:
        with _pg_session(write=True) as conn:
            yield conn
        invalidate_read_cache()
        return

    with _WRITE_LOCK:
        conn = _get_thread_conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        invalidate_read_cache()


def _table_columns(conn: sqlite3.Connection, table_name: str) -> List[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return [r["name"] for r in rows]


def _migrate_single_to_multi_user(conn: sqlite3.Connection) -> None:
    """Losslessly migrate an existing single-user SQLite DB to multi-user schema."""
    acc_cols = _table_columns(conn, "accounts")
    if not acc_cols or "user_id" in acc_cols:
        return

    now = utc_now_iso()

    # 1. Ensure user #1 (admin) exists if legacy accounts or access password exist
    existing_users = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
    legacy_acc_cnt = conn.execute("SELECT COUNT(*) c FROM accounts").fetchone()["c"]
    legacy_pwd_row = conn.execute("SELECT value FROM settings WHERE key = 'access_password_hash'").fetchone()
    legacy_pwd_hash = (legacy_pwd_row["value"] if legacy_pwd_row else "").strip()

    admin_id = 1
    if existing_users == 0 and (legacy_acc_cnt > 0 or legacy_pwd_hash):
        pwd_hash = legacy_pwd_hash or hash_password("OmniAdmin2026")
        cur = conn.execute(
            """
            INSERT INTO users (id, username, email, display_name, password_hash, role, session_version, is_active, created_at)
            VALUES (1, 'admin', '', '管理员', ?, 'admin', 1, 1, ?)
            """,
            (pwd_hash, now),
        )
        admin_id = cur.lastrowid or 1
    elif existing_users > 0:
        row = conn.execute("SELECT id FROM users ORDER BY id ASC LIMIT 1").fetchone()
        admin_id = row["id"]

    # 2. Rebuild accounts with user_id + UNIQUE(user_id, email), keeping IDs intact for messages FK
    # IMPORTANT: SQLite ignores PRAGMA foreign_keys = OFF inside an active transaction,
    # so commit first and run PRAGMA foreign_keys = OFF at the start of executescript().
    conn.commit()
    try:
        conn.executescript(
            f"""
            PRAGMA foreign_keys = OFF;
            BEGIN TRANSACTION;
            CREATE TABLE accounts_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                provider_id TEXT NOT NULL,
                email TEXT NOT NULL,
                display_name TEXT NOT NULL,
                password_enc TEXT NOT NULL DEFAULT '',
                imap_host TEXT NOT NULL DEFAULT '',
                imap_port INTEGER NOT NULL DEFAULT 993,
                imap_security TEXT NOT NULL DEFAULT 'ssl',
                smtp_host TEXT NOT NULL DEFAULT '',
                smtp_port INTEGER NOT NULL DEFAULT 465,
                smtp_security TEXT NOT NULL DEFAULT 'ssl',
                color TEXT NOT NULL DEFAULT '#2563EB',
                is_demo INTEGER NOT NULL DEFAULT 0,
                is_enabled INTEGER NOT NULL DEFAULT 1,
                last_sync_at TEXT DEFAULT '',
                sync_status TEXT NOT NULL DEFAULT 'idle',
                sync_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(user_id, email)
            );
            INSERT INTO accounts_new (
                id, user_id, provider_id, email, display_name, password_enc,
                imap_host, imap_port, imap_security, smtp_host, smtp_port, smtp_security,
                color, is_demo, is_enabled, last_sync_at, sync_status, sync_error, created_at
            )
            SELECT
                id, {int(admin_id)}, provider_id, email, display_name, password_enc,
                imap_host, imap_port, imap_security, smtp_host, smtp_port, smtp_security,
                color, is_demo, is_enabled, last_sync_at, sync_status, sync_error, created_at
            FROM accounts;
            DROP TABLE accounts;
            ALTER TABLE accounts_new RENAME TO accounts;
            CREATE INDEX IF NOT EXISTS idx_accounts_user ON accounts(user_id);
            COMMIT;
            PRAGMA foreign_keys = ON;
            """
        )

        # 3. Add user_id to drafts and rules
        if "user_id" not in _table_columns(conn, "drafts"):
            conn.execute(f"ALTER TABLE drafts ADD COLUMN user_id INTEGER NOT NULL DEFAULT {int(admin_id)}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_drafts_user ON drafts(user_id, updated_at DESC)")

        if "user_id" not in _table_columns(conn, "rules"):
            conn.execute(f"ALTER TABLE rules ADD COLUMN user_id INTEGER NOT NULL DEFAULT {int(admin_id)}")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_rules_user ON rules(user_id)")

        # 4. Copy legacy personal preferences into user_settings for admin
        for key in ("theme", "block_remote_images", "sync_limit"):
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if row:
                conn.execute(
                    "INSERT OR IGNORE INTO user_settings (user_id, key, value) VALUES (?, ?, ?)",
                    (admin_id, key, row["value"]),
                )
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")


def _init_postgres_db() -> None:
    """Create multi-user schema and indexes in PostgreSQL (idempotent)."""
    ddl_statements = [
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            username TEXT NOT NULL UNIQUE,
            email TEXT NOT NULL DEFAULT '',
            display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            session_version INTEGER NOT NULL DEFAULT 1,
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            last_login_at TEXT NOT NULL DEFAULT ''
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (user_id, key)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS accounts (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            provider_id TEXT NOT NULL,
            email TEXT NOT NULL,
            display_name TEXT NOT NULL,
            password_enc TEXT NOT NULL DEFAULT '',
            imap_host TEXT NOT NULL DEFAULT '',
            imap_port INTEGER NOT NULL DEFAULT 993,
            imap_security TEXT NOT NULL DEFAULT 'ssl',
            smtp_host TEXT NOT NULL DEFAULT '',
            smtp_port INTEGER NOT NULL DEFAULT 465,
            smtp_security TEXT NOT NULL DEFAULT 'ssl',
            color TEXT NOT NULL DEFAULT '#2563EB',
            is_demo INTEGER NOT NULL DEFAULT 0,
            is_enabled INTEGER NOT NULL DEFAULT 1,
            last_sync_at TEXT DEFAULT '',
            sync_status TEXT NOT NULL DEFAULT 'idle',
            sync_error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            UNIQUE(user_id, email)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_accounts_user ON accounts(user_id)",
        """
        CREATE TABLE IF NOT EXISTS messages (
            id SERIAL PRIMARY KEY,
            account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
            remote_uid TEXT NOT NULL DEFAULT '',
            message_id TEXT NOT NULL DEFAULT '',
            folder TEXT NOT NULL DEFAULT 'INBOX',
            remote_folder TEXT NOT NULL DEFAULT 'INBOX',
            sender_name TEXT NOT NULL DEFAULT '',
            sender_email TEXT NOT NULL DEFAULT '',
            recipients TEXT NOT NULL DEFAULT '',
            cc TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            snippet TEXT NOT NULL DEFAULT '',
            body_text TEXT NOT NULL DEFAULT '',
            body_html TEXT NOT NULL DEFAULT '',
            raw_headers TEXT NOT NULL DEFAULT '',
            date_iso TEXT NOT NULL,
            is_read INTEGER NOT NULL DEFAULT 0,
            is_starred INTEGER NOT NULL DEFAULT 0,
            has_attachments INTEGER NOT NULL DEFAULT 0,
            category TEXT NOT NULL DEFAULT 'general',
            otp_code TEXT NOT NULL DEFAULT '',
            matched_rule TEXT NOT NULL DEFAULT '',
            in_reply_to TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_account_remote_uid
            ON messages(account_id, remote_folder, remote_uid)
            WHERE remote_uid != ''
        """,
        "CREATE INDEX IF NOT EXISTS idx_messages_folder_date ON messages(folder, date_iso DESC)",
        "CREATE INDEX IF NOT EXISTS idx_messages_account_folder ON messages(account_id, folder, date_iso DESC)",
        "CREATE INDEX IF NOT EXISTS idx_messages_category ON messages(category, date_iso DESC)",
        "CREATE INDEX IF NOT EXISTS idx_messages_unread_acct ON messages(folder, is_read, account_id)",
        "CREATE INDEX IF NOT EXISTS idx_messages_starred_date ON messages(is_starred, folder, date_iso DESC)",
        """
        CREATE TABLE IF NOT EXISTS attachments (
            id SERIAL PRIMARY KEY,
            message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
            filename TEXT NOT NULL,
            content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
            size_bytes INTEGER NOT NULL DEFAULT 0,
            storage_path TEXT NOT NULL,
            content_id TEXT NOT NULL DEFAULT '',
            content_blob BYTEA,
            created_at TEXT NOT NULL
        )
        """,
        "ALTER TABLE attachments ADD COLUMN IF NOT EXISTS content_blob BYTEA",
        "CREATE INDEX IF NOT EXISTS idx_attachments_msg ON attachments(message_id)",
        """
        CREATE TABLE IF NOT EXISTS drafts (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
            to_addr TEXT NOT NULL DEFAULT '',
            cc_addr TEXT NOT NULL DEFAULT '',
            bcc_addr TEXT NOT NULL DEFAULT '',
            subject TEXT NOT NULL DEFAULT '',
            body_html TEXT NOT NULL DEFAULT '',
            body_text TEXT NOT NULL DEFAULT '',
            reply_to_message_id INTEGER,
            updated_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_drafts_user ON drafts(user_id, updated_at DESC)",
        """
        CREATE TABLE IF NOT EXISTS rules (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            match_field TEXT NOT NULL DEFAULT 'any',
            match_operator TEXT NOT NULL DEFAULT 'contains',
            match_value TEXT NOT NULL,
            target_category TEXT NOT NULL DEFAULT 'general',
            action_star INTEGER NOT NULL DEFAULT 0,
            action_mark_read INTEGER NOT NULL DEFAULT 0,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_rules_user ON rules(user_id)",
        """
        CREATE TABLE IF NOT EXISTS sync_logs (
            id SERIAL PRIMARY KEY,
            account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
            status TEXT NOT NULL,
            fetched_count INTEGER NOT NULL DEFAULT 0,
            message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_sync_logs_account ON sync_logs(account_id, id DESC)",
    ]
    with get_conn() as conn:
        for stmt in ddl_statements:
            conn.execute(stmt)
        defaults = {
            "allow_registration": "true",
            "theme": "light",
            "block_remote_images": "true",
            "sync_limit": "40",
        }
        for key, val in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, val),
            )


def init_db() -> None:
    if USE_POSTGRES:
        _init_postgres_db()
        return

    with get_conn() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                email TEXT NOT NULL DEFAULT '',
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'user',
                session_version INTEGER NOT NULL DEFAULT 1,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                last_login_at TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS user_settings (
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                PRIMARY KEY (user_id, key)
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )

        # Check if legacy single-user tables exist and migrate cleanly
        existing_tables = {
            r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "accounts" in existing_tables:
            _migrate_single_to_multi_user(conn)

        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                provider_id TEXT NOT NULL,
                email TEXT NOT NULL,
                display_name TEXT NOT NULL,
                password_enc TEXT NOT NULL DEFAULT '',
                imap_host TEXT NOT NULL DEFAULT '',
                imap_port INTEGER NOT NULL DEFAULT 993,
                imap_security TEXT NOT NULL DEFAULT 'ssl',
                smtp_host TEXT NOT NULL DEFAULT '',
                smtp_port INTEGER NOT NULL DEFAULT 465,
                smtp_security TEXT NOT NULL DEFAULT 'ssl',
                color TEXT NOT NULL DEFAULT '#2563EB',
                is_demo INTEGER NOT NULL DEFAULT 0,
                is_enabled INTEGER NOT NULL DEFAULT 1,
                last_sync_at TEXT DEFAULT '',
                sync_status TEXT NOT NULL DEFAULT 'idle',
                sync_error TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE(user_id, email)
            );

            CREATE INDEX IF NOT EXISTS idx_accounts_user ON accounts(user_id);

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
                remote_uid TEXT NOT NULL DEFAULT '',
                message_id TEXT NOT NULL DEFAULT '',
                folder TEXT NOT NULL DEFAULT 'INBOX',
                remote_folder TEXT NOT NULL DEFAULT 'INBOX',
                sender_name TEXT NOT NULL DEFAULT '',
                sender_email TEXT NOT NULL DEFAULT '',
                recipients TEXT NOT NULL DEFAULT '',
                cc TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                snippet TEXT NOT NULL DEFAULT '',
                body_text TEXT NOT NULL DEFAULT '',
                body_html TEXT NOT NULL DEFAULT '',
                raw_headers TEXT NOT NULL DEFAULT '',
                date_iso TEXT NOT NULL,
                is_read INTEGER NOT NULL DEFAULT 0,
                is_starred INTEGER NOT NULL DEFAULT 0,
                has_attachments INTEGER NOT NULL DEFAULT 0,
                category TEXT NOT NULL DEFAULT 'general',
                otp_code TEXT NOT NULL DEFAULT '',
                matched_rule TEXT NOT NULL DEFAULT '',
                in_reply_to TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_account_remote_uid
                ON messages(account_id, remote_folder, remote_uid)
                WHERE remote_uid != '';

            CREATE INDEX IF NOT EXISTS idx_messages_folder_date
                ON messages(folder, date_iso DESC);

            CREATE INDEX IF NOT EXISTS idx_messages_account_folder
                ON messages(account_id, folder, date_iso DESC);

            CREATE INDEX IF NOT EXISTS idx_messages_category
                ON messages(category, date_iso DESC);

            CREATE INDEX IF NOT EXISTS idx_messages_unread_acct
                ON messages(folder, is_read, account_id);

            CREATE INDEX IF NOT EXISTS idx_messages_starred_date
                ON messages(is_starred, folder, date_iso DESC);

            CREATE TABLE IF NOT EXISTS attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                content_type TEXT NOT NULL DEFAULT 'application/octet-stream',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                storage_path TEXT NOT NULL,
                content_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                account_id INTEGER REFERENCES accounts(id) ON DELETE SET NULL,
                to_addr TEXT NOT NULL DEFAULT '',
                cc_addr TEXT NOT NULL DEFAULT '',
                bcc_addr TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL DEFAULT '',
                body_html TEXT NOT NULL DEFAULT '',
                body_text TEXT NOT NULL DEFAULT '',
                reply_to_message_id INTEGER,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_drafts_user ON drafts(user_id, updated_at DESC);

            CREATE TABLE IF NOT EXISTS rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                match_field TEXT NOT NULL DEFAULT 'any',
                match_operator TEXT NOT NULL DEFAULT 'contains',
                match_value TEXT NOT NULL,
                target_category TEXT NOT NULL DEFAULT 'general',
                action_star INTEGER NOT NULL DEFAULT 0,
                action_mark_read INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_rules_user ON rules(user_id);

            CREATE TABLE IF NOT EXISTS sync_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
                status TEXT NOT NULL,
                fetched_count INTEGER NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            """
        )

        # Global system defaults
        defaults = {
            "allow_registration": "true",
            "theme": "light",
            "block_remote_images": "true",
            "sync_limit": "40",
        }
        for key, val in defaults.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, val),
            )


# ---------------- Global & Per-User Settings ----------------

def get_setting(key: str, default: str = "") -> str:
    ck = ("setting", key)
    cached = _cache_get(ck)
    if cached is not _CACHE_MISS:
        return cached if cached is not None else default
    with get_readonly_conn() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        val = row["value"] if row else None
    _cache_set(ck, val, 15.0)
    return val if val is not None else default


def set_setting(key: str, value: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, str(value)),
        )


def get_user_settings(user_id: int) -> Dict[str, str]:
    ck = ("user_settings", user_id)
    cached = _cache_get(ck)
    if cached is not _CACHE_MISS:
        return cached
    defaults = {
        "theme": "light",
        "block_remote_images": "true",
        "sync_limit": "40",
    }
    with get_readonly_conn() as conn:
        rows = conn.execute(
            "SELECT key, value FROM user_settings WHERE user_id = ?", (user_id,)
        ).fetchall()
        for r in rows:
            defaults[r["key"]] = r["value"]
    _cache_set(ck, defaults, 15.0)
    return defaults


def get_user_setting(user_id: int, key: str, default: str = "") -> str:
    settings = get_user_settings(user_id)
    return settings.get(key, default)


def set_user_setting(user_id: int, key: str, value: str) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO user_settings (user_id, key, value) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id, key) DO UPDATE SET value = excluded.value",
            (user_id, key, str(value)),
        )


# ---------------- Users (Multi-User Auth & Admin) ----------------

def _serialize_user(row: Any) -> Dict[str, Any]:
    item = {
        "id": row["id"],
        "username": row["username"],
        "email": row["email"],
        "display_name": row["display_name"],
        "role": row["role"],
        "session_version": row["session_version"],
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"] or "",
    }
    if "account_count" in row.keys():
        item["account_count"] = int(row["account_count"] or 0)
    return item


def count_users() -> int:
    ck = ("count_users",)
    cached = _cache_get(ck)
    if cached is not _CACHE_MISS:
        return cached
    with get_readonly_conn() as conn:
        cnt = int(conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"] or 0)
    _cache_set(ck, cnt, 15.0)
    return cnt


def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    ck = ("user_by_id", user_id)
    cached = _cache_get(ck)
    if cached is not _CACHE_MISS:
        return cached
    with get_readonly_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        user = _serialize_user(row) if row else None
    _cache_set(ck, user, 8.0)
    return user


def get_user_by_username(username: str) -> Optional[Dict[str, Any]]:
    clean = (username or "").strip().lower()
    if not clean:
        return None
    with get_readonly_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (clean,)).fetchone()
        return _serialize_user(row) if row else None


def register_user(username: str, password: str, display_name: str = "", email: str = "") -> Dict[str, Any]:
    clean_username = (username or "").strip().lower()
    if not _USERNAME_RE.match(clean_username):
        raise ValueError("用户名需为 3–32 位字母或数字开头，仅支持字母、数字、下划线、点或短横线")

    policy_err = validate_access_password(password)
    if policy_err:
        raise ValueError(policy_err)

    clean_display = (display_name or clean_username).strip()[:40]
    clean_email = (email or "").strip().lower()[:120]
    now = utc_now_iso()
    pwd_hash = hash_password(password)

    with get_conn() as conn:
        # First registered user automatically becomes system administrator
        existing_cnt = conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        role = "admin" if existing_cnt == 0 else "user"
        try:
            cur = conn.execute(
                """
                INSERT INTO users (username, email, display_name, password_hash, role, session_version, is_active, created_at, last_login_at)
                VALUES (?, ?, ?, ?, ?, 1, 1, ?, ?)
                """,
                (clean_username, clean_email, clean_display, pwd_hash, role, now, now),
            )
        except _INTEGRITY_ERRORS:
            raise ValueError("该用户名已被注册，请换一个用户名")
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _serialize_user(row)


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    clean = (username or "").strip().lower()
    if not clean or not password:
        return None
    with get_readonly_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (clean,)).fetchone()
        if not row or not row["is_active"]:
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        user = _serialize_user(row)

    with get_conn() as conn:
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (utc_now_iso(), user["id"]))
    return user


def change_user_password(user_id: int, current_password: str, new_password: str) -> Dict[str, Any]:
    policy_err = validate_access_password(new_password)
    if policy_err:
        raise ValueError(policy_err)

    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise ValueError("用户不存在")
        if not verify_password(current_password, row["password_hash"]):
            raise PermissionError("当前登录密码不正确")
        new_ver = int(row["session_version"]) + 1
        conn.execute(
            "UPDATE users SET password_hash = ?, session_version = ? WHERE id = ?",
            (hash_password(new_password), new_ver, user_id),
        )
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _serialize_user(updated)


def bump_user_session_version(user_id: int) -> int:
    with get_conn() as conn:
        conn.execute("UPDATE users SET session_version = session_version + 1 WHERE id = ?", (user_id,))
        row = conn.execute("SELECT session_version FROM users WHERE id = ?", (user_id,)).fetchone()
        return int(row["session_version"]) if row else 1


def list_all_users() -> List[Dict[str, Any]]:
    with get_readonly_conn() as conn:
        rows = conn.execute(
            """
            SELECT u.*,
                   (SELECT COUNT(*) FROM accounts a WHERE a.user_id = u.id) AS account_count
            FROM users u
            ORDER BY u.id ASC
            """
        ).fetchall()
        return [_serialize_user(r) for r in rows]


def admin_set_user_active(target_user_id: int, is_active: bool) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
        if not row:
            return None
        if row["role"] == "admin" and not is_active:
            raise ValueError("不能禁用管理员账号")
        conn.execute(
            "UPDATE users SET is_active = ?, session_version = session_version + 1 WHERE id = ?",
            (1 if is_active else 0, target_user_id),
        )
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
        return _serialize_user(updated)


def admin_delete_user(target_user_id: int) -> bool:
    with get_conn() as conn:
        row = conn.execute("SELECT role FROM users WHERE id = ?", (target_user_id,)).fetchone()
        if not row:
            return False
        if row["role"] == "admin":
            raise ValueError("不能删除管理员账号")
        att_rows = conn.execute(
            """
            SELECT att.storage_path FROM attachments att
            JOIN messages m ON att.message_id = m.id
            JOIN accounts a ON m.account_id = a.id
            WHERE a.user_id = ?
            """,
            (target_user_id,),
        ).fetchall()
        for r in att_rows:
            _safe_unlink_attachment(r["storage_path"])
        cur = conn.execute("DELETE FROM users WHERE id = ?", (target_user_id,))
        return cur.rowcount > 0


# ---------------- Accounts (Strictly User-Scoped) ----------------

def _serialize_account(row: sqlite3.Row, include_secret: bool = False) -> Dict[str, Any]:
    provider = get_provider(row["provider_id"])
    item = {
        "id": row["id"],
        "user_id": row["user_id"],
        "provider_id": row["provider_id"],
        "provider_name": provider["name"],
        "provider_short": provider["short_name"],
        "email": row["email"],
        "display_name": row["display_name"],
        "imap_host": row["imap_host"],
        "imap_port": row["imap_port"],
        "imap_security": row["imap_security"],
        "smtp_host": row["smtp_host"],
        "smtp_port": row["smtp_port"],
        "smtp_security": row["smtp_security"],
        "color": row["color"] or provider["color"],
        "is_demo": bool(row["is_demo"]),
        "is_enabled": bool(row["is_enabled"]),
        "last_sync_at": row["last_sync_at"] or "",
        "sync_status": row["sync_status"] or "idle",
        "sync_error": row["sync_error"] or "",
        "created_at": row["created_at"],
    }
    if "unread_count" in row.keys():
        item["unread_count"] = int(row["unread_count"] or 0)
    if "total_count" in row.keys():
        item["total_count"] = int(row["total_count"] or 0)
    if include_secret:
        item["password"] = decrypt_secret(row["password_enc"]) if row["password_enc"] else ""
    return item


def list_accounts(user_id: int) -> List[Dict[str, Any]]:
    ck = ("list_accounts", user_id)
    cached = _cache_get(ck)
    if cached is not _CACHE_MISS:
        return cached
    with get_readonly_conn() as conn:
        rows = conn.execute(
            """
            SELECT a.*,
                   COALESCE(mc.unread_count, 0) AS unread_count,
                   COALESCE(mc.total_count, 0) AS total_count
            FROM accounts a
            LEFT JOIN (
                SELECT m.account_id,
                       SUM(CASE WHEN m.folder = 'INBOX' AND m.is_read = 0 THEN 1 ELSE 0 END) AS unread_count,
                       SUM(CASE WHEN m.folder != 'TRASH' THEN 1 ELSE 0 END) AS total_count
                FROM messages m
                JOIN accounts a2 ON a2.id = m.account_id
                WHERE a2.user_id = ?
                GROUP BY m.account_id
            ) mc ON mc.account_id = a.id
            WHERE a.user_id = ?
            ORDER BY a.is_demo ASC, a.id ASC
            """,
            (user_id, user_id),
        ).fetchall()
        res = [_serialize_account(r) for r in rows]
    _cache_set(ck, res, 12.0)
    return res


def get_account(account_id: int, user_id: Optional[int] = None, include_secret: bool = False) -> Optional[Dict[str, Any]]:
    with get_readonly_conn() as conn:
        if user_id is not None:
            row = conn.execute(
                "SELECT * FROM accounts WHERE id = ? AND user_id = ?", (account_id, user_id)
            ).fetchone()
        else:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            return None
        return _serialize_account(row, include_secret=include_secret)


def create_account(user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    provider = get_provider(data.get("provider_id", "custom"))
    email_addr = (data.get("email") or "").strip().lower()
    if not email_addr or "@" not in email_addr:
        raise ValueError("请填写有效的邮箱地址")

    display_name = (data.get("display_name") or email_addr.split("@")[0]).strip()
    is_demo = 1 if data.get("is_demo") else 0
    raw_password = data.get("password") or ""
    password_enc = "" if is_demo else encrypt_secret(raw_password)

    imap_host = (data.get("imap_host") or provider["imap_host"]).strip()
    imap_port = int(data.get("imap_port") or provider["imap_port"] or 993)
    imap_security = (data.get("imap_security") or provider["imap_security"] or "ssl").lower()
    smtp_host = (data.get("smtp_host") or provider["smtp_host"]).strip()
    smtp_port = int(data.get("smtp_port") or provider["smtp_port"] or 465)
    smtp_security = (data.get("smtp_security") or provider["smtp_security"] or "ssl").lower()
    color = (data.get("color") or provider["color"]).strip()
    now = utc_now_iso()

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO accounts (
                user_id, provider_id, email, display_name, password_enc,
                imap_host, imap_port, imap_security,
                smtp_host, smtp_port, smtp_security,
                color, is_demo, is_enabled, last_sync_at, sync_status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
            """,
            (
                user_id,
                provider["id"],
                email_addr,
                display_name,
                password_enc,
                imap_host,
                imap_port,
                imap_security,
                smtp_host,
                smtp_port,
                smtp_security,
                color,
                is_demo,
                now if is_demo else "",
                "ok" if is_demo else "idle",
                now,
            ),
        )
        account_id = cur.lastrowid
        row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return _serialize_account(row)


def update_account(user_id: int, account_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    existing = get_account(account_id, user_id=user_id, include_secret=True)
    if not existing:
        return None

    display_name = (data.get("display_name") or existing["display_name"]).strip()
    imap_host = (data.get("imap_host") or existing["imap_host"]).strip()
    imap_port = int(data.get("imap_port") or existing["imap_port"])
    imap_security = (data.get("imap_security") or existing["imap_security"]).lower()
    smtp_host = (data.get("smtp_host") or existing["smtp_host"]).strip()
    smtp_port = int(data.get("smtp_port") or existing["smtp_port"])
    smtp_security = (data.get("smtp_security") or existing["smtp_security"]).lower()
    color = (data.get("color") or existing["color"]).strip()
    is_enabled = 1 if data.get("is_enabled", existing["is_enabled"]) else 0

    new_password = data.get("password")
    with get_conn() as conn:
        if new_password is not None and new_password != "":
            password_enc = encrypt_secret(new_password)
            conn.execute(
                """
                UPDATE accounts SET
                    display_name = ?, password_enc = ?,
                    imap_host = ?, imap_port = ?, imap_security = ?,
                    smtp_host = ?, smtp_port = ?, smtp_security = ?,
                    color = ?, is_enabled = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    display_name, password_enc,
                    imap_host, imap_port, imap_security,
                    smtp_host, smtp_port, smtp_security,
                    color, is_enabled, account_id, user_id,
                ),
            )
        else:
            conn.execute(
                """
                UPDATE accounts SET
                    display_name = ?,
                    imap_host = ?, imap_port = ?, imap_security = ?,
                    smtp_host = ?, smtp_port = ?, smtp_security = ?,
                    color = ?, is_enabled = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    display_name,
                    imap_host, imap_port, imap_security,
                    smtp_host, smtp_port, smtp_security,
                    color, is_enabled, account_id, user_id,
                ),
            )
        row = conn.execute("SELECT * FROM accounts WHERE id = ? AND user_id = ?", (account_id, user_id)).fetchone()
        return _serialize_account(row) if row else None


def update_account_sync_state(
    account_id: int, status: str, error: str = "", fetched_count: int = 0, log_entry: bool = False
) -> None:
    now = utc_now_iso()
    with get_conn() as conn:
        if status == "ok":
            conn.execute(
                "UPDATE accounts SET sync_status = ?, sync_error = '', last_sync_at = ? WHERE id = ?",
                (status, now, account_id),
            )
        else:
            conn.execute(
                "UPDATE accounts SET sync_status = ?, sync_error = ? WHERE id = ?",
                (status, error[:600], account_id),
            )
        if log_entry:
            conn.execute(
                "INSERT INTO sync_logs (account_id, status, fetched_count, message, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (account_id, status, fetched_count, error[:500] if error else "同步完成", now),
            )


def delete_account(user_id: int, account_id: int) -> bool:
    with get_conn() as conn:
        owner_check = conn.execute(
            "SELECT id FROM accounts WHERE id = ? AND user_id = ?", (account_id, user_id)
        ).fetchone()
        if not owner_check:
            return False
        att_rows = conn.execute(
            """
            SELECT att.storage_path FROM attachments att
            JOIN messages m ON att.message_id = m.id
            WHERE m.account_id = ?
            """,
            (account_id,),
        ).fetchall()
        for r in att_rows:
            _safe_unlink_attachment(r["storage_path"])
        cur = conn.execute("DELETE FROM accounts WHERE id = ? AND user_id = ?", (account_id, user_id))
        return cur.rowcount > 0


def delete_all_demo_accounts(user_id: int) -> int:
    with get_readonly_conn() as conn:
        rows = conn.execute(
            "SELECT id FROM accounts WHERE user_id = ? AND is_demo = 1", (user_id,)
        ).fetchall()
        ids = [r["id"] for r in rows]
    for aid in ids:
        delete_account(user_id, aid)
    return len(ids)


def _safe_unlink_attachment(rel_path: str) -> None:
    if not rel_path or rel_path.startswith("demo/"):
        # Shared demo sample files may be referenced by multiple users' demo mailboxes
        return
    try:
        full = (ATTACHMENTS_DIR / rel_path).resolve()
        if str(full).startswith(str(ATTACHMENTS_DIR.resolve())) and full.is_file():
            full.unlink()
    except OSError:
        pass


# ---------------- Rules (Strictly User-Scoped) ----------------

def list_rules(user_id: int) -> List[Dict[str, Any]]:
    ck = ("list_rules", user_id)
    cached = _cache_get(ck)
    if cached is not _CACHE_MISS:
        return cached
    with get_readonly_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM rules WHERE user_id = ? ORDER BY id DESC", (user_id,)
        ).fetchall()
        res = [dict(r) for r in rows]
    _cache_set(ck, res, 15.0)
    return res


def create_rule(user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    name = (data.get("name") or "").strip()
    match_value = (data.get("match_value") or "").strip()
    if not name or not match_value:
        raise ValueError("规则名称和匹配关键词不能为空")

    match_field = data.get("match_field", "any")
    if match_field not in ("any", "sender", "subject", "body"):
        match_field = "any"
    match_operator = data.get("match_operator", "contains")
    if match_operator not in ("contains", "equals", "regex"):
        match_operator = "contains"
    if match_operator == "regex":
        validate_safe_regex(match_value)
    target_category = data.get("target_category", "general")
    action_star = 1 if data.get("action_star") else 0
    action_mark_read = 1 if data.get("action_mark_read") else 0
    enabled = 1 if data.get("enabled", True) else 0
    now = utc_now_iso()

    with get_conn() as conn:
        cur = conn.execute(
            """
            INSERT INTO rules (
                user_id, name, match_field, match_operator, match_value,
                target_category, action_star, action_mark_read, enabled, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                user_id, name, match_field, match_operator, match_value,
                target_category, action_star, action_mark_read, enabled, now,
            ),
        )
        row = conn.execute("SELECT * FROM rules WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def update_rule(user_id: int, rule_id: int, data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    with get_conn() as conn:
        existing = conn.execute(
            "SELECT * FROM rules WHERE id = ? AND user_id = ?", (rule_id, user_id)
        ).fetchone()
        if not existing:
            return None
        name = (data.get("name", existing["name"]) or "").strip()
        match_field = data.get("match_field", existing["match_field"])
        match_operator = data.get("match_operator", existing["match_operator"])
        match_value = (data.get("match_value", existing["match_value"]) or "").strip()
        if match_operator == "regex":
            validate_safe_regex(match_value)
        target_category = data.get("target_category", existing["target_category"])
        action_star = 1 if data.get("action_star", existing["action_star"]) else 0
        action_mark_read = 1 if data.get("action_mark_read", existing["action_mark_read"]) else 0
        enabled = 1 if data.get("enabled", existing["enabled"]) else 0

        conn.execute(
            """
            UPDATE rules SET
                name = ?, match_field = ?, match_operator = ?, match_value = ?,
                target_category = ?, action_star = ?, action_mark_read = ?, enabled = ?
            WHERE id = ? AND user_id = ?
            """,
            (
                name, match_field, match_operator, match_value,
                target_category, action_star, action_mark_read, enabled, rule_id, user_id,
            ),
        )
        row = conn.execute("SELECT * FROM rules WHERE id = ? AND user_id = ?", (rule_id, user_id)).fetchone()
        return dict(row) if row else None


def delete_rule(user_id: int, rule_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM rules WHERE id = ? AND user_id = ?", (rule_id, user_id))
        return cur.rowcount > 0


def reclassify_all_messages(user_id: int) -> int:
    rules = list_rules(user_id)
    updated = 0
    with get_conn() as conn:
        rows = conn.execute(
            """
            SELECT m.id, m.sender_name, m.sender_email, m.subject, m.body_text, m.is_starred, m.is_read
            FROM messages m
            JOIN accounts a ON a.id = m.account_id
            WHERE a.user_id = ?
            """,
            (user_id,),
        ).fetchall()
        for r in rows:
            sender = f"{r['sender_name']} <{r['sender_email']}>"
            cat, otp, effects = classify_message(sender, r["subject"], r["body_text"], rules)
            new_star = 1 if (r["is_starred"] or effects["auto_star"]) else 0
            new_read = 1 if (r["is_read"] or effects["auto_read"]) else 0
            conn.execute(
                """
                UPDATE messages
                SET category = ?, otp_code = ?, matched_rule = ?, is_starred = ?, is_read = ?
                WHERE id = ?
                """,
                (cat, otp, effects["matched_rule"], new_star, new_read, r["id"]),
            )
            updated += 1
    return updated


# ---------------- Messages & Attachments (Strictly User-Scoped) ----------------

def save_message_with_attachments(
    user_id: int,
    msg_data: Dict[str, Any],
    attachments: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[int, bool]:
    rules = list_rules(user_id)
    sender_combined = f"{msg_data.get('sender_name', '')} <{msg_data.get('sender_email', '')}>"
    cat, otp, effects = classify_message(
        sender_combined,
        msg_data.get("subject", ""),
        msg_data.get("body_text", ""),
        rules,
    )
    if msg_data.get("category"):
        cat = msg_data["category"]
    if msg_data.get("otp_code"):
        otp = msg_data["otp_code"]

    is_starred = 1 if (msg_data.get("is_starred") or effects["auto_star"]) else 0
    is_read = 1 if (msg_data.get("is_read") or effects["auto_read"]) else 0
    att_list = attachments or []
    has_attachments = 1 if att_list else 0
    now = utc_now_iso()

    with get_conn() as conn:
        remote_uid = msg_data.get("remote_uid") or ""
        remote_folder = msg_data.get("remote_folder") or msg_data.get("folder") or "INBOX"
        if remote_uid:
            existing = conn.execute(
                "SELECT id FROM messages WHERE account_id = ? AND remote_folder = ? AND remote_uid = ?",
                (msg_data["account_id"], remote_folder, remote_uid),
            ).fetchone()
            if existing:
                return existing["id"], False

        cur = conn.execute(
            """
            INSERT INTO messages (
                account_id, remote_uid, message_id, folder, remote_folder,
                sender_name, sender_email, recipients, cc,
                subject, snippet, body_text, body_html, raw_headers,
                date_iso, is_read, is_starred, has_attachments,
                category, otp_code, matched_rule, in_reply_to, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                msg_data["account_id"],
                remote_uid,
                msg_data.get("message_id", ""),
                msg_data.get("folder", "INBOX"),
                remote_folder,
                msg_data.get("sender_name", ""),
                msg_data.get("sender_email", ""),
                msg_data.get("recipients", ""),
                msg_data.get("cc", ""),
                msg_data.get("subject", "(无主题)"),
                msg_data.get("snippet", ""),
                msg_data.get("body_text", ""),
                msg_data.get("body_html", ""),
                msg_data.get("raw_headers", ""),
                msg_data.get("date_iso", now),
                is_read,
                is_starred,
                has_attachments,
                cat,
                otp,
                effects["matched_rule"],
                msg_data.get("in_reply_to", ""),
                now,
            ),
        )
        msg_id = cur.lastrowid

        for att in att_list:
            if USE_POSTGRES:
                conn.execute(
                    """
                    INSERT INTO attachments (
                        message_id, filename, content_type, size_bytes, storage_path, content_id, content_blob, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg_id,
                        att["filename"],
                        att.get("content_type", "application/octet-stream"),
                        att.get("size_bytes", 0),
                        att["storage_path"],
                        att.get("content_id", ""),
                        att.get("content_blob"),
                        now,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO attachments (
                        message_id, filename, content_type, size_bytes, storage_path, content_id, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg_id,
                        att["filename"],
                        att.get("content_type", "application/octet-stream"),
                        att.get("size_bytes", 0),
                        att["storage_path"],
                        att.get("content_id", ""),
                        now,
                    ),
                )
        return msg_id, True


def save_messages_batch(
    user_id: int,
    items: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]],
) -> int:
    """Classify outside the write lock and insert an entire batch in one SQLite transaction."""
    if not items:
        return 0

    rules = list_rules(user_id)
    now = utc_now_iso()
    prepared: List[Tuple[Dict[str, Any], List[Dict[str, Any]], int, int, str, Optional[str], Optional[str], str, str]] = []

    for msg_data, attachments in items:
        sender_combined = f"{msg_data.get('sender_name', '')} <{msg_data.get('sender_email', '')}>"
        cat, otp, effects = classify_message(
            sender_combined,
            msg_data.get("subject", ""),
            msg_data.get("body_text", ""),
            rules,
        )
        if msg_data.get("category"):
            cat = msg_data["category"]
        if msg_data.get("otp_code"):
            otp = msg_data["otp_code"]

        is_starred = 1 if (msg_data.get("is_starred") or effects["auto_star"]) else 0
        is_read = 1 if (msg_data.get("is_read") or effects["auto_read"]) else 0
        att_list = attachments or []
        remote_uid = msg_data.get("remote_uid") or ""
        remote_folder = msg_data.get("remote_folder") or msg_data.get("folder") or "INBOX"
        prepared.append((msg_data, att_list, is_read, is_starred, cat, otp, effects["matched_rule"], remote_uid, remote_folder))

    inserted_count = 0
    with get_conn() as conn:
        for msg_data, att_list, is_read, is_starred, cat, otp, matched_rule, remote_uid, remote_folder in prepared:
            if remote_uid:
                existing = conn.execute(
                    "SELECT id FROM messages WHERE account_id = ? AND remote_folder = ? AND remote_uid = ?",
                    (msg_data["account_id"], remote_folder, remote_uid),
                ).fetchone()
                if existing:
                    continue

            cur = conn.execute(
                """
                INSERT INTO messages (
                    account_id, remote_uid, message_id, folder, remote_folder,
                    sender_name, sender_email, recipients, cc,
                    subject, snippet, body_text, body_html, raw_headers,
                    date_iso, is_read, is_starred, has_attachments,
                    category, otp_code, matched_rule, in_reply_to, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_data["account_id"],
                    remote_uid,
                    msg_data.get("message_id", ""),
                    msg_data.get("folder", "INBOX"),
                    remote_folder,
                    msg_data.get("sender_name", ""),
                    msg_data.get("sender_email", ""),
                    msg_data.get("recipients", ""),
                    msg_data.get("cc", ""),
                    msg_data.get("subject", "(无主题)"),
                    msg_data.get("snippet", ""),
                    msg_data.get("body_text", ""),
                    msg_data.get("body_html", ""),
                    msg_data.get("raw_headers", ""),
                    msg_data.get("date_iso", now),
                    is_read,
                    is_starred,
                    1 if att_list else 0,
                    cat,
                    otp,
                    matched_rule,
                    msg_data.get("in_reply_to", ""),
                    now,
                ),
            )
            msg_id = cur.lastrowid
            inserted_count += 1

            for att in att_list:
                if USE_POSTGRES:
                    conn.execute(
                        """
                        INSERT INTO attachments (
                            message_id, filename, content_type, size_bytes, storage_path, content_id, content_blob, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            msg_id,
                            att["filename"],
                            att.get("content_type", "application/octet-stream"),
                            att.get("size_bytes", 0),
                            att["storage_path"],
                            att.get("content_id", ""),
                            att.get("content_blob"),
                            now,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO attachments (
                            message_id, filename, content_type, size_bytes, storage_path, content_id, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            msg_id,
                            att["filename"],
                            att.get("content_type", "application/octet-stream"),
                            att.get("size_bytes", 0),
                            att["storage_path"],
                            att.get("content_id", ""),
                            now,
                        ),
                    )
    return inserted_count


def list_messages(
    user_id: int,
    folder: str = "INBOX",
    account_id: Optional[int] = None,
    category: Optional[str] = None,
    unread_only: bool = False,
    starred_only: bool = False,
    has_attachments: bool = False,
    search: str = "",
    limit: int = 80,
    offset: int = 0,
) -> Dict[str, Any]:
    clauses: List[str] = ["a.user_id = ?"]
    params: List[Any] = [user_id]

    if folder == "ALL":
        clauses.append("m.folder != 'TRASH'")
    elif folder == "UNREAD":
        clauses.append("m.folder = 'INBOX' AND m.is_read = 0")
    elif folder == "STARRED":
        clauses.append("m.folder != 'TRASH' AND m.is_starred = 1")
    else:
        clauses.append("m.folder = ?")
        params.append(folder)

    if account_id:
        clauses.append("m.account_id = ?")
        params.append(account_id)

    if category and category != "all":
        clauses.append("m.category = ?")
        params.append(category)

    if unread_only:
        clauses.append("m.is_read = 0")

    if starred_only:
        clauses.append("m.is_starred = 1")

    if has_attachments:
        clauses.append("m.has_attachments = 1")

    q = (search or "").strip()
    ck = (
        "list_messages",
        user_id,
        folder,
        account_id,
        category,
        unread_only,
        starred_only,
        has_attachments,
        q.lower(),
        limit,
        offset,
    )
    cached = _cache_get(ck)
    if cached is not _CACHE_MISS:
        return cached

    if q:
        like = f"%{q.lower()}%"
        clauses.append(
            "(LOWER(m.subject) LIKE ? OR LOWER(m.sender_name) LIKE ? OR LOWER(m.sender_email) LIKE ? "
            "OR LOWER(m.body_text) LIKE ? OR LOWER(m.otp_code) LIKE ? OR LOWER(m.recipients) LIKE ?)"
        )
        params.extend([like, like, like, like, like, like])

    where_sql = " AND ".join(clauses)

    with get_readonly_conn() as conn:
        rows = conn.execute(
            f"""
            SELECT m.id, m.account_id, m.folder, m.sender_name, m.sender_email,
                   m.recipients, m.subject, m.snippet, m.date_iso,
                   m.is_read, m.is_starred, m.has_attachments,
                   m.category, m.otp_code, m.matched_rule,
                   a.email AS account_email, a.display_name AS account_name,
                   a.provider_id, a.color AS account_color, a.is_demo AS account_is_demo,
                   COUNT(*) OVER() AS _total_cnt
            FROM messages m
            JOIN accounts a ON a.id = m.account_id
            WHERE {where_sql}
            ORDER BY m.date_iso DESC, m.id DESC
            LIMIT ? OFFSET ?
            """,
            params + [limit, offset],
        ).fetchall()

        if rows:
            total = int(rows[0]["_total_cnt"] or 0)
        elif offset == 0:
            total = 0
        else:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM messages m JOIN accounts a ON a.id = m.account_id WHERE {where_sql}",
                    params,
                ).fetchone()["cnt"]
                or 0
            )

        items = []
        for r in rows:
            provider = get_provider(r["provider_id"])
            items.append(
                {
                    "id": r["id"],
                    "account_id": r["account_id"],
                    "account_email": r["account_email"],
                    "account_name": r["account_name"],
                    "account_color": r["account_color"] or provider["color"],
                    "provider_id": r["provider_id"],
                    "provider_name": provider["name"],
                    "provider_short": provider["short_name"],
                    "account_is_demo": bool(r["account_is_demo"]),
                    "folder": r["folder"],
                    "sender_name": r["sender_name"] or r["sender_email"],
                    "sender_email": r["sender_email"],
                    "recipients": r["recipients"],
                    "subject": r["subject"] or "(无主题)",
                    "snippet": r["snippet"],
                    "date_iso": r["date_iso"],
                    "is_read": bool(r["is_read"]),
                    "is_starred": bool(r["is_starred"]),
                    "has_attachments": bool(r["has_attachments"]),
                    "category": r["category"],
                    "otp_code": r["otp_code"],
                    "matched_rule": r["matched_rule"],
                }
            )
        res = {"items": items, "total": total}
        _cache_set(ck, res, 10.0)
        return res


def get_message_detail(user_id: int, message_id: int) -> Optional[Dict[str, Any]]:
    with get_readonly_conn() as conn:
        row = conn.execute(
            """
            SELECT m.*,
                   a.email AS account_email, a.display_name AS account_name,
                   a.provider_id, a.color AS account_color, a.is_demo AS account_is_demo
            FROM messages m
            JOIN accounts a ON a.id = m.account_id
            WHERE m.id = ? AND a.user_id = ?
            """,
            (message_id, user_id),
        ).fetchone()
        if not row:
            return None

        atts = conn.execute(
            "SELECT id, filename, content_type, size_bytes, content_id FROM attachments WHERE message_id = ? ORDER BY id ASC",
            (message_id,),
        ).fetchall()

        provider = get_provider(row["provider_id"])
        return {
            "id": row["id"],
            "account_id": row["account_id"],
            "account_email": row["account_email"],
            "account_name": row["account_name"],
            "account_color": row["account_color"] or provider["color"],
            "provider_id": row["provider_id"],
            "provider_name": provider["name"],
            "provider_short": provider["short_name"],
            "account_is_demo": bool(row["account_is_demo"]),
            "remote_uid": row["remote_uid"],
            "message_id": row["message_id"],
            "folder": row["folder"],
            "remote_folder": row["remote_folder"],
            "sender_name": row["sender_name"] or row["sender_email"],
            "sender_email": row["sender_email"],
            "recipients": row["recipients"],
            "cc": row["cc"],
            "subject": row["subject"] or "(无主题)",
            "snippet": row["snippet"],
            "body_text": row["body_text"],
            "body_html": row["body_html"],
            "raw_headers": row["raw_headers"],
            "date_iso": row["date_iso"],
            "is_read": bool(row["is_read"]),
            "is_starred": bool(row["is_starred"]),
            "has_attachments": bool(row["has_attachments"]),
            "category": row["category"],
            "otp_code": row["otp_code"],
            "matched_rule": row["matched_rule"],
            "in_reply_to": row["in_reply_to"],
            "attachments": [dict(a) for a in atts],
        }


def update_message_flags(
    user_id: int,
    message_id: int,
    is_read: Optional[bool] = None,
    is_starred: Optional[bool] = None,
    folder: Optional[str] = None,
    category: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    updates: List[str] = []
    params: List[Any] = []
    if is_read is not None:
        updates.append("is_read = ?")
        params.append(1 if is_read else 0)
    if is_starred is not None:
        updates.append("is_starred = ?")
        params.append(1 if is_starred else 0)
    if folder is not None:
        updates.append("folder = ?")
        params.append(folder)
    if category is not None:
        updates.append("category = ?")
        params.append(category)

    if not updates:
        return get_message_detail(user_id, message_id)

    params.extend([message_id, user_id])
    with get_conn() as conn:
        cur = conn.execute(
            f"""
            UPDATE messages SET {', '.join(updates)}
            WHERE id = ? AND account_id IN (SELECT id FROM accounts WHERE user_id = ?)
            """,
            params,
        )
        if cur.rowcount == 0:
            return None
    return get_message_detail(user_id, message_id)


def bulk_update_messages(user_id: int, message_ids: List[int], action: str) -> int:
    if not message_ids:
        return 0
    placeholders = ",".join("?" for _ in message_ids)
    scope_clause = f"id IN ({placeholders}) AND account_id IN (SELECT id FROM accounts WHERE user_id = ?)"
    params = list(message_ids) + [user_id]
    with get_conn() as conn:
        if action == "mark_read":
            cur = conn.execute(f"UPDATE messages SET is_read = 1 WHERE {scope_clause}", params)
        elif action == "mark_unread":
            cur = conn.execute(f"UPDATE messages SET is_read = 0 WHERE {scope_clause}", params)
        elif action == "star":
            cur = conn.execute(f"UPDATE messages SET is_starred = 1 WHERE {scope_clause}", params)
        elif action == "unstar":
            cur = conn.execute(f"UPDATE messages SET is_starred = 0 WHERE {scope_clause}", params)
        elif action == "trash":
            cur = conn.execute(f"UPDATE messages SET folder = 'TRASH' WHERE {scope_clause}", params)
        elif action == "restore":
            cur = conn.execute(f"UPDATE messages SET folder = 'INBOX' WHERE {scope_clause}", params)
        elif action == "delete_forever":
            att_rows = conn.execute(
                f"""
                SELECT att.storage_path FROM attachments att
                JOIN messages m ON m.id = att.message_id
                JOIN accounts a ON a.id = m.account_id
                WHERE m.id IN ({placeholders}) AND a.user_id = ?
                """,
                params,
            ).fetchall()
            for r in att_rows:
                _safe_unlink_attachment(r["storage_path"])
            cur = conn.execute(f"DELETE FROM messages WHERE {scope_clause}", params)
        else:
            return 0
        return cur.rowcount


def delete_message_permanently(user_id: int, message_id: int) -> bool:
    return bulk_update_messages(user_id, [message_id], "delete_forever") > 0


def get_attachment(user_id: int, attachment_id: int) -> Optional[Dict[str, Any]]:
    with get_readonly_conn() as conn:
        row = conn.execute(
            """
            SELECT att.*, m.account_id, m.remote_folder, m.remote_uid
            FROM attachments att
            JOIN messages m ON m.id = att.message_id
            JOIN accounts a ON a.id = m.account_id
            WHERE att.id = ? AND a.user_id = ?
            """,
            (attachment_id, user_id),
        ).fetchone()
        return dict(row) if row else None


def update_attachment_storage(attachment_id: int, storage_path: str, size_bytes: int) -> None:
    with get_conn() as conn:
        conn.execute(
            "UPDATE attachments SET storage_path = ?, size_bytes = ? WHERE id = ?",
            (storage_path, int(size_bytes), attachment_id),
        )


# ---------------- Drafts (Strictly User-Scoped) ----------------

def list_drafts(user_id: int, account_id: Optional[int] = None) -> List[Dict[str, Any]]:
    with get_readonly_conn() as conn:
        if account_id:
            rows = conn.execute(
                """
                SELECT d.*, a.email AS account_email, a.display_name AS account_name, a.color AS account_color
                FROM drafts d
                LEFT JOIN accounts a ON a.id = d.account_id
                WHERE d.user_id = ? AND d.account_id = ?
                ORDER BY d.updated_at DESC
                """,
                (user_id, account_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT d.*, a.email AS account_email, a.display_name AS account_name, a.color AS account_color
                FROM drafts d
                LEFT JOIN accounts a ON a.id = d.account_id
                WHERE d.user_id = ?
                ORDER BY d.updated_at DESC
                """,
                (user_id,),
            ).fetchall()
        return [dict(r) for r in rows]


def save_draft(user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    now = utc_now_iso()
    draft_id = data.get("id")
    account_id = data.get("account_id") or None
    if account_id:
        if not get_account(int(account_id), user_id=user_id):
            raise ValueError("所选发件账号不属于当前用户")
    to_addr = (data.get("to_addr") or "").strip()
    cc_addr = (data.get("cc_addr") or "").strip()
    bcc_addr = (data.get("bcc_addr") or "").strip()
    subject = (data.get("subject") or "").strip()
    body_html = data.get("body_html") or ""
    body_text = data.get("body_text") or ""
    reply_to_message_id = data.get("reply_to_message_id") or None

    with get_conn() as conn:
        if draft_id:
            cur = conn.execute(
                """
                UPDATE drafts SET
                    account_id = ?, to_addr = ?, cc_addr = ?, bcc_addr = ?,
                    subject = ?, body_html = ?, body_text = ?, reply_to_message_id = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    account_id, to_addr, cc_addr, bcc_addr,
                    subject, body_html, body_text, reply_to_message_id, now, draft_id, user_id,
                ),
            )
            if cur.rowcount == 0:
                raise ValueError("草稿不存在或无权编辑")
            row_id = draft_id
        else:
            cur = conn.execute(
                """
                INSERT INTO drafts (
                    user_id, account_id, to_addr, cc_addr, bcc_addr,
                    subject, body_html, body_text, reply_to_message_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id, account_id, to_addr, cc_addr, bcc_addr,
                    subject, body_html, body_text, reply_to_message_id, now,
                ),
            )
            row_id = cur.lastrowid
        row = conn.execute("SELECT * FROM drafts WHERE id = ? AND user_id = ?", (row_id, user_id)).fetchone()
        return dict(row)


def delete_draft(user_id: int, draft_id: int) -> bool:
    with get_conn() as conn:
        cur = conn.execute("DELETE FROM drafts WHERE id = ? AND user_id = ?", (draft_id, user_id))
        return cur.rowcount > 0


# ---------------- Counts & Analytics (Strictly User-Scoped) ----------------

def get_fast_counts(user_id: int, account_id: Optional[int] = None) -> Dict[str, Any]:
    ck = ("fast_counts", user_id, account_id)
    cached = _cache_get(ck)
    if cached is not _CACHE_MISS:
        return cached

    acc_clause = " AND m.account_id = ?" if account_id else ""
    acc_params = (user_id, account_id) if account_id else (user_id,)

    def _q_agg():
        with get_readonly_conn() as conn:
            return conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN m.folder = 'INBOX' THEN 1 ELSE 0 END) AS inbox_total,
                    SUM(CASE WHEN m.folder = 'INBOX' AND m.is_read = 0 THEN 1 ELSE 0 END) AS inbox_unread,
                    SUM(CASE WHEN m.folder != 'TRASH' AND m.is_starred = 1 THEN 1 ELSE 0 END) AS starred_total,
                    SUM(CASE WHEN m.folder = 'SENT' THEN 1 ELSE 0 END) AS sent_total,
                    SUM(CASE WHEN m.folder = 'TRASH' THEN 1 ELSE 0 END) AS trash_total
                FROM messages m
                JOIN accounts a ON a.id = m.account_id
                WHERE a.user_id = ?{acc_clause}
                """,
                acc_params,
            ).fetchone()

    def _q_drafts():
        with get_readonly_conn() as conn:
            if account_id:
                return conn.execute(
                    "SELECT COUNT(*) c FROM drafts WHERE user_id = ? AND account_id = ?",
                    (user_id, account_id),
                ).fetchone()["c"]
            return conn.execute(
                "SELECT COUNT(*) c FROM drafts WHERE user_id = ?", (user_id,)
            ).fetchone()["c"]

    def _q_cats():
        with get_readonly_conn() as conn:
            return conn.execute(
                f"""
                SELECT m.category,
                       COUNT(*) AS total,
                       SUM(CASE WHEN m.is_read = 0 THEN 1 ELSE 0 END) AS unread
                FROM messages m
                JOIN accounts a ON a.id = m.account_id
                WHERE a.user_id = ? AND m.folder = 'INBOX'{acc_clause}
                GROUP BY m.category
                """,
                acc_params,
            ).fetchall()

    def _q_accs():
        with get_readonly_conn() as conn:
            return conn.execute(
                """
                SELECT m.account_id,
                       SUM(CASE WHEN m.folder = 'INBOX' AND m.is_read = 0 THEN 1 ELSE 0 END) AS unread_count,
                       SUM(CASE WHEN m.folder != 'TRASH' THEN 1 ELSE 0 END) AS total_count
                FROM messages m
                JOIN accounts a ON a.id = m.account_id
                WHERE a.user_id = ?
                GROUP BY m.account_id
                """,
                (user_id,),
            ).fetchall()

    if USE_POSTGRES:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            f_agg = pool.submit(_q_agg)
            f_dr = pool.submit(_q_drafts)
            f_cat = pool.submit(_q_cats)
            f_acc = pool.submit(_q_accs)
            agg = f_agg.result()
            drafts_total = f_dr.result()
            cat_rows = f_cat.result()
            acc_rows = f_acc.result()
    else:
        agg = _q_agg()
        drafts_total = _q_drafts()
        cat_rows = _q_cats()
        acc_rows = _q_accs()

    cat_lookup = {r["category"]: {"total": int(r["total"] or 0), "unread": int(r["unread"] or 0)} for r in cat_rows}
    categories = [{**c, **cat_lookup.get(c["id"], {"total": 0, "unread": 0})} for c in CATEGORIES]
    account_counts = {
        str(r["account_id"]): {
            "unread_count": int(r["unread_count"] or 0),
            "total_count": int(r["total_count"] or 0),
        }
        for r in acc_rows
    }

    res = {
        "account_id": account_id,
        "folders": {
            "INBOX": int(agg["inbox_total"] or 0),
            "UNREAD": int(agg["inbox_unread"] or 0),
            "STARRED": int(agg["starred_total"] or 0),
            "SENT": int(agg["sent_total"] or 0),
            "DRAFTS": int(drafts_total or 0),
            "TRASH": int(agg["trash_total"] or 0),
        },
        "categories": categories,
        "account_counts": account_counts,
    }
    _cache_set(ck, res, 12.0)
    return res


def get_summary_stats(user_id: int, account_id: Optional[int] = None) -> Dict[str, Any]:
    counts = get_fast_counts(user_id=user_id, account_id=account_id)
    with get_readonly_conn() as conn:
        if account_id:
            att_row = conn.execute(
                """
                SELECT COUNT(*) cnt, COALESCE(SUM(att.size_bytes), 0) s
                FROM attachments att
                JOIN messages m ON m.id = att.message_id
                JOIN accounts a ON a.id = m.account_id
                WHERE a.user_id = ? AND m.account_id = ?
                """,
                (user_id, account_id),
            ).fetchone()
        else:
            att_row = conn.execute(
                """
                SELECT COUNT(*) cnt, COALESCE(SUM(att.size_bytes), 0) s
                FROM attachments att
                JOIN messages m ON m.id = att.message_id
                JOIN accounts a ON a.id = m.account_id
                WHERE a.user_id = ?
                """,
                (user_id,),
            ).fetchone()

        recent_logs = conn.execute(
            """
            SELECT l.*, a.email AS account_email, a.provider_id
            FROM sync_logs l
            JOIN accounts a ON a.id = l.account_id
            WHERE a.user_id = ?
            ORDER BY l.id DESC LIMIT 12
            """,
            (user_id,),
        ).fetchall()

        db_bytes = 0
        if USE_POSTGRES:
            try:
                sz_row = conn.execute("SELECT pg_database_size(current_database()) AS sz").fetchone()
                db_bytes = int(sz_row["sz"] or 0) if sz_row else 0
            except Exception:
                db_bytes = 0
        elif DB_PATH.exists():
            db_bytes = DB_PATH.stat().st_size

        return {
            "account_id": account_id,
            "folders": counts["folders"],
            "categories": counts["categories"],
            "storage": {
                "attachments_count": int(att_row["cnt"] or 0),
                "attachments_bytes": int(att_row["s"] or 0),
                "db_bytes": db_bytes,
            },
            "recent_sync_logs": [dict(r) for r in recent_logs],
        }
