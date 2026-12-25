"""Connection to the shared MariaDB database (the same one soap-cat keeps its donors in).

Set DATABASE in constants.py to turn it on. Without it, everything that records to the database is skipped.
Queries run in a worker thread so a slow database never blocks the bot.
"""

import asyncio
import threading
import time
from pathlib import Path

import constants

try:
    import mysql.connector
    from mysql.connector import errors as mysql_errors
except ImportError:  # the bot still runs without it, just without the database
    mysql = None

CONFIG = getattr(constants, "DATABASE", None)
SCHEMA_FILE = Path(__file__).parent / "database.sql"

_lock = threading.Lock()
_conn = None
_schema_ready = False
_schema_lock: asyncio.Lock | None = None  # startup calls arrive together, so only one sets up the schema
_down_until = 0.0  # after a failed connection, skip the database for a bit instead of waiting on it every time
DOWN_SECONDS = 60

# MariaDB errors that mean a migration already ran: duplicate column, duplicate key, nothing left to drop
ALREADY_APPLIED_ERRORS = {1060, 1061, 1091}

# Changes to tables that already exist, applied once each in order (database.sql only creates missing tables).
# Add new ones to the end, never edit or remove one that has shipped.
MIGRATIONS: list[str] = [
    # 1: blocked SOAP and NNID attempts while restricted, so they can be pinged when it ends
    """ALTER TABLE restrictions
       ADD COLUMN soap_attempts INT UNSIGNED NOT NULL DEFAULT 0 AFTER end_reason,
       ADD COLUMN nnid_attempts INT UNSIGNED NOT NULL DEFAULT 0 AFTER soap_attempts""",
    # 2: the helpee's answer to "Does the eShop launch successfully?", so SOAPs that didn't work aren't limited
    """ALTER TABLE transfers
       ADD COLUMN eshop_works TINYINT(1) NULL COMMENT '1 yes, 0 no, NULL not answered' AFTER message_id,
       ADD COLUMN eshop_answered_by BIGINT UNSIGNED NULL AFTER eshop_works,
       ADD COLUMN eshop_answered_at DATETIME NULL AFTER eshop_answered_by""",
    # 3: case notes are kept here instead of case_notes.json, and this says when they go in the topic
    """ALTER TABLE channels
       ADD COLUMN case_setup_complete TINYINT(1) NOT NULL DEFAULT 0
           COMMENT 'step 1 and step 2 are done, so case notes are shown in the topic' AFTER case_notes""",
    # 4: the eShop answer and manual completions look up a channel's transfers
    "ALTER TABLE transfers ADD KEY idx_channel (channel_id, kind, completed_at)",
    # 5: .nocomputer looks for pair codes handed out in the last few days
    "ALTER TABLE channels ADD KEY idx_pair_code_at (pair_code_at)",
    # 6: a channel that was ever manual keeps its inactivity timer off, even after it goes back to auto
    """ALTER TABLE channels
       ADD COLUMN keep_open TINYINT(1) NOT NULL DEFAULT 0
           COMMENT 'was in the manual category, so no inactivity reminders' AFTER case_setup_complete""",
    # 7: the links that were in #3ds-support-info by hand, so Maidy's embed starts with them
    """INSERT IGNORE INTO support_links (section, label, url, added_at) VALUES
       ('📖 Guides', '3DS Hacks Guide', 'https://3ds.hacks.guide/', UTC_TIMESTAMP()),
       ('📖 Guides', 'Hacks Guide Wiki', 'https://wiki.hacks.guide/', UTC_TIMESTAMP()),
       ('💬 Reddit', 'r/3DS', 'https://www.reddit.com/r/3DS/', UTC_TIMESTAMP()),
       ('💬 Reddit', 'r/3dspiracy', 'https://www.reddit.com/r/3dspiracy/', UTC_TIMESTAMP()),
       ('💬 Reddit', 'r/3dspiracy wiki', 'https://www.reddit.com/r/3dspiracy/wiki/index/', UTC_TIMESTAMP()),
       ('🎮 Discord servers', 'Nintendo Homebrew (3DS Hacks Guide)', 'https://discord.com/invite/MWxPgEp', UTC_TIMESTAMP()),
       ('🎮 Discord servers', 'Pretendo Network', 'https://discord.gg/EwRMBN7eJy', UTC_TIMESTAMP())""",
    # 8: support link headings in title case
    "UPDATE support_links SET section = '🎮 Discord Servers' WHERE section = '🎮 Discord servers'",
    # 9: uploads from Bluehax Transporter are handed to their channel once each
    """ALTER TABLE channels
       ADD COLUMN transporter_at DATETIME NULL
           COMMENT 'upload time of the last Bluehax Transporter file picked up for this channel' AFTER pair_code_at""",
]


