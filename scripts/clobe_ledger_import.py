#!/usr/bin/env python3
"""Add bank rows and tax invoices from a Clobe export to a price DB as drafts.

Prints the plan and writes nothing unless --apply is given. --apply requires a
backup directory. Refuses the demo database and never creates journals.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from price.clobe_ledger import (apply_plan, bank_pages, cancelled_after_recording, ledger_state,
                                link_bank_pages, pending_count, plan_bank, plan_invoices)
from price.db import Database
from price.labels import plan as plan_labels, save as save_labels
from price.parties import remember
from price.service import Service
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
    pages = {p.name: p.read_bytes() for p in sorted(args.export_dir.glob("tx-*.json")) if ".details." not in p.name}
    if not pages:
        raise SystemExit("no bank export")
    bank = plan_bank((row for raw in pages.values() for row in json.loads(raw)["content"]),
                     recorded, args.after, load_decisions(args.decisions))
    invoices = plan_invoices(read_export(args.export_dir, "inv-*.json"), approvals, args.after)
    totals: dict[str, dict[str, int]] = {}
    for draft, _approval in (*bank.drafts, *invoices.drafts):
        side = totals.setdefault(draft.direction, {"count": 0, "gross": 0})
        side["count"] += 1
        side["gross"] += draft.gross
    recorded_pairs = cancelled_after_recording(db, company, invoices)
    eligible = [item for item in recorded_pairs if "transaction_id" in item]
    conflicts = [item for item in recorded_pairs if "transaction_id" not in item]
    result: dict[str, object] = {
        "applied": False, "planned": totals, "pending": pending_count(db, company, (bank, invoices)), "skipped": invoices.skipped,
        "voided": 0, "planned_voids": eligible,
        "advances": [[str(draft.event_date), draft.gross] for draft, _ in bank.drafts if draft.use_type == "other"],
    }
    def back_up() -> None:
        if "backup" not in result:
            result["backup"] = str(_ingest.backup_sqlite(path, args.backup_dir))

    if args.apply:
        if result["pending"] or eligible or any("to_note" in item for item in conflicts) or bank_pages(db, company, pages):
            back_up()
            result.update(apply_plan(db, actor, company, (bank, invoices)))
            result["bank_links"] = link_bank_pages(db, actor, company, pages)
            conflicts = []  # apply_plan reports the current ledger's conflicts instead.
        else:
            result.update(created=0, unchanged=len(bank.drafts) + len(invoices.drafts), bank_links=0)
        result["identified"], result["identity_conflicts"] = remember(
            Service(db), actor, company, read_export(args.export_dir, "inv-*.json"), read_export(args.export_dir, "tx-*.json"), back_up)
        service = Service(db)
        with db.connect() as c:
            due = [p for p, _ in plan_labels(service, c, company) if p["decision"] == "decided"]
        if due:
            back_up()
        with db.transaction() as c:
            chosen = [(p, revision) for p, revision in plan_labels(service, c, company) if p["decision"] == "decided"]
            save_labels(service, c, actor, company, chosen)
        result["labelled"] = len(chosen)
        result["applied"] = True
    result["conflicts"] = [*invoices.conflicts, *conflicts]
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
