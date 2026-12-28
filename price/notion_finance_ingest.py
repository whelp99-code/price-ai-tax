"""Apply a Notion finance snapshot as transaction drafts only.

Does not create journals, file returns, or call the network.
Amount mismatches against an existing hometax-approval key are quarantined.
"""
from __future__ import annotations

import json
from datetime import date
from typing import Any, Mapping

from .auth import Actor
from .db import Database, digest, payload
from .models import TransactionInput
from .notion_finance_map import Hold, Mapped, MapReport
from .service import Service, WRITERS

NS_PAGE = "transaction:notion"
NS_APPROVAL = "hometax-approval"
NS_QUARANTINE = "notion-quarantine"
NS_CLOBE = "transaction:clobe"
KIND_QUARANTINE = "notion_quarantine"

def _create_draft(draft: TransactionInput) -> TransactionInput:
    """Blob rows require file bytes. Notion file refs are names, not stored bytes."""
    if draft.evidence_ids and all(item.startswith("notion-file:") for item in draft.evidence_ids):
        return draft.model_copy(update={"evidence_ids": []})
    return draft


def last_edited_time(row: Mapping[str, Any]) -> str:
    direct = row.get("lastEditedTime") or row.get("last_edited_time")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    props = row.get("properties") if isinstance(row.get("properties"), Mapping) else {}
    for key in ("last_edited_time", "최종 편집 일시"):
        value = props.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def edited_index(rows: list[Mapping[str, Any]]) -> dict[str, str]:
    found: dict[str, str] = {}
    for row in rows:
        page_id = str(row.get("sourceId") or "").strip()
        if page_id:
            found[page_id] = last_edited_time(row)
    return found


def _tx_fields(body: Mapping[str, Any]) -> dict[str, Any]:
    return {key: body[key] for key in TransactionInput.model_fields if key in body}


def _same_business(body: Mapping[str, Any], draft: TransactionInput) -> bool:
    current = TransactionInput.model_validate({**_tx_fields(body), **(body.get("payee_corrected") or {})}).model_dump(mode="json")
    return current == draft.model_dump(mode="json")


def _draft_block_reason(db: Database, c, company: str, object_id: str) -> str | None:
    if db.get(c, company, "transaction", object_id).get("state") == "CANCELLED":
        return "transaction cancelled; draft not overwritten"
    row = c.execute(
        """SELECT 1 FROM objects
           WHERE company_id=? AND kind='journal'
             AND json_extract(body,'$.transaction_id')=?
             AND json_extract(body,'$.state')!='SUPERSEDED'""",
        (company, object_id),
    ).fetchone()
    return "journal exists; draft not overwritten" if row is not None else None


def _allocated(db: Database, c, company: str, object_id: str) -> bool:
    return any(object_id in (row["bank_id"], row["invoice_id"]) for row in db.list(c, company, "allocation"))


def _approval_owner(c, company: str, approval: str) -> str | None:
    row = c.execute(
        "SELECT object_id FROM external_ids WHERE company_id=? AND namespace=? AND external_id=?",
        (company, NS_APPROVAL, approval),
    ).fetchone()
    return None if row is None else row["object_id"]


def _stored_amounts(c, company: str, object_id: str) -> tuple[int, int, int] | None:
    row = c.execute(
        "SELECT body FROM objects WHERE company_id=? AND kind='transaction' AND id=?",
        (company, object_id),
    ).fetchone()
    if row is None:
        return None
    body = json.loads(row["body"])
    return int(body["net"]), int(body["tax"]), int(body["gross"])


def _page_object(c, company: str, external_id: str) -> str | None:
    row = c.execute(
        "SELECT object_id FROM external_ids WHERE company_id=? AND namespace=? AND external_id=?",
        (company, NS_PAGE, external_id),
    ).fetchone()
    return None if row is None else row["object_id"]


def _clobe_twins(c, company: str, item: Mapped) -> list[str]:
    """Clobe drafts of this same transaction that no Notion page owns yet."""
    rows = c.execute(
        """SELECT o.id, o.body FROM objects o
           JOIN external_ids e ON e.company_id=o.company_id AND e.object_id=o.id AND e.namespace=?
           WHERE o.company_id=? AND o.kind='transaction'
             AND json_extract(o.body,'$.direction')=? AND json_extract(o.body,'$.gross')=?
             AND NOT EXISTS (SELECT 1 FROM external_ids p
                             WHERE p.company_id=o.company_id AND p.object_id=o.id AND p.namespace=?)""",
        (NS_CLOBE, company, item.direction, item.gross, NS_PAGE),
    ).fetchall()
    if item.kind == "invoice":
        owner = _approval_owner(c, company, item.approval) if item.approval else None
        return [row["id"] for row in rows if row["id"] == owner]
    active, cancelled = {}, {}
    for row in rows:
        body = json.loads(row["body"])
        gap = abs((date.fromisoformat(body["event_date"]) - item.draft.event_date).days)
        if gap <= 3:
            matches = cancelled if body.get("state") == "CANCELLED" else active
            matches[row["id"]] = gap
    # Keep cancelled-only matches for the hold check so we never recreate them.
    gaps = active or cancelled
    closest = min(gaps.values(), default=None)
    return [key for key, gap in gaps.items() if gap == closest]