# Tables that were renamed, old name to new. Renamed before database.sql runs, so it doesn't create an empty one
RENAMED_TABLES: dict[str, str] = {
    "console_sightings": "consoles",
}


class DatabaseDown(Exception):
    pass


def enabled() -> bool:
    return bool(CONFIG) and mysql is not None


def recently_down() -> bool:
    """The last connection attempt failed less than DOWN_SECONDS ago."""
    return time.monotonic() < _down_until


def _connect():
    conn = mysql.connector.connect(
        **CONFIG, autocommit=True, connection_timeout=10, charset="utf8mb4", collation="utf8mb4_unicode_ci"
    )
    cur = conn.cursor()
    cur.execute("SET time_zone = '+00:00'")  # every DATETIME in the database is UTC
    cur.close()
    return conn


def _run(sql: str, params, mode: str, many: bool = False):
    global _conn, _down_until
    if time.monotonic() < _down_until:
        raise DatabaseDown("the database was unreachable a moment ago")
    with _lock:
        for attempt in range(2):
            try:
                if _conn is None or not _conn.is_connected():
                    _conn = _connect()
                cur = _conn.cursor(dictionary=True)
                try:
                    if many:
                        cur.executemany(sql, params)
                    else:
                        cur.execute(sql, params or ())
                    if mode == "all":
                        return cur.fetchall()
                    if mode == "one":
                        row = cur.fetchone()
                        cur.fetchall()  # drain anything left so the connection can be reused
                        return row
                    return cur.lastrowid if mode == "id" else cur.rowcount
                finally:
                    cur.close()
            except (mysql_errors.OperationalError, mysql_errors.InterfaceError):
                # Dropped connection (e.g. the server's idle timeout); reconnect once and try again
                try:
                    if _conn is not None:
                        _conn.close()
                except Exception:
                    pass
                _conn = None
                if attempt:
                    _down_until = time.monotonic() + DOWN_SECONDS
                    raise


async def execute(sql: str, params=None) -> int:
    """Run a statement. Returns the number of rows it changed."""
    return await asyncio.to_thread(_run, sql, params, "count")


async def executemany(sql: str, rows: list) -> int:
    if not rows:
        return 0
    return await asyncio.to_thread(_run, sql, rows, "count", True)


async def insert(sql: str, params=None) -> int:
    """Run an INSERT. Returns the new row's ID."""
    return await asyncio.to_thread(_run, sql, params, "id")


async def fetchone(sql: str, params=None) -> dict | None:
    return await asyncio.to_thread(_run, sql, params, "one")


async def fetchall(sql: str, params=None) -> list[dict]:
    return await asyncio.to_thread(_run, sql, params, "all")


async def ensure_schema():
    """Create any missing tables from database.sql. Safe to run on every start."""
    global _schema_ready, _schema_lock
    if not enabled() or _schema_ready:
        return
    if _schema_lock is None:
        _schema_lock = asyncio.Lock()
    async with _schema_lock:
        if not _schema_ready:
            await _setup_schema()


async def _setup_schema():
    global _schema_ready
    for old, new in RENAMED_TABLES.items():
        rows = await fetchall(
            """SELECT TABLE_NAME AS name FROM information_schema.TABLES
               WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME IN (%s, %s)""",
            (old, new),
        )
        if {r["name"] for r in rows} == {old}:
            await execute(f"RENAME TABLE `{old}` TO `{new}`")
    statements = [s.strip() for s in SCHEMA_FILE.read_text(encoding="utf-8").split(";")]
    for statement in statements:
        lines = [l for l in statement.splitlines() if not l.strip().startswith("--")]
        if "".join(lines).strip():
            await execute("\n".join(lines))
    await execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (id INT UNSIGNED PRIMARY KEY, applied_at DATETIME NOT NULL)"
    )
    done = {row["id"] for row in await fetchall("SELECT id FROM schema_migrations")}
    for number, statement in enumerate(MIGRATIONS, 1):
        if number not in done:
            try:
                await execute(statement)
            except mysql_errors.Error as e:
                # The change is there but wasn't recorded (e.g. the bot stopped right after it ran), so count it
                if getattr(e, "errno", None) not in ALREADY_APPLIED_ERRORS:
                    raise
            await execute("INSERT IGNORE INTO schema_migrations (id, applied_at) VALUES (%s, UTC_TIMESTAMP())", (number,))
    _schema_ready = True
