#!/usr/bin/env python3
"""Add bank rows and tax invoices from a Clobe export to a price DB as drafts.

Prints the plan and writes nothing unless --apply is given. --apply requires a
backup directory. Refuses the demo database and never creates journals.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from datetime import date
from pathlib import Path

from price.clobe_ledger import apply_plan, cancelled_after_recording, ledger_state, pending_count, plan_bank, plan_invoices
from price.db import Database
from price.owner_decisions import load_decisions

_spec = importlib.util.spec_from_file_location("notion_finance_ingest", Path(__file__).with_name("notion_finance_ingest.py"))
assert _spec and _spec.loader
_ingest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ingest)


def read_export(directory: Path, pattern: str) -> list[dict[str, object]]:
    files = [path for path in sorted(directory.glob(pattern)) if ".details." not in path.name]
    if not files:
        raise SystemExit(f"no {pattern} in {directory}")
    return [row for path in files for row in json.loads(path.read_text(encoding="utf-8"))["content"]]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--export-dir", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--after", type=date.fromisoformat, required=True, help="import rows dated later than this day")
    parser.add_argument("--decisions", type=Path)
    parser.add_argument("--backup-dir", type=Path)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and not args.backup_dir:
        raise SystemExit("--apply requires --backup-dir")
    path = _ingest.refuse_demo(args.db)
    db = Database(path)
    company, actor = _ingest.owner_actor(db)
    recorded, approvals = ledger_state(db, company)
    bank = plan_bank(read_export(args.export_dir, "tx-*.json"), recorded, args.after, load_decisions(args.decisions))
    invoices = plan_invoices(read_export(args.export_dir, "inv-*.json"), approvals, args.after)
    totals: dict[str, dict[str, int]] = {}
    for draft, _approval in (*bank.drafts, *invoices.drafts):
        side = totals.setdefault(draft.direction, {"count": 0, "gross": 0})
        side["count"] += 1
        side["gross"] += draft.gross
    result: dict[str, object] = {
        "applied": False, "planned": totals, "pending": pending_count(db, company, (bank, invoices)), "skipped": invoices.skipped,
        "conflicts": [*invoices.conflicts, *cancelled_after_recording(db, company, invoices)],
        "advances": [[str(draft.event_date), draft.gross] for draft, _ in bank.drafts if draft.use_type == "other"],
    }
    if args.apply:
        result["backup"] = str(_ingest.backup_sqlite(path, args.backup_dir))
        result.update(applied=True, **apply_plan(db, actor, company, (bank, invoices)))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
