"""One-off copy of all GlubDD data from the old Postgres (Neon) to the new one (Render).

Run on the NEW web service (same network as its database), e.g. as a Render one-off job:
    SOURCE_DATABASE_URL=<old Neon URL> python scripts/migrate_db.py
DATABASE_URL (the new database) comes from the service's environment. Safe to re-run: it refuses
to copy into a database that already has reports, unless FORCE=1.
"""
import os
import sys

import psycopg
from psycopg.rows import dict_row

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db as dbmod  # noqa: E402  (creates the schema on the target)

TABLES = ["checkpoints", "votes", "events", "flags", "submission_log", "api_usage"]
IDENTITY = {"checkpoints", "votes", "events", "flags", "submission_log"}


def main():
    src_url = os.environ.get("SOURCE_DATABASE_URL", "").strip()
    dst_url = os.environ.get("DATABASE_URL", "").strip()
    if not src_url or not dst_url or src_url == dst_url:
        sys.exit("Set SOURCE_DATABASE_URL (old) and DATABASE_URL (new); they must differ.")
    dbmod.migrate().close()                       # make sure every table exists on the new database
    src = psycopg.connect(src_url, row_factory=dict_row)
    dst = psycopg.connect(dst_url)
    if dst.execute("SELECT COUNT(*) FROM checkpoints").fetchone()[0] and os.environ.get("FORCE") != "1":
        sys.exit("New database already has reports; not copying (set FORCE=1 to override).")
    for t in TABLES:
        exists = src.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (t,)).fetchone()["ok"]
        if not exists:
            print(f"{t}: not in source, skipped"); continue
        rows = src.execute(f"SELECT * FROM {t}").fetchall()
        if not rows:
            print(f"{t}: 0 rows"); continue
        cols = list(rows[0].keys())
        over = " OVERRIDING SYSTEM VALUE" if t in IDENTITY else ""
        sql = f"INSERT INTO {t} ({', '.join(cols)}){over} VALUES ({', '.join(['%s'] * len(cols))}) ON CONFLICT DO NOTHING"
        with dst.cursor() as cur:
            cur.executemany(sql, [tuple(r[c] for c in cols) for r in rows])
        if t in IDENTITY:   # continue ids after the copied ones
            dst.execute(f"SELECT setval(pg_get_serial_sequence('{t}', 'id'), GREATEST((SELECT MAX(id) FROM {t}), 1))")
        print(f"{t}: {len(rows)} rows copied")
    dst.commit()
    print("done")


if __name__ == "__main__":
    main()
