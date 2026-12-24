#!/usr/bin/env python3
"""
Office Management System (OMS) - Safe Non-Destructive MySQL / TiDB Cloud Migration Tool

Features:
- Connects cleanly to TiDB Cloud Starter (port 4000, TLS via certifi) or any MySQL 8 server.
- NEVER runs DROP TABLE, TRUNCATE, or DELETE on source or target databases.
- Creates missing schema tables safely using SQLAlchemy checkfirst=True (db.create_all()).
- Copies all records from local DBngin MySQL to target using INSERT IGNORE (idempotent,
  preserves exact primary keys, password hashes, dates, decimals, booleans, and relationships).
- Compares source vs. target row counts across all 68 tables and fails on any mismatch.
- Never prints database passwords.

Usage:
    # Dry-run audit of local DBngin MySQL only (no remote writes):
    python scripts/migrate_to_live_db.py --dry-run

    # Migrate local DBngin MySQL -> TiDB Cloud Starter (reads target from env or --target-url):
    set TARGET_DATABASE_URL=mysql+pymysql://PREFIX.root:PASS@HOST:4000/oms_db?charset=utf8mb4&ssl_mode=VERIFY_IDENTITY
    python scripts/migrate_to_live_db.py --copy-from-local
"""
import argparse
import os
import sys
from urllib.parse import urlparse, urlunparse

from sqlalchemy import create_engine, inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from config import _normalize_mysql_uri_and_ssl
from app import create_app
from app.extensions import db


def _redact_url(raw_url):
    """Returns a display-safe URL with password masked."""
    try:
        parsed = urlparse(raw_url)
        if parsed.password:
            netloc = f"{parsed.username}:****@{parsed.hostname}"
            if parsed.port:
                netloc += f":{parsed.port}"
            return urlunparse(parsed._replace(netloc=netloc))
        return raw_url
    except Exception:
        return '<redacted>'


def _build_engine(raw_url):
    clean_uri, connect_args = _normalize_mysql_uri_and_ssl(raw_url)
    return create_engine(
        clean_uri,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_recycle=280,
    )


