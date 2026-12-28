"""Record bank rows and tax invoices that only Clobe has, as transaction drafts.

Notion stays the source for rows it already holds. A Clobe row that matches a
recorded row is skipped, and the Notion ingest adopts a Clobe draft when the
same transaction appears in Notion later. Does not create journals.
"""
from __future__ import annotations

import base64
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from .auth import Actor
from .bank_entries import korean_time, without_card_numbers
from .db import Database, DomainError, digest
from .models import TransactionInput
from .notion_finance_ingest import NS_APPROVAL, NS_CLOBE, _link_approval
from .owner_decisions import ADVANCE_PURPOSE, OwnerDecision, find_decision
from .service import Service

SOURCE = "clobe"
AMENDMENT = "invoice_amendment"  # Kept beside an invoice that a later one took back, but that a person's work holds in place.
AMENDED = "클로브 수정계산서"  # How the reason of a cancellation by a later invoice begins; it ends with that invoice's day.
WIRE_FEE = 500
DATE_SLACK_DAYS = 3
# Clobe writes "당초 승인번호(<id>)" or "[당초 세금계산서 승인번호 : <id without dashes>]".
ORIGINAL_APPROVAL = re.compile(r"당초\s*(?:세금계산서\s*)?승인번호\s*[(:]\s*([0-9A-Za-z-]+)")
TAX_CATEGORY: dict[str, Literal["standard", "exempt"]] = {"NORMAL": "standard", "TAX_FREE": "exempt"}


@dataclass(frozen=True)
class Recorded:
    id: str
    direction: str
    event_date: date
    gross: int