def _adopt(db: Database, company: str, object_id: str, draft: TransactionInput) -> None:
    with db.transaction() as c:
        c.execute(
            "INSERT INTO external_ids VALUES(?,?,?,?,?)",
            (company, NS_PAGE, draft.external_id, digest(draft.model_dump(mode="json")), object_id),
        )


def _upsert_quarantine(db: Database, actor: Actor, company: str, page_id: str, body: dict) -> None:
    with db.transaction() as c:
        old = c.execute(
            "SELECT object_id FROM external_ids WHERE company_id=? AND namespace=? AND external_id=?",
            (company, NS_QUARANTINE, page_id),
        ).fetchone()
        stored = {**body, "author": actor.id}
        if old:
            current = db.get(c, company, KIND_QUARANTINE, old["object_id"])
            if all(current.get(key) == body[key] for key in body):
                return
            db.replace(c, company, KIND_QUARANTINE, current["id"], stored, current["revision"])
            return
        rec = db.create(c, company, KIND_QUARANTINE, stored)
        c.execute(
            "INSERT INTO external_ids VALUES(?,?,?,?,?)",
            (company, NS_QUARANTINE, page_id, digest(body), rec["id"]),
        )


def _stamp_provenance(db: Database, company: str, object_id: str, provenance: dict[str, str]) -> bool:
    with db.transaction() as c:
        current = db.get(c, company, "transaction", object_id)
        if current.get("notion_provenance") == provenance:
            return False
        db.replace(
            c,
            company,
            "transaction",
            object_id,
            {**payload(current), "notion_provenance": provenance},
            current["revision"],
        )
    return True


def _link_approval(db: Database, company: str, approval: str, object_id: str, body_hash: str) -> None:
    with db.transaction() as c:
        row = c.execute(
            "SELECT object_id, body_hash FROM external_ids WHERE company_id=? AND namespace=? AND external_id=?",
            (company, NS_APPROVAL, approval),
        ).fetchone()
        if row is None:
            c.execute(
                "INSERT INTO external_ids VALUES(?,?,?,?,?)",
                (company, NS_APPROVAL, approval, body_hash, object_id),
            )
            return
        if row["object_id"] != object_id:
            raise RuntimeError("approval key belongs to another object")
        if row["body_hash"] == body_hash:
            return
        c.execute(
            "UPDATE external_ids SET body_hash=? WHERE company_id=? AND namespace=? AND external_id=?",
            (body_hash, company, NS_APPROVAL, approval),
        )


def _replace_draft(
    db: Database,
    company: str,
    object_id: str,
    draft: TransactionInput,
    provenance: dict[str, str],
    author: str,
) -> None:
    values = draft.model_dump(mode="json")
    body_hash = digest(values)
    with db.transaction() as c:
        current = db.get(c, company, "transaction", object_id)
        # The fee was recorded in the ledger, not on the page: keep it while it is still part of a larger payment.
        fee = {"bank_fee": current["bank_fee"]} if draft.direction == "payment" and current.get("bank_fee", 0) < draft.gross and "bank_fee" in current else {}
        corrected = current.get("payee_corrected")
        if corrected and all(values[k] == corrected[k] for k in corrected):  # The page still names the old payee.
            fee |= {"payee_corrected": corrected, **{k: current[k] for k in corrected}}
        db.replace(
            c,
            company,
            "transaction",
            object_id,
            {**values, **fee, "source_hash": body_hash, "author": author, "notion_provenance": provenance},
            current["revision"],
        )
        c.execute(
            "UPDATE external_ids SET body_hash=? WHERE company_id=? AND namespace=? AND external_id=?",
            (body_hash, company, NS_PAGE, draft.external_id),
        )
        db.audit(c, company, author, "transaction.source_updated", object_id, {"source_hash": body_hash})


def _quarantine(db: Database, actor: Actor, company: str, item: Mapped | Hold, reason: str, edited: str, approval: str) -> dict[str, Any]:
    _upsert_quarantine(
        db,
        actor,
        company,
        item.page_id,
        {
            "page_id": item.page_id,
            "reason": reason,
            "classification": item.classification,
            "net": item.net,
            "tax": item.tax,
            "gross": item.gross,
            "approval_tail": (approval or "")[-4:],
            "last_edited_time": edited,
        },
    )
    return {
        "page_id": item.page_id,
        "reason": reason,
        "classification": item.classification,
        "gross": item.gross,
        "approval_tail": (approval or "")[-4:],
    }


