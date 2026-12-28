"""Preview a complete Clobe export. Keep the JSON private.

For --apply supply --backup-dir and --decisions containing a JSON object
mapping each selected row to its preview token. Omitted rows stay untouched.
Rows under "review" match by date and amount but not by name: select one only
after the owner has said it is the same.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import sys
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from price.clobe_ledger import (ClobePlan, _bank_facts, _imported, _plain, apply_plan, ledger_state,
                                plan_bank, plan_invoices, unique_transactions)
from price.bank_entries import trade_name
from price.db import Database, digest
from price.notion_finance_ingest import NS_APPROVAL
from price.notion_finance_map import approval_date
from price.service import Service

_spec = importlib.util.spec_from_file_location("notion_finance_ingest", Path(__file__).with_name("notion_finance_ingest.py"))
assert _spec and _spec.loader
_ingest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_ingest)


@dataclass(frozen=True)
class Batch(Database):
    """Share one snapshot and rollback boundary across Service and import calls.

    Database.__init__ installs schema and changes file permissions, even on preview.
    """

    path: Path
    connection: sqlite3.Connection

    def __post_init__(self):
        if self.connection.execute("SELECT max(version) FROM schema_version").fetchone()[0] != 1:
            raise ValueError("unsupported ledger")

    @contextmanager
    def connect(self):
        yield self.connection

    transaction = connect


def read_pages(directory: Path, prefix: str) -> list[dict[str, Any]]:
    files = [p for p in directory.glob(f"{prefix}-*.json") if ".details." not in p.name]
    pages = [json.loads((directory / f"{prefix}-{n}.json").read_text()) for n in range(1, len(files) + 1)]
    rows = [row for page in pages for row in page["content"]]
    key = "transactionId" if prefix == "tx" else "id"
    count = len({row[key] for row in rows})
    if not pages or any(p["totalElements"] != count or p["hasNext"] != (i < len(pages))
                        for i, p in enumerate(pages, 1)) or (key == "id" and count != len(rows)):
        raise ValueError(f"incomplete export: {prefix}")
    return rows


def build_plan(db: Batch, company: str, directory: Path):
    rows = db.list(db.connection, company, "transaction")
    approvals = {}
    for ident, number in db.connection.execute(
            "SELECT object_id,external_id FROM external_ids WHERE company_id=? AND namespace=?", (company, NS_APPROVAL)):
        if ident in approvals:
            raise ValueError("multiple approvals for one transaction")
        approvals[ident] = number
    bank = unique_transactions(read_pages(directory, "tx"))
    invoices = read_pages(directory, "inv-sale") + read_pages(directory, "inv-purchase")
    recorded, known = ledger_state(db, company)
    payments = plan_bank(bank, recorded, date.min, [])
    bills = plan_invoices(invoices, known, date.min)
    if bills.conflicts:
        raise ValueError("unmatched amendment")
    imported = _imported(db, company)
    changes: list[dict[str, Any]] = []
    review = []
    drafts = {}
    legacy = [t for t in rows if t["kind"] == "invoice" and t["id"] not in approvals]
    reserved = set()
    for draft, number in payments.drafts + bills.drafts:
        if draft.external_id in imported or _plain(draft.external_id) in imported:
            continue
        values = draft.model_dump(mode="json")
        if number:
            if approval_date(number) != draft.event_date:
                raise ValueError("export date differs from approval")
            matches = [t["id"] for t in legacy if all(t[k] == values[k] for k in
                       ("direction", "event_date", "net", "tax", "gross", "currency"))]
            if matches:
                reserved.update(matches)
                review.append({"source": number, "same_day_rows": matches, "party": draft.counterparty})
                continue
        drafts[draft.external_id] = (draft, number)
        changes.append(dict(action="import", row=draft.external_id, old=None, new=values,
                            source=number or draft.external_id, expected_revision=0))

    numbered = [t for t in rows if t["kind"] == "invoice" and t["id"] in approvals]
    for t in numbered:
        number = approvals[t["id"]]
        day = approval_date(number).isoformat()
        if day != t["event_date"]:
            changes.append(dict(action="date", row=t["id"], old=t["event_date"], new=day,
                                source=number, expected_revision=t["revision"]))

    for t in legacy:
        if t["direction"] != "sale" or t["source"] != "notion" or t["id"] in reserved:
            continue
        matches = [{"row": b["id"], "approval": approvals[b["id"]],
                    "same_party": b["counterparty"] == t["counterparty"],
                    "same_day": approval_date(approvals[b["id"]]).isoformat() == t["event_date"]}
                   for b in numbered if all(b[k] == t[k] for k in ("direction", "currency", "net", "tax", "gross"))]
        if matches:
            changes.append(dict(action="duplicate", row=t["id"], expected_revision=t["revision"],
                                old={"date": t["event_date"], "net": t["net"], "tax": t["tax"], "gross": t["gross"]},
                                new="CANCELLED", source=matches, support="승인번호가 있는 매출과 금액과 세금이 같습니다.",
                                against="승인번호가 없어 같은 거래인지 알 수 없습니다. 날짜와 거래처를 비교하세요."))

    # A bundled fee may look like another withdrawal. Require the entire
    # day's multiset to agree without it, including repeated equal payments.
    source = Counter(_bank_facts(b) for b in bank)
    booked = Counter((t["direction"], t["gross"], date.fromisoformat(t["event_date"]))
                     for t in rows if t["kind"] == "bank")
    for t in rows:
        if (t["kind"] != "bank" or t["direction"] != "payment" or t["source"] != "notion"
                or "수수료" not in t["counterparty"]):
            continue
        day = date.fromisoformat(t["event_date"])
        key = ("payment", t["gross"], day)
        movements = {k: n for k, n in source.items() if k[2] == day}
        if movements and not source[key] and movements == {k: n for k, n in (booked - Counter([key])).items() if k[2] == day}:
            changes.append(dict(action="fee", row=t["id"], expected_revision=t["revision"],
                                old={"date": t["event_date"], "gross": t["gross"]}, new="CANCELLED",
                                source=[b["transactionId"] for b in bank if _bank_facts(b)[2] == day],
                                support="수수료를 빼면 당일 통장 내역과 일치합니다.",
                                against="다른 계좌에서 따로 낸 수수료인지 확인하세요."))
    by_id = {t["id"]: t for t in rows}
    claimed = Counter(ident for item in review for ident in item["same_day_rows"])
    for item in review:
        t = by_id[item["same_day_rows"][0]]
        if len(item["same_day_rows"]) == 1 and claimed[t["id"]] == 1:
            item.update(action="link", row=t["id"], old=t["counterparty"], new=item["party"], expected_revision=t["revision"])
    # The bank names the payee; an old title may name the job instead.
    for t in rows:
        key = (t["direction"], t["gross"], date.fromisoformat(t["event_date"]))
        if t["kind"] != "bank" or t["source"] != "notion" or source[key] != 1 or booked[key] != 1:
            continue
        b = next(b for b in bank if _bank_facts(b) == key)
        names = [trade_name(b.get(k)) for k in ("businessEntityName", "transactionName", "transactionDescription")]
        title = trade_name(t["counterparty"])
        if b.get("transactionName") and not any(n and (n in title or title in n) for n in names):
            review.append(dict(action="payee", row=t["id"], old=t["counterparty"], new=b["transactionName"],
                               source=b["transactionId"], expected_revision=t["revision"]))
    for change in changes + [item for item in review if "action" in item]:
        change["token"] = digest([company, change])
    settled = set(imported) | {t["id"] for t in numbered if approval_date(approvals[t["id"]]).isoformat() == t["event_date"]}
    settled.update(ident for (ident,) in db.connection.execute(
        "SELECT id FROM objects WHERE company_id=? AND kind='transaction' AND json_extract(body,'$.state')='CANCELLED'", (company,)))
    return changes, drafts, review, settled


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--export-dir", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--decisions", type=Path)
    parser.add_argument("--backup-dir", type=Path)
    args = parser.parse_args()
    if args.apply and not (args.backup_dir and args.decisions):
        parser.error("--apply requires --backup-dir and --decisions")
    path = _ingest.refuse_demo(args.db)
    decisions = json.loads(args.decisions.read_text()) if args.apply else {}
    if not isinstance(decisions, dict) or not all(isinstance(v, str) for v in decisions.values()):
        parser.error("expected a row to token mapping")
    mode = "rw" if args.apply else "ro"
    with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)) as conn, conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE" if args.apply else "BEGIN")
        db = Batch(path, conn)
        company, actor = _ingest.owner_actor(db)
        changes, drafts, review, settled = build_plan(db, company, args.export_dir)
        offered = changes + [item for item in review if "token" in item]
        selected = [item for item in offered if item["row"] in decisions]
        gone = decisions.keys() - {item["row"] for item in offered} - settled
        if gone or any(decisions[item["row"]] != item["token"] for item in selected):
            parser.error("changed plan; review a fresh preview")
        backup = None
        if selected:
            backup = str(_ingest.backup_sqlite(path, args.backup_dir))
            service = Service(db)
            for item in selected:
                key = item["row"]
                revision = item["expected_revision"]
                if item["action"] == "import":
                    apply_plan(db, actor, company, [ClobePlan(drafts=[drafts[key]])])
                elif item["action"] == "date":
                    service.correct_event_date(actor, company, key, revision, item["source"])
                elif item["action"] == "link":
                    service.link_approval(actor, company, key, revision, item["source"])
                elif item["action"] == "payee":
                    service.correct_payee(actor, company, key, revision, item["new"])
                else:
                    service.cancel_transaction(actor, company, key, revision, item["support"] + " " + item["token"])
    print(json.dumps(dict(changes=changes, review=review, applied=len(selected), backup=backup), ensure_ascii=False))


if __name__ == "__main__":
    main()
