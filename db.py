"""Database access for GlubDD.

Production uses PostgreSQL via DATABASE_URL (e.g. a Neon or Supabase connection string).
Without DATABASE_URL the app falls back to a local SQLite file, for development.

Queries are written once with `?` placeholders; the Postgres adapter rewrites them to `%s`.
Schema changes go in MIGRATIONS (append-only, applied in order, tracked in schema_migrations).
"""
import os
import sqlite3
from pathlib import Path

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))
SQLITE_PATH = Path(__file__).parent / "daan.db"

if IS_PG:
    import psycopg
    from psycopg.rows import dict_row


class DB:
    """Thin wrapper so the app code is identical on SQLite and Postgres."""

    def __init__(self):
        if IS_PG:
            self.conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, connect_timeout=10)
        else:
            self.conn = sqlite3.connect(SQLITE_PATH)
            self.conn.row_factory = sqlite3.Row

    def _sql(self, sql):
        return sql.replace("?", "%s") if IS_PG else sql

    def execute(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), params)
        return cur

    def insert(self, sql, params=()):
        """Run an INSERT and return the new row's id."""
        if IS_PG:
            return self.execute(sql + " RETURNING id", params).fetchone()["id"]
        return self.execute(sql, params).lastrowid

    def scalar(self, sql, params=()):
        row = self.execute(sql, params).fetchone()
        if row is None:
            return None
        return list(row.values())[0] if IS_PG else row[0]

    def commit(self):
        self.conn.commit()

    def close(self):
        self.conn.close()


# Dialect-specific bits used in migrations.
PK = "BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
REAL = "DOUBLE PRECISION" if IS_PG else "REAL"

# Append-only. Never edit a migration that has shipped; add a new one.
MIGRATIONS = [
    # 1: reports (checkpoints + road incidents share one table; category comes from `type`)
    f"""CREATE TABLE IF NOT EXISTS checkpoints (
        id {PK},
        lat {REAL} NOT NULL,
        lng {REAL} NOT NULL,
        label TEXT NOT NULL,
        type TEXT NOT NULL,
        reported_at BIGINT NOT NULL,
        last_confirmed_at BIGINT NOT NULL,
        confirms INTEGER NOT NULL DEFAULT 1,
        dismisses INTEGER NOT NULL DEFAULT 0,
        reports INTEGER NOT NULL DEFAULT 1,
        cleared_at BIGINT,
        source TEXT NOT NULL DEFAULT 'user',
        source_name TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_checkpoints_last_confirmed ON checkpoints (last_confirmed_at)",
    # 3: who reported (anonymous device id now; user_id once accounts exist)
    "ALTER TABLE checkpoints ADD COLUMN reporter_device TEXT",
    "ALTER TABLE checkpoints ADD COLUMN reporter_user_id BIGINT",
    # 5: one row per vote, so a device can't confirm/dismiss the same report repeatedly
    f"""CREATE TABLE IF NOT EXISTS votes (
        id {PK},
        report_id BIGINT NOT NULL REFERENCES checkpoints(id) ON DELETE CASCADE,
        device_id TEXT NOT NULL,
        user_id BIGINT,
        still_there BOOLEAN NOT NULL,
        created_at BIGINT NOT NULL
    )""",
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_votes_report_device ON votes (report_id, device_id)",
    # 7: direction of travel the report applies to (degrees, 0 = north); NULL = unknown
    f"ALTER TABLE checkpoints ADD COLUMN heading {REAL}",
    # 8: first-party analytics events (anonymous device id only — no IP, no personal data)
    f"""CREATE TABLE IF NOT EXISTS events (
        id {PK},
        kind TEXT NOT NULL,
        device_id TEXT NOT NULL,
        standalone BOOLEAN NOT NULL DEFAULT FALSE,
        created_at BIGINT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_events_created ON events (created_at)",
    # 10: event details as JSON (platform, language, source, report type/category/area…)
    "ALTER TABLE events ADD COLUMN meta TEXT",
    # 11: user complaints about a report ("report a problem"); reviewed by the admin, never auto-hidden
    f"""CREATE TABLE IF NOT EXISTS flags (
        id {PK},
        report_id BIGINT NOT NULL,
        device_id TEXT NOT NULL,
        reason TEXT NOT NULL,
        note TEXT,
        report_label TEXT,
        report_type TEXT,
        created_at BIGINT NOT NULL,
        resolved_at BIGINT,
        resolution TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS idx_flags_open ON flags (resolved_at, report_id)",
    # 13: who submitted what (reports, votes, corrections, complaints): kept ~90 days for the
    # Computer Crime Act s.26 and abuse handling, then deleted automatically
    f"""CREATE TABLE IF NOT EXISTS submission_log (
        id {PK},
        kind TEXT NOT NULL,
        report_id BIGINT,
        device_id TEXT,
        ip TEXT,
        user_agent TEXT,
        created_at BIGINT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_submission_log_created ON submission_log (created_at)",
    # 15: paid-API call counter per UTC day (TomTom free tier is a daily quota)
    """CREATE TABLE IF NOT EXISTS api_usage (
        day TEXT NOT NULL,
        api TEXT NOT NULL,
        calls INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (day, api)
    )""",
    # 16: outside items already imported (e.g. a TomTom incident id per Bangkok day), so re-runs don't double-count
    """CREATE TABLE IF NOT EXISTS imports (
        ext_id TEXT PRIMARY KEY,
        report_id BIGINT,
        created_at BIGINT NOT NULL
    )""",
]


def _column_exists(db, table, column):
    if IS_PG:
        return db.scalar(
            "SELECT COUNT(*) FROM information_schema.columns WHERE table_name = ? AND column_name = ?",
            (table, column),
        ) > 0
    return any(r[1] == column for r in db.execute(f"PRAGMA table_info({table})").fetchall())


def migrate():
    db = DB()
    db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
    done = {r["version"] for r in db.execute("SELECT version FROM schema_migrations").fetchall()}
    for i, sql in enumerate(MIGRATIONS, start=1):
        if i in done:
            continue
        # Databases created before migrations existed may already have these columns.
        if sql.startswith("ALTER TABLE") and "ADD COLUMN" in sql:
            table, col = sql.split()[2], sql.split("ADD COLUMN")[1].split()[0]
            if _column_exists(db, table, col):
                db.execute("INSERT INTO schema_migrations (version) VALUES (?)", (i,))
                continue
        db.execute(sql)
        db.execute("INSERT INTO schema_migrations (version) VALUES (?)", (i,))
    db.commit()
    return db