def apply_drafts(
    db: Database,
    actor: Actor,
    company: str,
    report: MapReport,
    edited_by_page: Mapping[str, str],
) -> dict[str, Any]:
    """Insert or refresh drafts. Never writes kind=journal."""
    svc = Service(db)
    with db.connect() as c:
        svc.auth.guard(c, actor, company, WRITERS)
    inserted = updated = quarantined = unchanged = provenance_writes = adopted = 0
    disappeared: list[str] = []
    quarantine_rows: list[dict[str, Any]] = []
    seen_pages: set[str] = set()

    def hold(item: Mapped | Hold, reason: str, edited: str, approval: str = "") -> None:
        nonlocal quarantined
        quarantined += 1
        quarantine_rows.append(_quarantine(db, actor, company, item, reason, edited, approval))

    for item in report.holds:
        seen_pages.add(item.page_id)
        edited = edited_by_page.get(item.page_id, "")
        hold(item, item.reason, edited, "")
        with db.connect() as c:
            existing_id = _page_object(c, company, f"notion-page:{item.page_id}")
            blocked = _draft_block_reason(db, c, company, existing_id) if existing_id else None
        if existing_id and not blocked:
            _stamp_provenance(db, company, existing_id, {"page_id": item.page_id, "last_edited_time": edited})

    for item in report.loaded:
        seen_pages.add(item.page_id)
        edited = edited_by_page.get(item.page_id, "")
        provenance = {"page_id": item.page_id, "last_edited_time": edited}
        approval = item.approval or ""
        with db.connect() as c:
            existing_id = _page_object(c, company, item.draft.external_id)
            owner = _approval_owner(c, company, approval) if approval else None
            stored = _stored_amounts(c, company, owner) if owner else None
            twins = _clobe_twins(c, company, item) if existing_id is None else []
            blocked = None
            for key in (existing_id, *twins):
                if key:
                    blocked = _draft_block_reason(db, c, company, key)
                    if blocked:
                        break
        incoming = (item.net, item.tax, item.gross)
        if approval and owner and stored is not None and stored != incoming:
            hold(item, "amount mismatch with existing hometax-approval key", edited, approval)
            continue
        if len(twins) > 1:
            hold(item, "more than one clobe draft matches; not fixed", edited, approval)
            continue
        if twins and not blocked:
            _adopt(db, company, twins[0], item.draft)
            existing_id = twins[0]
            adopted += 1
        if approval and owner and existing_id is None:
            hold(item, "hometax-approval key already used", edited, approval)
            continue
        if approval and owner and existing_id and owner != existing_id:
            hold(item, "hometax-approval key already used", edited, approval)
            continue
        if blocked:
            hold(item, blocked, edited, approval)
            continue
        if existing_id is None:
            created = svc.create_transaction(actor, company, _create_draft(item.draft))
            if created["deduplicated"]:
                raise RuntimeError("natural key missing from lookup but create deduplicated")
            inserted += 1
            if item.draft.evidence_ids:
                _replace_draft(db, company, created["id"], item.draft, provenance, actor.id)
                provenance_writes += 1
            elif _stamp_provenance(db, company, created["id"], provenance):
                provenance_writes += 1
            if approval:
                _link_approval(db, company, approval, created["id"], digest(item.draft.model_dump(mode="json")))
            continue
        with db.connect() as c:
            current = db.get(c, company, "transaction", existing_id)
            allocated = _allocated(db, c, company, existing_id)
        if allocated and (current["net"], current["tax"], current["gross"]) != incoming:
            hold(item, "allocations exist; amount not overwritten", edited, approval)
            continue
        if _same_business(current, item.draft):
            if _stamp_provenance(db, company, existing_id, provenance):
                provenance_writes += 1
            else:
                unchanged += 1
            if approval:
                _link_approval(db, company, approval, existing_id, digest(item.draft.model_dump(mode="json")))
            continue
        _replace_draft(db, company, existing_id, item.draft, provenance, current.get("author") or actor.id)
        if approval:
            _link_approval(db, company, approval, existing_id, digest(item.draft.model_dump(mode="json")))
        updated += 1

    with db.connect() as c:
        rows = c.execute(
            "SELECT external_id FROM external_ids WHERE company_id=? AND namespace=?",
            (company, NS_PAGE),
        ).fetchall()
        journals = c.execute(
            "SELECT count(*) FROM objects WHERE company_id=? AND kind='journal'",
            (company,),
        ).fetchone()[0]
    for row in rows:
        page_id = str(row["external_id"]).removeprefix("notion-page:")
        if page_id not in seen_pages:
            disappeared.append(page_id)
    return {
        "inserted": inserted,
        "updated": updated,
        "adopted": adopted,
        "quarantined": quarantined,
        "unchanged": unchanged,
        "provenance": provenance_writes,
        "disappeared": disappeared,
        "quarantine": quarantine_rows,
        "journals": int(journals),
    }