def _ensure_database_exists(raw_url):
    """Ensures the target database exists without dropping or modifying anything."""
    parsed = urlparse(raw_url)
    db_name = (parsed.path or '').lstrip('/')
    if not db_name:
        raise ValueError("Target database URL must include a database name (e.g. /oms_db).")

    server_url = urlunparse(parsed._replace(path='/'))
    server_engine = _build_engine(server_url)
    try:
        with server_engine.connect() as conn:
            conn.execute(text(
                f"CREATE DATABASE IF NOT EXISTS `{db_name}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            ))
            conn.commit()
    finally:
        server_engine.dispose()
    return db_name


def _get_table_counts(engine):
    insp = inspect(engine)
    tables = sorted(insp.get_table_names())
    counts = {}
    with engine.connect() as conn:
        for t in tables:
            counts[t] = conn.execute(text(f"SELECT COUNT(*) FROM `{t}`")).scalar() or 0
    return counts


def _copy_data_safely(source_engine, target_engine, batch_size=250):
    """Copies all rows from source_engine to target_engine using INSERT IGNORE."""
    src_insp = inspect(source_engine)
    tgt_insp = inspect(target_engine)
    src_tables = set(src_insp.get_table_names())
    tgt_tables = sorted(tgt_insp.get_table_names())

    common_tables = [t for t in tgt_tables if t in src_tables]
    print(f"[INFO] Copying data across {len(common_tables)} common tables (INSERT IGNORE, non-destructive)...")

    copied_summary = {}
    with source_engine.connect() as src_conn, target_engine.connect() as tgt_conn:
        # Disable FK checks ONLY on this migration session so circular FKs load cleanly
        tgt_conn.execute(text("SET FOREIGN_KEY_CHECKS = 0"))
        try:
            for table in common_tables:
                src_cols = [c['name'] for c in src_insp.get_columns(table)]
                tgt_cols = {c['name'] for c in tgt_insp.get_columns(table)}
                cols = [c for c in src_cols if c in tgt_cols]
                if not cols:
                    continue

                col_list = ", ".join(f"`{c}`" for c in cols)
                placeholders = ", ".join(f":p_{i}" for i in range(len(cols)))
                insert_sql = text(f"INSERT IGNORE INTO `{table}` ({col_list}) VALUES ({placeholders})")
                select_sql = text(f"SELECT {col_list} FROM `{table}`")

                result = src_conn.execute(select_sql)
                rows_sent = 0
                batch = []
                for row in result.yield_per(batch_size):
                    batch.append({f"p_{i}": row[i] for i in range(len(cols))})
                    if len(batch) >= batch_size:
                        tgt_conn.execute(insert_sql, batch)
                        rows_sent += len(batch)
                        batch = []
                if batch:
                    tgt_conn.execute(insert_sql, batch)
                    rows_sent += len(batch)

                tgt_conn.commit()
                if rows_sent > 0:
                    copied_summary[table] = rows_sent
                    print(f"  [COPIED] {table}: {rows_sent} row(s) processed")

                # Advance AUTO_INCREMENT safely past max(id)
                if 'id' in cols and rows_sent > 0:
                    max_id = tgt_conn.execute(text(f"SELECT MAX(`id`) FROM `{table}`")).scalar()
                    if isinstance(max_id, int) and max_id >= 1:
                        try:
                            tgt_conn.execute(text(f"ALTER TABLE `{table}` AUTO_INCREMENT = {max_id + 1}"))
                            tgt_conn.commit()
                        except Exception:
                            # Some managed engines manage auto_increment internally; safe to ignore
                            pass
        finally:
            tgt_conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
            tgt_conn.commit()

    return copied_summary


def run_migration(source_url, target_url=None, copy_from_local=False, dry_run=False):
    print(f"[INFO] Source DB: {_redact_url(source_url)}")
    src_engine = _build_engine(source_url)

    try:
        with src_engine.connect() as conn:
            ver = conn.execute(text("SELECT VERSION()")).scalar()
            print(f"[OK] Connected to local source DB (version: {ver})")
    except Exception as e:
        print(f"[ERROR] Failed to connect to source database: {e}")
        sys.exit(1)

    src_counts = _get_table_counts(src_engine)
    total_src_rows = sum(src_counts.values())
    print(f"[OK] Source audit: {len(src_counts)} tables, {total_src_rows} total rows.")

    if dry_run:
        non_empty = {t: c for t, c in src_counts.items() if c > 0}
        print(f"[DRY-RUN] Non-empty tables ({len(non_empty)}):")
        for t, c in sorted(non_empty.items()):
            print(f"  {t}: {c}")
        src_engine.dispose()
        return

    if not target_url:
        print("[ERROR] No target URL provided. Set TARGET_DATABASE_URL or pass --target-url.")
        src_engine.dispose()
        sys.exit(1)

    print(f"[INFO] Target DB: {_redact_url(target_url)}")

    # 1. Ensure target database exists (safe CREATE DATABASE IF NOT EXISTS)
    db_name = _ensure_database_exists(target_url)
    print(f"[OK] Target database `{db_name}` verified / ready.")

    # 2. Test target connection
    tgt_engine = _build_engine(target_url)
    try:
        with tgt_engine.connect() as conn:
            ver = conn.execute(text("SELECT VERSION()")).scalar()
            print(f"[OK] Connected to target DB over TLS (version: {ver})")
    except Exception as e:
        print(f"[ERROR] Failed to connect to target database: {e}")
        src_engine.dispose()
        tgt_engine.dispose()
        sys.exit(1)

    # 3. Create missing tables safely via SQLAlchemy metadata (checkfirst=True, NO DROP)
    os.environ['DATABASE_URL'] = target_url
    app = create_app('production')
    with app.app_context():
        # Create tables directly using tgt_engine (already normalized for TiDB SSL)
        db.metadata.create_all(bind=tgt_engine, checkfirst=True)
    print("[OK] Schema creation complete (non-destructive, existing tables preserved).")

    # 4. Copy data if requested
    if copy_from_local:
        _copy_data_safely(src_engine, tgt_engine)

    # 5. Verify exact row counts across ALL tables
    tgt_counts = _get_table_counts(tgt_engine)
    total_tgt_rows = sum(tgt_counts.values())
    print(f"\n[VERIFY] Tables — Source: {len(src_counts)} | Target: {len(tgt_counts)}")
    print(f"[VERIFY] Rows   — Source: {total_src_rows} | Target: {total_tgt_rows}")

    mismatches = []
    missing_tables = sorted(set(src_counts.keys()) - set(tgt_counts.keys()))
    if missing_tables:
        print(f"[ERROR] Missing tables in target: {missing_tables}")

    for t, sc in sorted(src_counts.items()):
        tc = tgt_counts.get(t)
        if copy_from_local and tc != sc:
            mismatches.append((t, sc, tc))

    src_engine.dispose()
    tgt_engine.dispose()

    if missing_tables or mismatches:
        print("[ERROR] Verification found mismatches:")
        for t, sc, tc in mismatches:
            print(f"  {t}: source={sc}, target={tc}")
        sys.exit(1)

    print("\n============================================================")
    print("  SAFE NON-DESTRUCTIVE MIGRATION & VERIFICATION SUCCEEDED!")
    print("============================================================")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="OMS Safe Non-Destructive MySQL / TiDB Migration Tool")
    parser.add_argument(
        '--source-url',
        type=str,
        default=os.environ.get('SOURCE_DATABASE_URL', 'mysql+pymysql://root:@localhost:3306/oms_db?charset=utf8mb4'),
        help="Local source MySQL URL (DBngin default: mysql+pymysql://root:@localhost:3306/oms_db?charset=utf8mb4)"
    )
    parser.add_argument(
        '--target-url',
        type=str,
        default=os.environ.get('TARGET_DATABASE_URL'),
        help="Target TiDB Cloud / MySQL 8 URL (or set TARGET_DATABASE_URL env var)"
    )
    parser.add_argument('--copy-from-local', action='store_true', help="Copy all rows non-destructively from local to target")
    parser.add_argument('--dry-run', action='store_true', help="Audit local source database without touching target")
    args = parser.parse_args()

    run_migration(
        source_url=args.source_url,
        target_url=args.target_url,
        copy_from_local=args.copy_from_local,
        dry_run=args.dry_run,
    )