@dataclass
class ClobePlan:
    drafts: list[tuple[TransactionInput, str | None]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    named_originals: dict[str, tuple[int, int, str]] = field(default_factory=dict)
    pairs: list[tuple[TransactionInput, str]] = field(default_factory=list)  # Originals that came with their cancellation: recorded, then cancelled.
    outside: list[dict[str, Any]] = field(default_factory=list)  # Amendments whose original came from another source or an earlier window.
    amended_on: dict[str, str] = field(default_factory=dict)  # Original invoice to the day of the one that cancelled it.


def bank_pages(db, company, pages):
    """Link legacy movements only when the complete exact group belongs to one page."""
    with db.connect() as c:
        rows = [t for t in db.list(c, company, 'transaction') if t['kind'] == 'bank']
        posted = {j.get('transaction_id') for j in db.list(c, company, 'journal') if j['state'] == 'POSTED'}
        direct = {r['object_id']: r['external_id'] for r in c.execute(
            'SELECT object_id,external_id FROM external_ids WHERE company_id=? AND namespace=?', (company, NS_CLOBE))}
    by_key = defaultdict(dict)
    legacy = defaultdict(list)
    for t in rows:
        if t['id'] not in direct and t['source'] == 'notion':
            legacy[t['direction'], t['gross'], date.fromisoformat(t['event_date'])].append(t)
    known = set(direct.values())
    for name, raw in pages.items():
        for item in json.loads(raw)['content']:
            key = 'clobe-tx:' + str(item['transactionId'])
            by_key[_bank_facts(item)][key] = (name, item.get('transactionDescription') or '')
    links = defaultdict(list)
    for t in rows:
        # A rolling export changes daily. One page per row is enough, and relinking would discard drafts.
        if t['id'] in posted or t.get('bank_export_ids'):
            continue
        facts = t['direction'], t['gross'], date.fromisoformat(t['event_date'])
        source = by_key[facts].get(direct.get(t['id']))
        if not source and t in legacy[facts]:
            group = [v for k, v in by_key[facts].items() if k not in known]
            if len(group) == len(legacy[facts]) and len({v[0] for v in group}) == 1:
                source = group[0] if len(group) == 1 else (group[0][0], '')
        if source:
            name, memo = source
            links[name].append((t, memo))
    return links


def link_bank_pages(db, actor, company, pages):
    svc = Service(db)
    links = bank_pages(db, company, pages)
    for name, group in links.items():
        blob = svc.upload_evidence(actor, company, name, base64.b64encode(pages[name]).decode())
        with db.transaction() as c:
            svc.auth.guard(c, actor, company, ('owner', 'preparer'))
            for tx, memo in group:
                svc._locked(c, company, tx['event_date'])
                if any(j.get('transaction_id') == tx['id'] and j['state'] == 'POSTED' for j in db.list(c, company, 'journal')):
                    raise DomainError('POSTED_BANK_IMMUTABLE', '이미 장부에 반영된 거래입니다.')
                ids = sorted(set(tx['evidence_ids']) | {blob['id']})
                body = {**tx, 'evidence_ids': ids, 'bank_export_ids': [blob['id']], 'memo': without_card_numbers(memo)}
                db.replace(c, company, 'transaction', tx['id'], body, tx['revision'])
                svc._supersede(c, company, tx['id'])
                db.audit(c, company, actor.id, 'transaction.bank_export_linked', tx['id'],
                         {'evidence_id': blob['id'], 'sha256': blob['sha256'], 'scope': 'cash_only'})
    return sum(map(len, links.values()))


def _won(value: Any) -> int:
    amount = int(value)
    if amount != value:
        raise ValueError("amount is not whole won")
    return amount


def unique_transactions(rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Clobe repeats a bank row once per label. Order by time and prove no row is missing."""
    found: dict[Any, Mapping[str, Any]] = {}
    for row in rows:
        if row.get("currency") not in (None, "", "KRW"):
            raise ValueError(f"{row['transactionAt']}: not a won amount")
        if without_card_numbers(str(row["transactionId"])) != str(row["transactionId"]):
            raise ValueError(f"{row['transactionAt']}: the transaction number looks like a card number")
        found.setdefault(row["transactionId"], row)  # The first reading stays; parties.identify reports a second story.
    ordered = sorted(found.values(), key=lambda row: (korean_time(row["transactionAt"]), row["transactionId"]))
    for before, after in zip(ordered, ordered[1:]):
        expected = _won(before["afterBalance"]) + _won(after["inAmount"]) - _won(after["outAmount"])
        if expected != _won(after["afterBalance"]):
            raise ValueError(f"balance does not continue at {after['transactionAt']}; export is incomplete")
    return ordered


def _recorded_rows(rows: list[Mapping[str, Any]], recorded: Iterable[Recorded]) -> set[Any]:
    """Pair each Clobe row with at most one ledger row, closest amount and date first."""
    pairs = []
    for row in rows:
        direction, gross, day = _bank_facts(row)
        for item in recorded:
            gap = abs((item.event_date - day).days)
            fee = abs(item.gross - gross)
            if item.direction == direction and fee in (0, WIRE_FEE) and gap <= DATE_SLACK_DAYS:
                pairs.append((fee, gap, row["transactionId"], item.id))
    used_rows: set[Any] = set()
    used_items: set[str] = set()
    for _fee, _gap, row_id, item_id in sorted(pairs):
        if row_id not in used_rows and item_id not in used_items:
            used_rows.add(row_id)
            used_items.add(item_id)
    return used_rows


def _bank_facts(row: Mapping[str, Any]) -> tuple[Literal["receipt", "payment"], int, date]:
    incoming, outgoing = _won(row["inAmount"]), _won(row["outAmount"])
    if row.get("currency") not in (None, "", "KRW"):
        raise ValueError(f"{row['transactionAt']}: not a won amount")
    day = date.fromisoformat(korean_time(row["transactionAt"])[:10])
    return ("receipt", incoming, day) if incoming else ("payment", outgoing, day)


def _party(row: Mapping[str, Any]) -> str:
    name = row.get("transactionName") or row.get("transactionDescription") or row.get("transactionType") or "표시 없음"
    return without_card_numbers(name).strip()[:160]


def plan_bank(
    rows: Iterable[Mapping[str, Any]], recorded: Iterable[Recorded], after: date, decisions: list[OwnerDecision],
) -> ClobePlan:
    plan = ClobePlan()
    ordered = unique_transactions(rows)
    known = _recorded_rows(ordered, list(recorded))
    advances: set[OwnerDecision] = set()
    for row in ordered:
        direction, gross, day = _bank_facts(row)
        party = _party(row)
        decision = find_decision(decisions, day, gross, party) if direction == "payment" else None
        advance = decision is not None and decision.treatment == "advance"
        if decision is not None and advance:
            if decision in advances:
                raise ValueError(f"owner decision for {day} matches more than one bank row")
            advances.add(decision)
        if row["transactionId"] in known:
            if advance:
                raise ValueError(f"owner decision for {day} matches a row already recorded; decide it there")
            continue
        if day <= after and not advance:
            continue
        plan.drafts.append((TransactionInput(
            external_id=f"clobe-tx:{row['transactionId']}", source=SOURCE, kind="bank", direction=direction,
            event_date=day, counterparty=party, net=gross, gross=gross,
            use_type="other" if advance else "expense",
            business_purpose=ADVANCE_PURPOSE if advance else "",
        ), None))
    return plan


def _hides_card(number: str) -> bool:
    """A run of 13 to 19 digits, whatever stands between them, unless the whole is an approval number of the tax office."""
    if re.fullmatch(r"\d{8}-?\d{8}-?[0-9A-Za-z]{8}", number):
        return False
    return any(12 < len(re.sub(r"\D", "", run)) < 20 for run in re.findall(r"\d(?:[^0-9A-Za-z가-힣]*\d)*", number))


def plan_invoices(rows: Iterable[Mapping[str, Any]], recorded_approvals: set[str], after: date) -> ClobePlan:
    plan = ClobePlan()
    rows = list(rows)
    if foreign := next((r for r in rows if r.get("currency") not in (None, "", "KRW")), None):
        raise ValueError(f"invoice {foreign['id']}: not a won amount")
    if odd := next((r for r in rows if _hides_card(str(r["id"]))),None):
        raise ValueError(f"{odd['reportingDate']}: the invoice number looks like a card number")
    seen: dict[str, Mapping[str, Any]] = {}
    for row in rows:
        first = seen.setdefault(row["id"].replace("-", ""), row)
        if any(first.get(k) != row.get(k) for k in ("type", "reportingDate", "supplyValue", "taxAmount", "totalAmount", "contractorRegNumber", "supplierRegNumber")):
            raise ValueError(f"invoice {row['id']}: one number with two contents")
    rows = list(seen.values())
    in_scope = [
        row for row in rows
        if date.fromisoformat(row["reportingDate"]) > after and row["id"].replace("-", "") not in recorded_approvals
    ]
    cancelled: set[str] = set()
    unmatched: set[str] = set()
    amendments = [(row, ORIGINAL_APPROVAL.search(row.get("note") or "")) for row in in_scope if row["totalAmount"] < 0]
    # An amendment that names its original goes first; a reissue can carry the same amount and item.
    for row, named in sorted(amendments, key=lambda pair: pair[1] is None):
        original = next((
            item for item in in_scope
            if item["id"] not in cancelled and item["type"] == row["type"]
            and (named is None or item["id"].replace("-", "") == named[1].replace("-", ""))
            and item["contractorRegNumber"] == row["contractorRegNumber"]
            and item["supplierRegNumber"] == row["supplierRegNumber"]
            and item["totalAmount"] == -row["totalAmount"] and item["repItems"] == row["repItems"]
        ), None)
        if original is None:
            unmatched.add(row["id"])
            plan.conflicts.append({"id": row["id"], "gross": _won(row["totalAmount"]), "reason": "amendment has no original in this window"})
            if named and len(ORIGINAL_APPROVAL.findall(row["note"])) == 1:
                approval = named[1].replace("-", "")
                plan.amended_on[approval] = row["reportingDate"]
                plan.outside.append({"id": approval, "amendment": row["id"], "day": row["reportingDate"], "gross": -_won(row["totalAmount"]), "facts": (
                    -_won(row["supplyValue"]), -_won(row["taxAmount"]), "sale" if row["type"] == "SALES" else "purchase")})
            continue
        if (named and len(ORIGINAL_APPROVAL.findall(row["note"])) == 1
                and all(original[k] == -row[k] for k in ("supplyValue", "taxAmount"))):
            plan.named_originals[original["id"]] = (
                _won(original["supplyValue"]), _won(original["taxAmount"]),
                "sale" if original["type"] == "SALES" else "purchase",
            )
        plan.amended_on[original["id"]] = row["reportingDate"]
        cancelled |= {row["id"], original["id"]}
    for row in in_scope:
        if row["id"] in unmatched:
            continue
        if row["id"] in cancelled:
            plan.skipped.append({"id": row["id"], "gross": _won(row["totalAmount"]), "reason": "cancelled pair, net 0"})
            if row["id"] not in plan.named_originals:
                continue  # Else it is recorded and then cancelled, as if it had come a day earlier.
        sale = row["type"] == "SALES"
        party = row["contractorCompanyName"] if sale else row["supplierCompanyName"]
        (plan.pairs if row["id"] in cancelled else plan.drafts).append((TransactionInput(
            external_id=f"clobe-invoice:{row['id']}", source=SOURCE, kind="invoice",
            direction="sale" if sale else "purchase", event_date=date.fromisoformat(row["reportingDate"]),
            counterparty=without_card_numbers(party).strip()[:160], net=_won(row["supplyValue"]), tax=_won(row["taxAmount"]),
            gross=_won(row["totalAmount"]), tax_category=TAX_CATEGORY.get(row["taxationType"], "unknown"),
        ), row["id"].replace("-", "")))
    return plan


def ledger_state(db: Database, company: str) -> tuple[list[Recorded], set[str]]:
    """Bank rows and approval numbers recorded by a source other than Clobe."""
    with db.connect() as c:
        keys = c.execute(
            "SELECT namespace, external_id, object_id FROM external_ids WHERE company_id=? AND namespace IN (?,?)",
            (company, NS_CLOBE, NS_APPROVAL)).fetchall()
        # A cancelled row was still recorded once; without it Clobe would add the same movement again.
        rows = db.list(c, company, "transaction", include_cancelled=True)
    clobe = {row["object_id"] for row in keys if row["namespace"] == NS_CLOBE}
    approvals = {row["external_id"] for row in keys if row["namespace"] == NS_APPROVAL and row["object_id"] not in clobe}
    recorded = [
        Recorded(item["id"], item["direction"], date.fromisoformat(item["event_date"]), item["gross"])
        for item in rows if item["kind"] == "bank" and item["id"] not in clobe
    ]
    return recorded, approvals


def _plain(number: str) -> str:
    """One number is one invoice, with dashes or without. The numbers of bank rows are kept as they are."""
    return number.replace("-", "") if number.startswith("clobe-invoice:") else number


def _imported(db: Database, company: str) -> set[str]:
    """External numbers as recorded, and the same ones without dashes."""
    with db.connect() as c:
        numbers = {row["external_id"] for row in c.execute(
            "SELECT external_id FROM external_ids WHERE company_id=? AND namespace=?", (company, NS_CLOBE))}
    return numbers | {_plain(n) for n in numbers}


def pending_count(db: Database, company: str, plans: Iterable[ClobePlan]) -> int:
    imported = _imported(db, company)
    return sum(_plain(draft.external_id) not in imported for plan in plans for draft, _approval in (*plan.drafts, *plan.pairs))


def cancelled_after_recording(db: Database, company: str, plan: ClobePlan) -> list[dict[str, Any]]:
    """Only active imports still need cancellation or reversal."""
    with db.connect() as c:
        imported = {_plain(row["external_id"]): row["object_id"] for row in c.execute(
            "SELECT x.external_id,x.object_id FROM external_ids x JOIN objects o "
            "ON o.company_id=x.company_id AND o.id=x.object_id AND o.kind='transaction' "
            "WHERE x.company_id=? AND x.namespace=? AND json_extract(o.body,'$.state') IS NOT 'CANCELLED'",
            (company, NS_CLOBE))}
        svc = Service(db)
        notes = db.list(c, company, AMENDMENT)
        noted = {n["transaction_id"] for n in notes if "amendment" not in n}
        parts = {(n["transaction_id"], n["amendment"]): n["gross"] for n in notes if "amendment" in n}
        results = []

        def undated(tx: dict[str, Any]) -> bool:
            """Cancelled by an older version, which did not keep the day of the amendment."""
            return (tx.get("state") == "CANCELLED" and tx["id"] not in noted and str(tx.get("cancel_reason")).startswith(AMENDED)
                    and not re.search(r"\d{4}-\d\d-\d\d$", tx["cancel_reason"]))
        reduced = {ident for ident, _ in parts}
        for item in plan.outside:  # Also those made smaller by this very export.
            found = c.execute("SELECT object_id FROM external_ids WHERE company_id=? AND namespace=? AND external_id=?", (company, NS_APPROVAL, item["id"])).fetchone()
            tx = db.get(c, company, "transaction", found["object_id"]) if found else None
            if tx and tx["kind"] == "invoice" and item["facts"][:2] != (tx["net"], tx["tax"]):
                reduced.add(tx["id"])
        for item in plan.skipped:
            ident = imported.get(_plain(f"clobe-invoice:{item['id']}"))
            if not ident:
                continue
            tx = db.get(c, company, "transaction", ident)
            entry = {**item, "reason": "cancelled after it was recorded"}
            if ident in reduced:
                if item["gross"] == tx["gross"]:
                    results.append({**entry, "reason": "the amendments exceed the invoice"})  # A person must look.
                continue
            if (tx["source"] == SOURCE and tx["kind"] == "invoice" and tx["gross"] == item["gross"]
                    and plan.named_originals.get(item["id"]) == (tx["net"], tx["tax"], tx["direction"])):
                try:
                    svc.check_cancellable(c, company, tx)
                except DomainError as error:
                    entry.update({"reason": error.code} | ({} if ident in noted else {"to_note": ident}))
                else:
                    entry.update(transaction_id=ident, expected_revision=tx["revision"])
            results.append(entry)
        for ident, facts in plan.named_originals.items():
            # An older version cancelled without keeping the day of the amendment.
            found = c.execute("SELECT object_id FROM external_ids WHERE company_id=? AND namespace=? AND replace(external_id,'-','')=?", (company, NS_CLOBE, _plain(f"clobe-invoice:{ident}"))).fetchone()
            tx = db.get(c, company, "transaction", found["object_id"]) if found else None
            if tx and undated(tx) and (tx["net"], tx["tax"], tx["direction"]) == facts:
                results.append({"id": ident, "gross": tx["gross"], "reason": "the day of the amendment was not kept", "to_note": tx["id"]})
        for item in plan.outside:
            # The approval number is the tax office's own, so it names the invoice whatever source recorded it.
            found = c.execute("SELECT object_id FROM external_ids WHERE company_id=? AND namespace=? AND external_id=?", (company, NS_APPROVAL, item["id"])).fetchone()
            tx = db.get(c, company, "transaction", found["object_id"]) if found else None
            net, tax, side = item["facts"]
            if not tx or tx["kind"] != "invoice" or tx["direction"] != side:
                continue
            if (net, tax) != (tx["net"], tx["tax"]):
                number = item["amendment"].replace("-", "")
                before = sum(gross for (ident, other), gross in parts.items() if ident == tx["id"] and other != number)
                if tx.get("state") == "CANCELLED" or not (0 <= net <= tx["net"] and 0 <= tax <= tx["tax"]) or before + item["gross"] > tx["gross"]:
                    continue
                plan.conflicts = [x for x in plan.conflicts if x["id"] != item["amendment"]]
                parts[tx["id"], number] = item["gross"]
                results.append({"id": item["id"], "gross": item["gross"], "reason": "reduced in part; the ledger keeps the full invoice", "to_note": tx["id"], "day": item["day"],
                                "part": {"amendment": number, "net": net, "tax": tax, "gross": item["gross"]}})
                continue
            plan.conflicts = [x for x in plan.conflicts if x["id"] != item["amendment"]]
            if tx.get("state") == "CANCELLED":
                if undated(tx):
                    results.append({"id": item["id"], "gross": tx["gross"], "reason": "the day of the amendment was not kept", "to_note": tx["id"], "day": item["day"]})
                continue
            entry = {"id": item["id"], "gross": item["gross"], "reason": "cancelled after it was recorded", "day": item["day"]}
            if tx["id"] in reduced:
                results.append({**entry, "reason": "the amendments exceed the invoice"})
                continue
            try:
                svc.check_cancellable(c, company, tx)
            except DomainError as error:
                entry.update({"reason": error.code} | ({} if tx["id"] in noted else {"to_note": tx["id"]}))
            else:
                entry.update(transaction_id=tx["id"], expected_revision=tx["revision"])
            results.append(entry)
        return results


def _note_amendment(db: Database, actor: Actor, company: str, ident: str, day: str, part: dict[str, Any] | None = None) -> None:
    """The invoice, its allocations and its journal stay for a person to correct; only the reports read this."""
    with db.transaction() as c:
        Service(db).auth.guard(c, actor, company, ("owner", "preparer"))
        number = (part or {}).get("amendment")  # Without one, the whole invoice was taken back.
        if any((n["transaction_id"], n.get("amendment")) == (ident, number) for n in db.list(c, company, AMENDMENT)):
            return
        db.create(c, company, AMENDMENT, {"transaction_id": ident, "amended_on": day, **(part or {})})
        db.audit(c, company, actor.id, "invoice.amendment_noted", ident, {"amended_on": day})


def apply_plan(db: Database, actor: Actor, company: str, plans: Iterable[ClobePlan]) -> dict[str, int]:
    svc = Service(db)
    imported = _imported(db, company)
    created = unchanged = voided = 0
    has_pairs = False
    for plan in plans:
        for draft, approval, pair in (*((*d, False) for d in plan.drafts), *((*d, True) for d in plan.pairs)):
            if _plain(draft.external_id) in imported:
                unchanged += 1
                continue
            try:
                row = svc.create_transaction(actor, company, draft)
            except DomainError as error:
                if not pair or error.code not in {"PERIOD_LOCKED", "BEFORE_OPENING_DATE"}:
                    raise
                plan.conflicts.append({"id": approval or draft.external_id, "gross": draft.gross, "reason": error.code})
                continue
            if approval:
                _link_approval(db, company, approval, str(row["id"]), digest(draft.model_dump(mode="json")))
            created += 1
        if plan.skipped or plan.outside:
            has_pairs = True
            for item in cancelled_after_recording(db, company, plan):
                if "transaction_id" not in item:
                    if "to_note" in item:
                        _note_amendment(db, actor, company, item["to_note"], item.get("day") or plan.amended_on[item["id"]], item.get("part"))
                    plan.conflicts.append(item)
                    continue
                try:
                    svc.cancel_transaction(actor, company, item["transaction_id"], item["expected_revision"],
                                           f"{AMENDED} · 당초 승인번호 {item['id']} · {item.get('day') or plan.amended_on[item['id']]}")
                except DomainError as error:
                    if error.code not in {"PERIOD_LOCKED", "BEFORE_OPENING_DATE", "POSTED_TRANSACTION",
                                          "ALLOCATED_TRANSACTION", "STALE_VERSION", "NOT_FOUND", "TRANSACTION_CANCELLED"}:
                        raise
                    plan.conflicts.append({**item, "reason": error.code})
                else:
                    voided += 1
    counts = {"created": created, "unchanged": unchanged}
    if has_pairs:
        counts["voided"] = voided
    return counts
