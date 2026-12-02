"""Load a bundle made by ``scripts/export_data_bundle.py`` into the database in DATABASE_URL.

    python scripts/import_data_bundle.py data_bundle.zip            # rehearsal: loads, checks, rolls back
    python scripts/import_data_bundle.py data_bundle.zip --commit   # the real load

The target must already have the schema at the same migration as the source (``alembic upgrade``)
and the tables of the bundle must be empty: this never overwrites or merges, it refuses instead.
Everything happens in one transaction, so a failure (or the rehearsal) leaves the database exactly
as it was. After the load the sequences are set to the source's values.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
load_dotenv()

import psycopg2  # noqa: E402


def _connect():
    url = (os.environ.get("DATABASE_URL") or "").strip()  # a .env saved on Windows ends lines in \r
    if not url:
        sys.exit("DATABASE_URL is not set (put it in .env).")
    return psycopg2.connect(url.replace("postgresql+psycopg2://", "postgresql://"))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bundle")
    ap.add_argument("--commit", action="store_true", help="keep the load (without it everything is rolled back)")
    args = ap.parse_args()

    zf = zipfile.ZipFile(args.bundle)
    manifest = json.loads(zf.read("manifest.json"))
    tables = manifest["tables"]

    conn = _connect()
    cur = conn.cursor()
    cur.execute("SET TIME ZONE 'UTC'")
    cur.execute("SET statement_timeout = 0")
    cur.execute("select current_database(), inet_server_addr()")
    print("target database: %s on %s" % cur.fetchone())

    # ---- before touching anything: same schema, tables there, tables empty
    cur.execute("select version_num from alembic_version")
    target_version = cur.fetchone()[0]
    if target_version != manifest["alembic"]:
        sys.exit(f"Schema differs: bundle {manifest['alembic']}, target {target_version}. Migrate the target first.")
    problems = []
    for t in tables:
        cur.execute(
            "select column_name from information_schema.columns where table_schema = 'public' and table_name = %s",
            (t["name"],),
        )
        have = {r[0] for r in cur.fetchall()}
        if not have:
            problems.append(f"{t['name']}: table does not exist in the target")
            continue
        missing = [c for c in t["columns"] if c not in have]
        if missing:
            problems.append(f"{t['name']}: target lacks columns {missing}")
            continue
        cur.execute(f'select count(*) from "{t["name"]}"')
        n = cur.fetchone()[0]
        if n:
            problems.append(f"{t['name']}: target already has {n:,d} rows (it must be empty)")
    if problems:
        conn.rollback()
        sys.exit("Not loading anything:\n  " + "\n  ".join(problems))

    # ---- load, all in one transaction
    try:
        for t in tables:
            name = t["name"]
            cols = ", ".join(f'"{c}"' for c in t["columns"])
            with zf.open(f"{name}.csv") as fh:
                cur.copy_expert(f'COPY "{name}" ({cols}) FROM STDIN WITH (FORMAT csv, HEADER true)', fh)
            loaded = cur.rowcount
            if loaded != t["rows"]:
                raise RuntimeError(f"{name}: loaded {loaded} rows, the bundle says {t['rows']}")
            print(f"  {name:32s} {loaded:>9,d} rows")

        for s in manifest["sequences"]:
            cur.execute("select to_regclass(%s)", (s["sequence"],))
            if cur.fetchone()[0] is None:
                print(f"  (sequence {s['sequence']} not in the target; skipped)")
                continue
            cur.execute("select setval(%s, %s, true)", (s["sequence"], s["last_value"]))

        # what is really in the database now, not what COPY said
        for t in tables:
            cur.execute(f'select count(*) from "{t["name"]}"')
            n = cur.fetchone()[0]
            if n != t["rows"]:
                raise RuntimeError(f"{t['name']}: {n} rows after the load, expected {t['rows']}")
    except Exception as exc:  # noqa: BLE001 — report and leave the database untouched
        conn.rollback()
        sys.exit(f"\nFailed, nothing was saved: {exc}")

    total = sum(t["rows"] for t in tables)
    if args.commit:
        conn.commit()
        print(f"\nDone: {len(tables)} tables, {total:,d} rows saved.")
    else:
        conn.rollback()
        print(f"\nRehearsal OK ({len(tables)} tables, {total:,d} rows) — nothing was saved. Run again with --commit.")
    conn.close()


if __name__ == "__main__":
    main()
