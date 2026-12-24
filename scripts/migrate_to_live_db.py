#!/usr/bin/env python3
"""
Office Management System (OMS) - Safe Non-Destructive MySQL / TiDB Cloud Migration Tool

Features:
- Connects cleanly to TiDB Cloud Starter (port 4000, verified TLS via certifi) or any MySQL 8 server.
- NEVER runs DROP TABLE, TRUNCATE, or DELETE on source or target databases.
- Creates missing schema tables safely using SQLAlchemy checkfirst=True (db.metadata.create_all()).
- Pre-migration checks:
  * Detects duplicate primary keys in the source database and aborts if any exist.
  * Audits pre-existing rows in the target database before writing anything.
- Copy phase:
  * Uses INSERT IGNORE (never overwrites existing records) and tracks exact `attempted` vs
    `inserted` vs `skipped` row counts via `rowcount`. Stops immediately if unexpected rows
    are skipped.
- Post-migration integrity verification:
  * Compares exact table list and row counts across all tables.
  * Compares canonical per-table SHA-256 content digests (every column & value: IDs,
    password hashes, DECIMAL, DATE/DATETIME, BOOLEAN, NULL, text) ordered by primary key.
  * Checks foreign-key / orphan integrity on core relational tables.
  * Exits non-zero immediately on ANY mismatch.
- Never prints database passwords.

Usage:
    # Dry-run audit of local DBngin MySQL only (no remote writes, checks duplicate PKs):
    python scripts/migrate_to_live_db.py --dry-run

    # Migrate local DBngin MySQL -> TiDB Cloud Starter (reads target from env or --target-url):
    # Do NOT include ssl_mode in the URL; verified TLS via certifi is enabled automatically for *.tidbcloud.com.
    $env:TARGET_DATABASE_URL = "mysql+pymysql://PREFIX.root:PASS@HOST:4000/oms_db?charset=utf8mb4"
    python scripts/migrate_to_live_db.py --copy-from-local
"""
import argparse
import datetime
import decimal
import hashlib
import json
import os
import sys
from urllib.parse import urlparse, urlunparse

from sqlalchemy import create_engine, inspect, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from config import _normalize_mysql_uri_and_ssl
from app.extensions import db


CRITICAL_FK_CHECKS = [
    ('employees', 'user_id', 'users', 'id'),
    ('employees', 'department_id', 'departments', 'id'),
    ('user_roles', 'user_id', 'users', 'id'),
    ('user_roles', 'role_id', 'roles', 'id'),
    ('attendance', 'employee_id', 'employees', 'id'),
    ('leave_requests', 'employee_id', 'employees', 'id'),
    ('payroll_details', 'payroll_id', 'payrolls', 'id'),
    ('payroll_details', 'employee_id', 'employees', 'id'),
    ('tasks', 'project_id', 'projects', 'id'),
    ('task_assignments', 'task_id', 'tasks', 'id'),
    ('task_assignments', 'employee_id', 'employees', 'id'),
]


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


def _canonical_value(val):
    """Normalizes Python/MySQL/TiDB values for deterministic cross-engine checksum comparison."""
    if val is None:
        return None
    if isinstance(val, bool):
        return f"B:{1 if val else 0}"
    if isinstance(val, int):
        return f"I:{val}"
    if isinstance(val, decimal.Decimal):
        # Normalize trailing zeros (e.g. 100.00 vs 100)
        return f"D:{val.normalize():f}"
    if isinstance(val, float):
        return f"F:{val:.10g}"
    if isinstance(val, datetime.datetime):
        # Strip microseconds only if zero; standardize ISO format
        return f"DT:{val.replace(tzinfo=None).isoformat(sep=' ')}"
    if isinstance(val, datetime.date):
        return f"DA:{val.isoformat()}"
    if isinstance(val, datetime.time):
        return f"TM:{val.isoformat()}"
    if isinstance(val, datetime.timedelta):
        return f"TD:{val.total_seconds()}"
    if isinstance(val, (bytes, bytearray)):
        return f"BY:{val.hex()}"
    return f"S:{val}"


