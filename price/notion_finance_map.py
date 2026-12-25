"""Map a Notion finance snapshot row to a price transaction draft.

Amounts are never rewritten. A row whose own figures disagree, or whose
figures disagree with an external approval, is HOLD.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Literal
from urllib.parse import unquote, urlparse

from pydantic import JsonValue

from .models import TransactionInput
from .owner_decisions import ADVANCE_PURPOSE, OwnerDecision, find_decision

CLASSIFICATION: dict[
    str,
    tuple[Literal["invoice", "bank"], Literal["sale", "purchase", "receipt", "payment"]],
] = {
    "매출": ("invoice", "sale"),
    "매입": ("invoice", "purchase"),
    "기타입금": ("bank", "receipt"),
    "기타출금": ("bank", "payment"),
}

_DATE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_TITLE_ISSUE_DATE = re.compile(r"\|\s*(20\d{2}-\d{2}-\d{2})\s*$")
_APPROVAL_EXACT = re.compile(r"^[0-9]{24}$")
_INVOICE_KEY = re.compile(r"^invoice\|([0-9]{24})$")

def _rounded_ten_percent(net: int) -> int:
    """Half-up 10 percent of net, in won."""
    sign = -1 if net < 0 else 1
    return sign * ((abs(net) + 5) // 10)


def _invoice_tax_within_one_won(net: int, tax: int) -> bool:
    return abs(tax - _rounded_ten_percent(net)) <= 1

SOURCE = "notion"
ATTACHMENT = "증빙"
_EVIDENCE_REF = "notion-file:"


@dataclass(frozen=True)
class Hold:
    page_id: str
    classification: str
    reason: str
    net: int | None = None
    tax: int | None = None
    gross: int | None = None
    approval_tail: str = ""
    issue_date: date | None = None
    approval: str | None = None
    counterparty: str = ""
    external_gross: int | None = None
    supplier_biz: str = ""

    @property
    def held(self) -> bool:
        return True


@dataclass(frozen=True)
class Mapped:
    page_id: str
    classification: str
    kind: str
    direction: str
    net: int
    tax: int
    gross: int
    approval: str | None
    keys: dict[str, str]
    draft: TransactionInput
    issue_date: date | None = None
    supplier_biz: str = ""

    @property
    def held(self) -> bool:
        return False


def is_exempt(item: object) -> bool:
    return isinstance(item, Mapped) and item.draft.tax_category == "exempt"


@dataclass
class MapReport:
    rows: int = 0
    by_class: dict[str, int] = field(default_factory=dict)
    loaded: list[Mapped] = field(default_factory=list)
    holds: list[Hold] = field(default_factory=list)
    hometax_separate: list[dict[str, str]] = field(default_factory=list)
    @property
    def hold_count(self) -> int:
        return len(self.holds)

    def purchase_notion_gross(self) -> int:
        total = 0
        for item in (*self.loaded, *self.holds):
            if item.classification == "매입" and item.gross is not None:
                total += item.gross
        return total

    def purchase_loaded_gross(self) -> int:
        return sum(item.gross for item in self.loaded if item.direction == "purchase")

    def purchase_taxable_gross(self) -> int:
        """Comparable with the Hometax tax-invoice export, which has no tax-free invoices."""
        return sum(
            item.gross for item in self.loaded
            if item.direction == "purchase" and not is_exempt(item)
        )


def _money(value: JsonValue, label: str) -> int | Hold:
    if isinstance(value, bool) or not isinstance(value, int):
        return Hold("", "", f"{label} is not an integer; not fixed")
    if value < 0:
        return Hold("", "", f"{label} is negative; not fixed")
    return value


def _date_from(*texts: str | None) -> date | None:
    for text in texts:
        if not text:
            continue
        match = _DATE.search(str(text))
        if match:
            return date.fromisoformat(match.group(1))
    return None
def supplier_biz_digits(props: Mapping[str, JsonValue]) -> str:
    """10-digit supplier number only. A shorter or longer run is not a key."""
    raw = props.get("공급자사업자등록번호") or props.get("사업자번호") or ""
    if not raw:
        memo = str(props.get("메모") or "")
        labeled = re.search(
            r"(?:공급자사업자등록번호|사업자번호)\s*[:：]\s*([0-9][0-9\- ]{8,16})",
            memo,
        )
        raw = labeled.group(1) if labeled else ""
    digits = re.sub(r"\D", "", str(raw))
    return digits if len(digits) == 10 else ""
def approval_date(approval: str) -> date:
    if not re.fullmatch(r"[0-9]{8}[0-9A-Za-z]{16}", approval):
        raise ValueError("invalid approval")
    return date.fromisoformat(approval[:8])


def purchase_issue_date(title: str) -> date | None:
    """Original issue date at the end of 거래명. Not 실제 처리일 or createdAt."""
    match = _TITLE_ISSUE_DATE.search(title or "")
    if not match:
        return None
    try:
        return date.fromisoformat(match.group(1))
    except ValueError:
        return None


def _labeled_approval_token(memo: str) -> tuple[str | None, bool, str]:
    """Return the token immediately after an explicit Hometax approval label.

    A later bare 24-digit run is never a substitute for a bad labeled token.
    The third value is the raw token tail, kept even when the token is not loadable.
    """
    labeled = re.search(r"홈택스\s*승인번호\s*[:：]", memo or "")
    if not labeled:
        return None, False, ""
    rest = (memo or "")[labeled.end():]
    token_match = re.match(r"\s*([0-9A-Za-z-]+)", rest)
    if not token_match:
        return None, True, ""
    token = token_match.group(1)
    if _APPROVAL_EXACT.fullmatch(token):
        return token, True, token[-4:]
    return None, True, token[-4:]


def _approval(natural_key: str, memo: str) -> tuple[str | None, str | None, str]:
    """Return (approval, conflict_reason, tail). Never picks a winner."""
    from_key = None
    match = _INVOICE_KEY.match(natural_key.strip())
    if match:
        from_key = match.group(1)
    elif natural_key.strip().lower().startswith("invoice|"):
        return None, "approval is not exactly 24 digits; not loaded", ""
    from_memo, labeled, labeled_tail = _labeled_approval_token(memo or "")
    if labeled and from_memo is None:
        return None, "approval is not a complete 24-digit number; not loaded", labeled_tail
    if from_key and from_memo and from_key != from_memo:
        return None, "approval in natural key and memo disagree; not fixed", ""
    return from_key or from_memo, None, (from_key or from_memo or "")[-4:]


def _attachment_name(value: str) -> str:
    text = value.strip()
    if text.startswith(("http://", "https://")):
        path = unquote(urlparse(text).path)
        text = path.rsplit("/", 1)[-1].strip()
    if not text or text in {".", ".."} or "/" in text or "\\" in text or any(ord(ch) < 32 for ch in text):
        return ""
    return text[:160]


def _file_token(value: object) -> str:
    text = str(value or "").strip()
    if not text or text.startswith(("http://", "https://")):
        return ""
    if text in {".", ".."} or any(ch in text for ch in "/\\:?#&=") or any(ord(ch) < 32 or ch.isspace() for ch in text):
        return ""
    return text[:80]


def _file_id(item: Mapping[str, Any]) -> str:
    candidates = [item.get("id")]
    for key in ("file", "file_upload", "external"):
        body = item.get(key)
        if isinstance(body, Mapping):
            candidates.append(body.get("id"))
    for raw in candidates:
        token = _file_token(raw)
        if token:
            return token
    return ""


def _names_from_file_item(item: Mapping[str, Any]) -> str:
    name = _attachment_name(str(item.get("name") or ""))
    if name:
        return name
    body = item.get("file") if isinstance(item.get("file"), Mapping) else item.get("external")
    if not isinstance(body, Mapping):
        return ""
    return _attachment_name(str(body.get("url") or ""))


def _attachment_refs(page_id: str, props: Mapping[str, Any]) -> list[str] | Hold:
    """Read the Notion files property. Never stores a signed URL or an amount."""
    raw = props.get(ATTACHMENT)
    if raw in (None, "", []):
        return []
    found: list[tuple[str, str]] = []
    if isinstance(raw, Mapping):
        if raw.get("type") not in (None, "files") or not isinstance(raw.get("files"), list):
            return Hold(page_id, "", "attachment property unreadable; not fixed")
        if raw.get("has_more"):
            return Hold(page_id, "", "attachment list incomplete; not fixed")
        items = raw.get("files") or []
        for item in items:
            if not isinstance(item, Mapping):
                return Hold(page_id, "", "attachment property unreadable; not fixed")
            found.append((_names_from_file_item(item), _file_id(item)))
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                found.append((_attachment_name(item), ""))
            elif isinstance(item, Mapping):
                found.append((_names_from_file_item(item), _file_id(item)))
            else:
                return Hold(page_id, "", "attachment property unreadable; not fixed")
    elif isinstance(raw, str):
        found.append((_attachment_name(raw), ""))
    else:
        return Hold(page_id, "", "attachment property unreadable; not fixed")
    if any(not name for name, _token in found):
        return Hold(page_id, "", "attachment without name; not fixed")
    if len(found) > 30:
        return Hold(page_id, "", "more than 30 attachments; not fixed")
    refs: list[str] = []
    used: set[str] = set()
    # 순번 참조는 순서 변경 시 재생성. A Notion file id stays stable.
    for index, (name, token) in enumerate(found, start=1):
        marker = token or str(index)
        ref = f"{_EVIDENCE_REF}{page_id}:{marker}:{name}"
        if ref in used:
            ref = f"{_EVIDENCE_REF}{page_id}:{index}:{marker}:{name}"
        if ref in used:
            return Hold(page_id, "", "attachment refs collided; not fixed")
        used.add(ref)
        refs.append(ref)
    return refs


def _counterparty(props: Mapping[str, JsonValue]) -> str:
    named = props.get("거래처")
    if isinstance(named, str) and named.strip():
        return named.strip()[:160]
    title = str(props.get("거래명") or "").strip()
    head = title.split("|", 1)[0].strip()
    return (head or title or "unknown")[:160]


def _event_date(props: Mapping[str, JsonValue]) -> date | None:
    processed_date = props.get("실제 처리일")
    return _date_from(
        processed_date if isinstance(processed_date, str) else None,
        str(props.get("거래명") or ""),
        str(props.get("자연키") or ""),
        str(props.get("메모") or ""),
    )


def _row_decision(row: Mapping[str, JsonValue], decisions: list[OwnerDecision]) -> OwnerDecision | None:
    properties = row.get("properties")
    props = properties if isinstance(properties, Mapping) else row
    gross = props.get("합계")
    party = f"{_counterparty(props)} {props.get('거래명') or ''}"
    return find_decision(decisions, _event_date(props), gross if isinstance(gross, int) else None, party)


def map_row(row: Mapping[str, JsonValue], decision: OwnerDecision | None = None) -> Mapped | Hold:
    """Map one snapshot finance object. Does not read a database."""
    page_id = str(row.get("sourceId") or "").strip()
    properties = row.get("properties")
    props = properties if isinstance(properties, Mapping) else row
    classification = str(props.get("구분") or "").strip()
    approval, approval_conflict, approval_tail = _approval(str(props.get("자연키") or ""), str(props.get("메모") or ""))
    issue_date = purchase_issue_date(str(props.get("거래명") or "")) if classification == "매입" else None
    if not page_id:
        return Hold("", classification, "missing notion page id; not fixed")
    pair = CLASSIFICATION.get(classification)
    if pair is None:
        return Hold(page_id, classification, f"unknown classification {classification}; not fixed")
    kind, direction = pair
    raw_tax = props.get("부가세")
    if kind == "bank" and raw_tax in (None, ""):
        raw_tax = 0
    amounts: list[int] = []
    for label, value in (("net", props.get("금액")), ("tax", raw_tax), ("gross", props.get("합계"))):
        parsed = _money(value, label)
        if isinstance(parsed, Hold):
            return Hold(page_id, classification, parsed.reason, issue_date=issue_date, approval_tail=approval_tail, approval=approval)
        amounts.append(parsed)
    net, tax, gross = amounts
    if net + tax != gross:
        return Hold(
            page_id,
            classification,
            "net+tax!=gross; conflicting values not fixed",
            net,
            tax,
            gross,
            issue_date=issue_date,
            approval_tail=approval_tail,
            approval=approval,
        )
    if kind == "bank" and tax:
        return Hold(page_id, classification, "tax on bank-only row; not fixed", net, tax, gross, issue_date=issue_date, approval_tail=approval_tail, approval=approval)
    if approval_conflict:
        return Hold(
            page_id,
            classification,
            approval_conflict,
            net,
            tax,
            gross,
            approval_tail=approval_tail,
            approval=approval,
            issue_date=issue_date,
        )
    treatment = decision.treatment if decision else None
    fits = {
        None: True,
        "not_invoice": classification == "매입" and tax == 0 and approval is None,
        "exempt": kind == "invoice" and tax == 0,
        "advance": direction == "payment",
    }[treatment]
    if not fits:
        return Hold(page_id, classification, f"owner decision {treatment} does not fit this row; not fixed", net, tax, gross, issue_date=issue_date, approval_tail=approval_tail, approval=approval)
    if treatment == "not_invoice":
        classification, kind, direction, issue_date = "기타출금", "bank", "payment", None
    if kind == "invoice" and tax == 0 and treatment != "exempt":
        return Hold(
            page_id,
            classification,
            "invoice tax is 0; exempt/zero not distinguishable; not fixed",
            net,
            tax,
            gross,
            issue_date=issue_date,
            approval_tail=approval_tail,
            approval=approval,
        )
    if kind == "invoice" and treatment != "exempt" and not _invoice_tax_within_one_won(net, tax):
        return Hold(
            page_id,
            classification,
            "invoice tax is not 10 percent of net; category not inferred; not fixed",
            net,
            tax,
            gross,
            issue_date=issue_date,
            approval_tail=approval_tail,
            approval=approval,
        )
    try:
        event_date = approval_date(approval) if kind == "invoice" and approval else _event_date(props)
    except ValueError:
        return Hold(page_id, classification, "invalid approval date", net, tax, gross,
                    issue_date=issue_date, approval_tail=approval_tail, approval=approval)
    if event_date is None:
        return Hold(page_id, classification, "no event date; not fixed", net, tax, gross, issue_date=issue_date, approval_tail=approval_tail, approval=approval)
    tax_category = "exempt" if treatment == "exempt" else "standard" if kind == "invoice" else "unknown"
    keys = {"notion-page": page_id}
    if approval:
        keys["hometax-approval"] = approval
    evidence = _attachment_refs(page_id, props)
    if isinstance(evidence, Hold):
        return Hold(page_id, classification, evidence.reason, net, tax, gross)
    draft = TransactionInput(
        external_id=f"notion-page:{page_id}",
        source=SOURCE,
        kind=kind,
        direction=direction,
        event_date=event_date,
        counterparty=_counterparty(props),
        net=net,
        tax=tax,
        gross=gross,
        tax_category=tax_category,
        deductible=None,
        use_type="other" if treatment == "advance" else "expense",
        business_purpose=ADVANCE_PURPOSE if treatment == "advance" else "",
        evidence_ids=evidence,
    )
    return Mapped(
        page_id, classification, kind, direction, net, tax, gross, approval, keys, draft, issue_date=issue_date,
    )


def apply_external_amount_conflict(
    item: Mapped | Hold,
    external: Mapping[str, tuple[int, int, int]],
) -> Mapped | Hold:
    """Hold a purchase whose approval exists externally with different amounts.

    Does not replace Notion figures with the external figures.
    """
    if isinstance(item, Hold) or item.direction != "purchase" or not item.approval:
        return item
    if item.approval not in external:
        return item
    observed = external[item.approval]
    if observed == (item.net, item.tax, item.gross):
        return item
    return Hold(
        item.page_id,
        item.classification,
        "amounts conflict with external approval; notion 금액 treated as given, not fixed",
        item.net,
        item.tax,
        item.gross,
        approval_tail=item.approval[-4:],
        approval=item.approval,
        counterparty=item.draft.counterparty,
        issue_date=item.issue_date,
        external_gross=observed[2],
    )


def purchase_match_verdict(loaded_gross: int, hometax_gross: int, holds: list[Hold]) -> dict[str, str | int]:
    """PASS only when loaded purchase gross equals the Hometax total.

    HOLD_EXPLAINS is a separate field. It is never a pass.
    """
    gap = hometax_gross - loaded_gross
    status = "PASS" if gap == 0 else "FAIL"
    parts: list[str] = []
    explained = 0
    for hold in holds:
        if getattr(hold, "classification", "") != "매입" or getattr(hold, "external_gross", None) is None or hold.gross is None:
            continue
        explained += hold.external_gross
        label = hold.counterparty or "held"
        parts.append(
            f"HOLD_EXPLAINS: {label} …{hold.approval_tail} held {hold.gross:,} vs Hometax {hold.external_gross:,}"
        )
    explains = ""
    if status == "FAIL" and parts:
        closes = explained == gap
        tail = "gap closes if resolved" if closes else f"explained {explained:,} does not equal gap {gap:,}"
        explains = "; ".join(parts) + f" → {tail}"
    return {"status": status, "gap": gap, "hold_explains": explains}


def map_snapshot(
    rows: list[Mapping[str, JsonValue]],
    external_purchases: Mapping[str, tuple[int, int, int]] | None = None,
    decisions: list[OwnerDecision] | None = None,
) -> MapReport:
    report = MapReport(rows=len(rows))
    external_purchases = external_purchases or {}
    chosen = [_row_decision(row, decisions or []) for row in rows]
    for row, decision in zip(rows, chosen):
        item = apply_external_amount_conflict(map_row(row, decision), external_purchases)
        properties = row.get("properties")
        props = properties if isinstance(properties, Mapping) else row
        if decision is not None and chosen.count(decision) > 1:
            item = Hold(item.page_id, str(props.get("구분") or ""), "owner decision matches more than one row; not fixed", item.net, item.tax, item.gross, issue_date=item.issue_date, approval=item.approval)
        biz = supplier_biz_digits(props)
        if biz:
            item = replace(item, supplier_biz=biz)
        if isinstance(item, Hold):
            report.holds.append(item)
        else:
            report.loaded.append(item)
            report.by_class[item.classification] = report.by_class.get(item.classification, 0) + 1
    return report
