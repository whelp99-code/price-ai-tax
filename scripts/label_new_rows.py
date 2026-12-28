"""Preview new bank labels. --apply backs up before saving decided labels only."""
import argparse
import importlib.util
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from price.labels import plan, save
from price.service import Service

_spec = importlib.util.spec_from_file_location("ledger_corrections", Path(__file__).with_name("ledger_corrections.py"))
assert _spec and _spec.loader
_ledger = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _ledger
_spec.loader.exec_module(_ledger)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    path = _ledger._ingest.refuse_demo(args.db)
    mode = "rw" if args.apply else "ro"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)) as c, c:
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA foreign_keys=ON")
        c.execute("BEGIN IMMEDIATE" if args.apply else "BEGIN")
        db = _ledger.Batch(path, c)
        company, actor = _ledger._ingest.owner_actor(db)
        service = Service(db)
        service.auth.guard(c, actor, company, ("owner",))
        proposals = plan(service, c, company)
        selected = [(p, rev) for p, rev in proposals if args.apply and p["decision"] == "decided"]
        backup = str(_ledger._ingest.backup_sqlite(path, args.backup_dir)) if selected else None
        save(service, c, actor, company, selected)
    print(json.dumps(dict(proposals=[p for p, _ in proposals], applied=len(selected), backup=backup),
                     ensure_ascii=False))


if __name__ == "__main__":
    main()