def _get_table_counts(engine):
    insp = inspect(engine)
    tables = sorted(insp.get_table_names())
    counts = {}
    with engine.connect() as conn:
        for t in tables:
            counts[t] = conn.execute(text(f"SELECT COUNT(*) FROM `{t}`")).scalar() or 0
    return counts


def _check_duplicate_primary_keys(engine, tables):
    """Detects duplicate primary key values in any table. Returns list of (table, dup_groups)."""
    insp = inspect(engine)
    duplicates = []
    with engine.connect() as conn:
        for t in tables:
            pk = insp.get_pk_constraint(t) or {}
            pk_cols = pk.get('constrained_columns') or []
            if not pk_cols:
                continue
            pk_expr = ", ".join(f"`{c}`" for c in pk_cols)
            q = text(
                f"SELECT COUNT(*) FROM ("
                f"  SELECT {pk_expr} FROM `{t}` GROUP BY {pk_expr} HAVING COUNT(*) > 1"
                f") AS dup_sub"
            )
            dup_count = conn.execute(q).scalar() or 0
            if dup_count > 0:
                duplicates.append((t, dup_count))
    return duplicates


def _compute_table_digest(conn, insp, table, cols):
    """
    Computes a deterministic (row_count, sha256_hex) digest over all rows and columns
    of a table, ordered by primary key (or sorted row hashes if no PK exists).
    """
    pk = insp.get_pk_constraint(table) or {}
    pk_cols = [c for c in (pk.get('constrained_columns') or []) if c in cols]
    col_list = ", ".join(f"`{c}`" for c in cols)
    order_clause = f" ORDER BY {', '.join(f'`{c}`' for c in pk_cols)}" if pk_cols else ""
    sql = text(f"SELECT {col_list} FROM `{table}`{order_clause}")

    row_count = 0
    if pk_cols:
        hasher = hashlib.sha256()
        for row in conn.execute(sql).yield_per(500):
            canon = [_canonical_value(v) for v in row]
            hasher.update(json.dumps(canon, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
            hasher.update(b'\n')
            row_count += 1
        return row_count, hasher.hexdigest()

    row_hashes = []
    for row in conn.execute(sql).yield_per(500):
        canon = [_canonical_value(v) for v in row]
        h = hashlib.sha256(json.dumps(canon, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
        row_hashes.append(h)
        row_count += 1
    row_hashes.sort()
    hasher = hashlib.sha256('\n'.join(row_hashes).encode('utf-8'))
    return row_count, hasher.hexdigest()


def _verify_data_integrity(source_engine, target_engine, tables):
    """
    Compares canonical row count & SHA-256 content digest for every common table.
    Also reports PK min/max mismatch if any. Returns list of error strings.
    """
    src_insp = inspect(source_engine)
    tgt_insp = inspect(target_engine)
    errors = []

    with source_engine.connect() as src_conn, target_engine.connect() as tgt_conn:
        for table in tables:
            src_cols = [c['name'] for c in src_insp.get_columns(table)]
            tgt_cols = {c['name'] for c in tgt_insp.get_columns(table)}
            cols = [c for c in src_cols if c in tgt_cols]
            if not cols:
                errors.append(f"{table}: no overlapping columns between source and target")
                continue

            src_cnt, src_digest = _compute_table_digest(src_conn, src_insp, table, cols)
            tgt_cnt, tgt_digest = _compute_table_digest(tgt_conn, tgt_insp, table, cols)

            if src_cnt != tgt_cnt:
                errors.append(f"{table}: row count mismatch (source={src_cnt}, target={tgt_cnt})")
            elif src_digest != tgt_digest:
                errors.append(
                    f"{table}: content checksum mismatch "
                    f"(rows={src_cnt}, src_sha={src_digest[:12]}, tgt_sha={tgt_digest[:12]})"
                )
            elif src_cnt > 0:
                print(f"  [VERIFIED] {table}: {tgt_cnt} row(s), sha256={tgt_digest[:12]} (exact match)")

    return errors


def _verify_foreign_keys(engine, existing_tables):
    """Checks critical foreign-key relationships for orphaned references."""
    orphans = []
    tset = set(existing_tables)
    with engine.connect() as conn:
        for child_t, child_c, parent_t, parent_c in CRITICAL_FK_CHECKS:
            if child_t not in tset or parent_t not in tset:
                continue
            q = text(
                f"SELECT COUNT(*) FROM `{child_t}` c "
                f"LEFT JOIN `{parent_t}` p ON c.`{child_c}` = p.`{parent_c}` "
                f"WHERE c.`{child_c}` IS NOT NULL AND p.`{parent_c}` IS NULL"
            )
            cnt = conn.execute(q).scalar() or 0
            if cnt > 0:
                orphans.append((child_t, child_c, parent_t, parent_c, cnt))
    return orphans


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


def _copy_data_safely(source_engine, target_engine, batch_size=250):
    """
    Copies all rows from source_engine to target_engine using INSERT IGNORE.
    Tracks exact `attempted`, `inserted`, and `skipped` counts per table.
    Returns (copied_summary, skipped_issues).
    """
    src_insp = inspect(source_engine)
    tgt_insp = inspect(target_engine)
    src_tables = set(src_insp.get_table_names())
    tgt_tables = sorted(tgt_insp.get_table_names())

    common_tables = [t for t in tgt_tables if t in src_tables]
    print(f"[INFO] Copying data across {len(common_tables)} common tables (INSERT IGNORE, non-destructive)...")

    copied_summary = {}
    skipped_issues = []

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

                pre_existing = tgt_conn.execute(text(f"SELECT COUNT(*) FROM `{table}`")).scalar() or 0
                col_list = ", ".join(f"`{c}`" for c in cols)
                placeholders = ", ".join(f":p_{i}" for i in range(len(cols)))
                insert_sql = text(f"INSERT IGNORE INTO `{table}` ({col_list}) VALUES ({placeholders})")
                select_sql = text(f"SELECT {col_list} FROM `{table}`")

                result = src_conn.execute(select_sql)
                attempted = 0
                inserted = 0
                batch = []
                for row in result.yield_per(batch_size):
                    batch.append({f"p_{i}": row[i] for i in range(len(cols))})
                    if len(batch) >= batch_size:
                        res = tgt_conn.execute(insert_sql, batch)
                        attempted += len(batch)
                        if res.rowcount is not None and res.rowcount >= 0:
                            inserted += res.rowcount
                        batch = []
                if batch:
                    res = tgt_conn.execute(insert_sql, batch)
                    attempted += len(batch)
                    if res.rowcount is not None and res.rowcount >= 0:
                        inserted += res.rowcount

                tgt_conn.commit()
                skipped = attempted - inserted
                if attempted > 0:
                    copied_summary[table] = {
                        'pre_existing': pre_existing,
                        'attempted': attempted,
                        'inserted': inserted,
                        'skipped': skipped,
                    }
                    print(
                        f"  [COPIED] {table}: attempted={attempted}, inserted={inserted}, "
                        f"skipped={skipped}, pre_existing={pre_existing}"
                    )
                    if skipped > 0:
                        skipped_issues.append((table, attempted, inserted, skipped, pre_existing))

                # Advance AUTO_INCREMENT safely past max(id)
                if 'id' in cols and attempted > 0:
                    max_id = tgt_conn.execute(text(f"SELECT MAX(`id`) FROM `{table}`")).scalar()
                    if isinstance(max_id, int) and max_id >= 1:
                        try:
                            tgt_conn.execute(text(f"ALTER TABLE `{table}` AUTO_INCREMENT = {max_id + 1}"))
                            tgt_conn.commit()
                        except Exception:
                            pass
        finally:
            tgt_conn.execute(text("SET FOREIGN_KEY_CHECKS = 1"))
            tgt_conn.commit()

    return copied_summary, skipped_issues


def run_migration(source_url, target_url=None, copy_from_local=False, dry_run=False, allow_skipped=False):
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

    # Pre-migration duplicate PK audit on source
    src_dups = _check_duplicate_primary_keys(src_engine, sorted(src_counts.keys()))
    if src_dups:
        print(f"[ERROR] Duplicate primary keys detected in source DB: {src_dups}")
        src_engine.dispose()
        sys.exit(1)
    print("[OK] Source primary key uniqueness check passed (0 duplicates across all tables).")

    # Pre-migration FK integrity audit on source (report only during dry-run)
    src_orphans = _verify_foreign_keys(src_engine, sorted(src_counts.keys()))
    if src_orphans:
        print(f"[WARNING] Pre-existing orphan FK references in source DB: {src_orphans}")
    else:
        print("[OK] Source critical foreign-key integrity check passed (0 orphans).")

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
            print(f"[OK] Connected to target DB over verified TLS (version: {ver})")
    except Exception as e:
        print(f"[ERROR] Failed to connect to target database: {e}")
        src_engine.dispose()
        tgt_engine.dispose()
        sys.exit(1)

    # 3. Create missing tables safely via SQLAlchemy metadata (checkfirst=True, NO DROP)
    import app.models  # noqa: F401
    db.metadata.create_all(bind=tgt_engine, checkfirst=True)
    print("[OK] Schema creation complete (non-destructive, existing tables preserved).")

    # 4. Copy data if requested & detect skipped rows / duplicate PK conflicts
    skipped_issues = []
    if copy_from_local:
        _, skipped_issues = _copy_data_safely(src_engine, tgt_engine)
        if skipped_issues and not allow_skipped:
            print("[ERROR] Skipped records detected during INSERT IGNORE:")
            for table, attempted, inserted, skipped, pre_existing in skipped_issues:
                print(
                    f"  {table}: attempted={attempted}, inserted={inserted}, "
                    f"skipped={skipped}, pre_existing={pre_existing}"
                )
            src_engine.dispose()
            tgt_engine.dispose()
            sys.exit(1)

    # 5. Verify exact table list & row counts across ALL tables
    tgt_counts = _get_table_counts(tgt_engine)
    total_tgt_rows = sum(tgt_counts.values())
    print(f"\n[VERIFY] Tables — Source: {len(src_counts)} | Target: {len(tgt_counts)}")
    print(f"[VERIFY] Rows   — Source: {total_src_rows} | Target: {total_tgt_rows}")

    missing_tables = sorted(set(src_counts.keys()) - set(tgt_counts.keys()))
    if missing_tables:
        print(f"[ERROR] Missing tables in target: {missing_tables}")

    # 6. Verify target duplicate PKs
    tgt_dups = _check_duplicate_primary_keys(tgt_engine, sorted(tgt_counts.keys()))
    if tgt_dups:
        print(f"[ERROR] Duplicate primary keys detected in target DB: {tgt_dups}")

    # 7. Verify full canonical SHA-256 content integrity across ALL common tables
    common_tables = sorted(set(src_counts.keys()) & set(tgt_counts.keys()))
    integrity_errors = []
    if copy_from_local:
        print("\n[VERIFY] Running canonical SHA-256 data integrity check across all tables...")
        integrity_errors = _verify_data_integrity(src_engine, tgt_engine, common_tables)

    # 8. Verify critical FK / orphan integrity on target
    tgt_orphans = _verify_foreign_keys(tgt_engine, sorted(tgt_counts.keys()))
    if tgt_orphans:
        print(f"[WARNING] Target orphan FK references detected: {tgt_orphans}")
        if not src_orphans:
            integrity_errors.append(f"New orphan FK references introduced in target: {tgt_orphans}")
    else:
        print("[OK] Target critical foreign-key integrity check passed (0 orphans).")

    src_engine.dispose()
    tgt_engine.dispose()

    if missing_tables or tgt_dups or integrity_errors:
        print("\n[ERROR] MIGRATION INTEGRITY VERIFICATION FAILED:")
        for err in integrity_errors:
            print(f"  - {err}")
        sys.exit(1)

    print("\n============================================================")
    print("  SAFE NON-DESTRUCTIVE MIGRATION & INTEGRITY VERIFIED!")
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
    parser.add_argument('--allow-skipped', action='store_true', help="Allow skipped rows during idempotent re-runs")
    args = parser.parse_args()

    run_migration(
        source_url=args.source_url,
        target_url=args.target_url,
        copy_from_local=args.copy_from_local,
        dry_run=args.dry_run,
        allow_skipped=args.allow_skipped,
    )
