"""Export the platform's data into one bundle file (a .zip with a CSV per table).

    python scripts/export_data_bundle.py data_bundle.zip
    python scripts/export_data_bundle.py data_bundle.zip --include-history

It reads the database in DATABASE_URL (from .env) and never changes it. Pair it with
``scripts/import_data_bundle.py``, which loads the bundle into another database that already has
the schema (``alembic upgrade``) and is empty. Nothing needs ``pg_dump``/``psql`` or the same
PostgreSQL version on both sides.

By default the upload history is left out: ``dataset_submission``, ``submission_row`` (the requests
people sent and their staged rows) and ``download_log``. They hold the e-mails and Keycloak ids of
the users of the source database, which mean nothing in another one. ``--include-history`` brings
them; ``--exclude TABLE`` leaves any other table out.

Tables go in the bundle in an order that respects the foreign keys, with the last value of their
sequences, so the target's next ids continue where the source's did.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from datetime import datetime, timezone
from io import BytesIO

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
load_dotenv()

import psycopg2  # noqa: E402

ALWAYS_SKIP = {"alembic_version", "spatial_ref_sys"}
HISTORY = {"dataset_submission", "submission_row", "download_log"}


def _connect():
    url = (os.environ.get("DATABASE_URL") or "").strip()  # a .env saved on Windows ends lines in \r
    if not url:
        sys.exit("DATABASE_URL is not set (put it in .env).")
    return psycopg2.connect(url.replace("postgresql+psycopg2://", "postgresql://"))


def _order(tables: set[str], fks: list[tuple[str, str]]) -> list[str]:
    """Parents before children. A table pointing at itself (samples.parent) is fine."""
    deps = {t: {p for c, p in fks if c == t and p != t} for t in tables}
    ordered: list[str] = []
    while deps:
        ready = sorted(t for t, d in deps.items() if not (d - set(ordered)))
        if not ready:
            sys.exit(f"Foreign keys form a cycle among: {sorted(deps)}")
        for t in ready:
            ordered.append(t)
            del deps[t]
    return ordered


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("output", help="bundle file to write (.zip)")
    ap.add_argument("--include-history", action="store_true", help="also export submissions and the download log")
    ap.add_argument("--exclude", nargs="*", default=[], metavar="TABLE", help="more tables to leave out")
    args = ap.parse_args()

    skip = set(ALWAYS_SKIP) | set(args.exclude)
    if not args.include_history:
        skip |= HISTORY

    conn = _connect()
    conn.set_session(isolation_level="REPEATABLE READ", readonly=True)  # one consistent snapshot
    cur = conn.cursor()
    cur.execute("SET TIME ZONE 'UTC'")

    cur.execute("select tablename from pg_tables where schemaname = 'public'")
    tables = {r[0] for r in cur.fetchall()} - skip

    cur.execute(
        """
        select c.conrelid::regclass::text, c.confrelid::regclass::text
        from pg_constraint c where c.contype = 'f' and c.connamespace = 'public'::regnamespace
        """
    )
    fks = [(a.strip('"'), b.strip('"')) for a, b in cur.fetchall()]
    for child, parent in fks:
        if child in tables and parent not in tables:
            sys.exit(f"{child} points at {parent}, which is left out; leave out {child} too (or include {parent}).")

    cur.execute("select version_num from alembic_version")
    alembic = cur.fetchone()[0]

    manifest: dict = {
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "alembic": alembic,
        "skipped": sorted(skip - ALWAYS_SKIP),
        "tables": [],
        "sequences": [],
    }

    out = os.path.abspath(args.output)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for t in _order(tables, fks):
            cur.execute(
                """
                select column_name from information_schema.columns
                where table_schema = 'public' and table_name = %s and is_generated = 'NEVER'
                order by ordinal_position
                """,
                (t,),
            )
            cols = [r[0] for r in cur.fetchall()]
            collist = ", ".join(f'"{c}"' for c in cols)
            buf = BytesIO()
            cur.copy_expert(f'COPY (SELECT {collist} FROM "{t}") TO STDOUT WITH (FORMAT csv, HEADER true)', buf)
            cur.execute(f'select count(*) from "{t}"')
            rows = cur.fetchone()[0]
            zf.writestr(f"{t}.csv", buf.getvalue())
            manifest["tables"].append({"name": t, "columns": cols, "rows": rows})
            print(f"  {t:32s} {rows:>9,d} rows")

        cur.execute(
            """
            select quote_ident(n.nspname) || '.' || quote_ident(s.relname), t.relname, a.attname,
                   (select ps.last_value from pg_sequences ps
                     where ps.schemaname = n.nspname and ps.sequencename = s.relname)
            from pg_class s
            join pg_namespace n on n.oid = s.relnamespace
            join pg_depend d on d.objid = s.oid and d.classid = 'pg_class'::regclass
                            and d.refclassid = 'pg_class'::regclass and d.deptype in ('a', 'i')
            join pg_class t on t.oid = d.refobjid
            join pg_attribute a on a.attrelid = t.oid and a.attnum = d.refobjsubid
            where s.relkind = 'S' and n.nspname = 'public'
            """
        )
        for seq, table, column, last in cur.fetchall():
            if table in tables and last is not None:
                manifest["sequences"].append({"sequence": seq, "table": table, "column": column, "last_value": last})

        zf.writestr("manifest.json", json.dumps(manifest, indent=2))

    conn.rollback()
    conn.close()
    total = sum(t["rows"] for t in manifest["tables"])
    print(f"\n{len(manifest['tables'])} tables, {total:,d} rows, schema {alembic}")
    print(f"left out: {', '.join(manifest['skipped']) or 'nothing'}")
    print(f"{out} ({os.path.getsize(out) / 1_048_576:.1f} MB)")


if __name__ == "__main__":
    main()
