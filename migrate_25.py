"""Safe, additive v2.5 tenant DB migration.

Backs up each SQLite database before applying the v2.5 active flags and login
history table. The main application also runs these migrations idempotently on
startup; this script gives operators an explicit pre-start migration step.
"""
from __future__ import annotations
import sqlite3
from pathlib import Path
from datetime import datetime

ROOT = Path(__file__).resolve().parent
STAMP = datetime.now().strftime("%Y%m%d-%H%M%S")
BACKUP_ROOT = ROOT / "backup" / f"pre-v2.5-migration-{STAMP}"


def db_files() -> list[Path]:
    files = []
    main = ROOT / "billing.db"
    if main.exists():
        files.append(main)
    shops = ROOT / "shops"
    if shops.exists():
        files.extend(sorted(shops.glob("*.db")))
    return files


def migrate(path: Path) -> dict:
    rel = path.relative_to(ROOT)
    backup = BACKUP_ROOT / rel
    backup.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(path), timeout=30)
    target = sqlite3.connect(str(backup), timeout=30)
    try:
        source.backup(target)
    finally:
        target.close()
    try:
        with source:
            tables = {r[0] for r in source.execute("select name from sqlite_master where type='table'")}
            if not {"users", "items"}.issubset(tables):
                return {"file": str(rel), "status": "skipped", "reason": "Not a recognized shop database"}
            for table, column, declaration in (
                ("items", "active", "integer not null default 1"),
                ("users", "active", "integer not null default 1"),
            ):
                columns = {r[1] for r in source.execute(f"pragma table_info({table})")}
                if column not in columns:
                    source.execute(f"alter table {table} add column {column} {declaration}")
            source.execute("""create table if not exists login_events(
                id integer primary key, day text not null, uid text default '',
                event text not null, ip text default '', created_at text default current_timestamp
            )""")
            source.execute("pragma user_version=250")
        check = source.execute("pragma quick_check").fetchone()[0]
        if check != "ok":
            raise RuntimeError(f"SQLite integrity check failed after migration: {check}")
        return {"file": str(rel), "status": "migrated", "backup": str(backup.relative_to(ROOT))}
    finally:
        source.close()


def main() -> int:
    files = db_files()
    if not files:
        print("No billing.db or shops/*.db found. Start the application once or copy your existing databases first.")
        return 1
    results = [migrate(f) for f in files]
    for result in results:
        print(f"{result['status'].upper()}: {result['file']}" + (f" → backup: {result['backup']}" if result.get("backup") else ""))
        if result.get("reason"):
            print("  " + result["reason"])
    print(f"\nCompleted additive v2.5 migration checks for {len(results)} database file(s).")
    print(f"Pre-migration copies: {BACKUP_ROOT}")
    print("The original data tables and rows were not deleted or recreated.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
