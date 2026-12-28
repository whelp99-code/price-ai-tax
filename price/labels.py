"""Provisional bank labels for one company. No posting or allocation."""
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Literal, NotRequired, TypedDict

from .accounts import EXPENSE_ACCOUNTS
from .bank_entries import choices, editable_bank, group_key, stated, trade_name
from .card_uses import is_check_card
from .casework import normalized_id
from .clobe_ledger import WIRE_FEE
from .db import DomainError, now
from .journal_lineage import reversed_entries
from .merchant_kinds import kind_of, private


FEE_LIMIT = 10_000
# The collector's own label. It fills in a question; it never answers one.
_COLLECTED = {
    "payment": {"급여": "wage", "신용카드 대금": "card_bill", "보험료": "insurance", "주주/임원/직원 차입금 상환": "owner_related",
                "대여금 지급": "owner_related", "외주용역비": "invoice_settlement"},
    "receipt": {"매출": "invoice_settlement", "이자수익": "interest_income", "세금 환급": "tax_refund", "주주/임원/직원 차입금": "owner_related"},
}


class Row(TypedDict):
    id: str
    event_date: str
    direction: str
    gross: int
    counterparty: str
    state: NotRequired[str]
    kind: NotRequired[str]
    bank_nature: NotRequired[dict[str, str]]
    allocations: NotRequired[list[dict[str, str]]]
    bank_fee: NotRequired[int]
    open_amount: NotRequired[int]
    memo: NotRequired[str]
    business_purpose: NotRequired[str]
    related_party: NotRequired[bool]
    is_individual: NotRequired[bool]
    bank_type: NotRequired[str]
    collected: NotRequired[str]
    merchant_name: NotRequired[str]
    merchant_industry: NotRequired[str]
    industry: NotRequired[str]


class Proposal(TypedDict):
    id: str
    value: str
    kind: str | None
    decision: Literal["ask", "decided"]
    reason: str
    basis: list[str]
    candidates: list[str]


# Work for a tax is not the tax.
TAX_WORK = r"대행|수수료|기장|자문|상담|신고료|용역|서비스|업무|보수|컨설팅|회계|세무(?!서)"
_PAYMENTS = {
    "card_bill": r"카드대금|카드값|카드결제대금|신용카드자동이체|신용카드결제|"
                 r"^(?:KB|NH)?(?:롯데|신한|삼성|현대|국민|하나|우리|농협|BC|비씨|씨티)카드$",
    "social_insurance": r"4대보험|사회보험|건강보험|국민연금|고용보험|산재보험",
    "vat": rf"^(?!.*(?:{TAX_WORK})).*부가(?:가치)?세",
    "withholding_tax": r"근로소득세|급여원천세|원천세",
    "other_tax": rf"세무서|국세청|국세납부|지방세납부|^(?!.*(?:{TAX_WORK})).*법인(?:세|지방소득세|지방세)",
    "wage": r"월급|(?<!비)급여(?:이체|지급|$)|임금지급",
    "bank_fee": r"이체수수료|송금수수료",
}
_RECEIPTS = {"interest_income": r"예금이자|결산이자|이자입금|이자수익|^이자$",
             "tax_refund": r"세금환급|국세환급|부가(?:가치)?세.*환급|국세청|세무서"}


def _one(row: Row, prior: list[Row], bills: list[Row]) -> Proposal:
    party = trade_name(row.get("counterparty"))
    memo = normalized_id(row.get("memo") or row.get("business_purpose"))
    bank = normalized_id(row.get("bank_type"))
    printed = normalized_id(row.get("memo"))  # A purpose somebody typed may mention a tax or a fee in passing.
    text = "|".join((party, bank, memo))
    payment = row["direction"] == "payment"
    result = Proposal(id=row["id"], value="unknown", kind=None, decision="ask",
                            reason="거래 용도를 알려 주세요.", basis=[row["id"]], candidates=[])
    links = [a for a in row.get("allocations", []) if not a.get("released_by")]
    if links:
        result["basis"].extend(a["id"] for a in links)
        result["basis"].extend(a["invoice_id"] for a in links)
        result.update(value="invoice_settlement", decision="decided", reason="직접 연결한 계산서가 있어요.")
        return result

    shown = trade_name(row.get("merchant_name"))  # The payee as the bank printed it; the ledger may title the row otherwise.
    card = is_check_card(row, dict(names=[shown]))
    if card and not payment:
        result.update(value="card_refund", decision="decided", reason="체크카드로 산 것을 취소해 돌아온 돈이에요.")
        return result
    if card:
        result["value"] = "debit_card"
    owner = row.get("related_party") or re.search("대표|가수금|가지급금", text)
    sensitive = "|".join((text, normalized_id(row.get("merchant_name")),
                          normalized_id(row.get("merchant_industry") or row.get("industry"))))
    if owner or row.get("is_individual") or re.search(
            "현금인출|현금출금|ATM출금|개인송금", sensitive) or private(sensitive):
        if owner and not card:
            result["value"] = "owner_related"
        result["reason"] = "누구를 위해 쓴 돈인지 직접 확인해 주세요."
        return result
    rules = _PAYMENTS if payment else _RECEIPTS
    signals = [code for code, pattern in rules.items()
               if bank == code.upper() or any(re.search(pattern, s) for s in (bank, printed, party, shown))]
    if "other_tax" in signals and ("vat" in signals or "withholding_tax" in signals):
        signals.remove("other_tax")
    if "bank_fee" in signals and row["gross"] > FEE_LIMIT:
        signals.remove("bank_fee")  # The memo of a large transfer may mention its fee.
    if len(signals) > 1 and not card:
        result.update(candidates=signals, reason="통장에 서로 다른 용도가 표시돼 있어요.")
        return result
    direct = signals[0] if signals else None
    person = re.fullmatch(r"[김이박최정강조윤장임한오서신권황안송전고문손유홍남양배백허심노하곽성차주우구민진지][가-힣]{1,2}", party)
    if person and not kind_of(party, None) and not re.search("세무서|국세청|^이자$|^월급$", party):
        if direct and not card:
            result["value"] = direct
            # Whoever sent it wrote the wage memo on the transfer itself.
            if direct == "wage" and re.search(_PAYMENTS["wage"], printed):
                result.update(decision="decided", reason="보낼 때 통장 메모에 급여라고 적었어요.")
                return result
        if not row.get("partner_bill"):
            result["reason"] = "개인과 오간 돈인지 확인해 주세요."
            return result
    if card:
        result["kind"] = kind_of(row.get("merchant_name"), row.get("merchant_industry") or
                                 row.get("industry"), fallback=party)
        if result["kind"]:
            result.update(decision="decided", reason="체크카드 가맹점의 업종이나 이름으로 추정했어요.")
        else:
            result["reason"] = "체크카드로 무엇을 샀는지 알려 주세요."
        return result
    if direct:
        result.update(value=direct, decision="decided",
                      reason=f"통장 표시에서 ‘{choices(row['direction'])[direct]}’로 확인했어요.")
        return result

    earlier = [t for t in prior if t["id"] != row["id"] and t["event_date"] <= row["event_date"]]
    if earlier:
        result["basis"].extend(t["id"] for t in earlier)
        answers = {(a["value"], a.get("kind")) for t in earlier if (a := t.get("bank_nature"))}
        if len(answers) != 1:
            result.update(reason="같은 거래에 앞서 주신 답이 달라요.",
                          candidates=sorted({value for value, _ in answers}))
            return result
        value, kind = answers.pop()
        if value in choices(row["direction"]):
            result["value"] = value
            if value not in ("unknown", "owner_related"):
                result.update(decision="decided", kind=kind if kind in EXPENSE_ACCOUNTS else None,
                              reason="같은 상대와 같은 내용의 거래에 주신 답이에요.")
        return result

    if row.get("partner"):
        result["basis"].extend(row["partner"])
        result.update(value="invoice_settlement", decision="decided", reason="계산서를 주고받는 거래처와 오간 돈이에요.")
        return result
    amounts = {row["gross"] - row.get("bank_fee", 0)}
    if payment and "bank_fee" not in row:
        amounts.add(row["gross"] - WIRE_FEE)
    hits = [b for b in bills if b.get("open_amount", b["gross"]) in amounts]
    result["basis"].extend(b["id"] for b in hits)
    result["candidates"] = [b["id"] for b in hits]
    if len(hits) == 1:
        result.update(value="invoice_settlement", decision="decided",
                      reason="거래처와 이체 수수료를 제외한 금액이 계산서 잔액과 맞아요.")
    elif hits:
        result["reason"] = "금액이 맞는 계산서가 여러 장이에요."
    return result


def enrich(rows: list[Row], invoices: list[Row], identities: dict[str, dict], card_uses: list[dict]) -> list[Row]:
    """Add what the original documents say: the kind of transfer, the printed payee and memo, the shop's industry, the partner."""
    from .card_uses import debit_links, industries
    from .parties import Directory
    books = {side: Directory(invoices, identities) for side in ("sale", "purchase")}
    bills = defaultdict(list)
    for bill in (b for b in invoices if b.get("currency", "KRW") == "KRW"):
        key = books[bill["direction"]].add(bill["counterparty"], identities.get(bill["id"]))
        bills[bill["direction"], key].append(bill)
    printed = lambda t: identities.get(t["id"], {}).get("names", [])
    shown = [dict(t, counterparty=(printed(t) or [t["counterparty"]])[0], kind="bank", bank_nature={"value": "debit_card"})
             for t in rows if t["direction"] == "payment" and is_check_card(t, identities.get(t["id"], {}))]
    until = date.fromisoformat(max((t["event_date"] for t in rows), default="1970-01-01"))
    by_row, by_shop = industries(card_uses, debit_links(card_uses, shown, until))
    done = []
    for t in rows:
        who, names = identities.get(t["id"], {}), printed(t)
        side = "sale" if t["direction"] == "receipt" else "purchase"
        keys = books[side].find(t["counterparty"], who)
        wanted = {t["gross"], t["gross"] - WIRE_FEE}
        fits = [k for k in keys if any(b["gross"] in wanted for b in bills[side, k])]
        named = bool(books[side].named(t["counterparty"], who))
        partner = bills[side, keys[0]] if len(keys) == 1 and named else bills[side, fits[0]] if len(fits) == 1 else []
        shop = names[0] if names else None
        done.append(dict(t, bank_type=who.get("transfer") or None, merchant_name=shop, collected=who.get("label"), memo=" ".join(names[1:]) or t.get("memo"),
                         merchant_industry=by_row.get(t["id"]) or by_shop.get(trade_name(shop)),
                         partner=[b["id"] for b in partner[:5]], partner_bill=bool(fits)))
    return done


def propose(history: list[Row], rows: list[Row], invoices: list[Row]) -> list[Proposal]:
    """One company per call. Invoices may carry an open_amount; banks may carry allocations."""
    learned = defaultdict(list)
    for t in history:
        if (t.get("kind", "bank") == "bank" and t.get("state") != "CANCELLED" and t.get("currency", "KRW") == "KRW"
                and (t.get("bank_nature") or {}).get("origin") in ("owner", "preparer")):
            learned[group_key(t, trade=True)].append(t)
    opened = defaultdict(list)
    for bill in (b for b in invoices if b.get("currency", "KRW") == "KRW"):
        amount = bill.get("open_amount", bill["gross"])
        name = trade_name(bill["counterparty"])
        if (amount > 0 and bill["gross"] > 0 and name and name != "표시없음"
                and bill.get("state") not in ("CANCELLED", "PAID", "SETTLED")):
            opened[name, bill["direction"]].append(bill)
    done = [dict(id=t["id"], value="unknown", kind=None, decision="ask", reason="원화가 아닌 거래예요.", basis=[t["id"]], candidates=[]) if t.get("currency", "KRW") != "KRW" else
            _one(t, learned[group_key(t, trade=True)], opened[trade_name(t["counterparty"]),
                 "purchase" if t["direction"] == "payment" else "sale"]) for t in rows]
    for t, p in zip(rows, done, strict=True):
        hint = _COLLECTED[t["direction"]].get(t.get("collected") or "")
        if p["decision"] == "ask" and p["value"] == "unknown" and hint and t.get("currency", "KRW") == "KRW":
            p.update(value=hint, reason=p["reason"] + " 자료를 가져온 곳에는 이 용도로 적혀 있어요.")
    return done


def plan(service, c, company: str) -> list[tuple[Proposal, int]]:
    """Read eligible rows, active allocations and unpaid balances in one snapshot."""
    allocations = service.allocations(c, company)
    links = defaultdict(list)
    for link in allocations:
        links[link["bank_id"]].append(link)
    booked = service.booked(c, company)
    journals = service.db.list(c, company, "journal")
    undone = reversed_entries(journals)
    withdrawn = {j.get("transaction_id") for j in journals if j["id"] in undone} - booked
    history, rows, invoices = [], [], []
    for t in map(stated, service.db.list(c, company, "transaction")):
        if t["currency"] != "KRW":
            continue
        ident = t["id"]
        if t["kind"] == "invoice" and ident not in withdrawn:
            balance = t["gross"] - service.invoice_settled(c, company, ident, allocations)
            invoices.append(dict(t, open_amount=balance))
        elif t["kind"] == "bank":
            if t.get("bank_nature"):
                history.append(t)
            elif ident not in booked:
                try:
                    service._locked(c, company, t["event_date"])
                except DomainError as error:
                    if error.code in ("PERIOD_LOCKED", "BEFORE_OPENING_DATE"):
                        continue
                    raise
                rows.append(dict(t, allocations=links[ident]))
    identities = {i["transaction_id"]: i for i in service.db.list(c, company, "row_identity")}
    ready = enrich(rows, invoices, identities, service.db.list(c, company, "card_use"))
    return [(p, t["revision"]) for p, t in zip(propose(history, ready, invoices), rows, strict=True)]


def save(service, c, actor, company: str, chosen: list[tuple[Proposal, int]]) -> None:
    """Store decided labels only. The caller holds the transaction and the backup."""
    for p, revision in chosen:
        tx, _ = editable_bank(service, c, actor, company, p["id"])
        if (stated(tx).get("bank_nature") or {}).get("origin", "automatic") != "automatic":
            raise DomainError("ANSWERED_BY_PERSON", "사람이 정한 용도는 자동으로 바꾸지 않습니다.")
        fact = dict(value=p["value"], kind=p["kind"], origin="automatic", answered_by=actor.id,
                    answered_at=now(), reason=p["reason"], basis=p["basis"])
        service.db.replace(c, company, "transaction", p["id"], dict(tx, bank_nature=fact), revision)
        service._supersede(c, company, p["id"])
        service.db.audit(c, company, actor.id, "transaction.nature_answered", p["id"], {**fact})


def evaluate(rows: list[Row], cut_date: date) -> dict[str, Decimal | list[str] | str | None]:
    """Freeze training at the cutoff; score nature and any owner-specified kind."""
    cutoff = cut_date.isoformat()
    active = [t for t in rows if t.get("state") != "CANCELLED" and t.get("kind", "bank") == "bank"]
    history = [t for t in active if t["event_date"] < cutoff
               and ((t.get("bank_nature") or {}).get("answered_at") or "")[:10] < cutoff]
    test = [t for t in active if t["event_date"] >= cutoff
            and (t.get("bank_nature") or {}).get("origin") == "owner"]
    masked = [t.copy() for t in test]
    for row in masked:
        row.pop("bank_nature", None)
        row.pop("allocations", None)
    guesses = propose(history, masked, [])
    decided, correct = [], []
    for t, p in zip(test, guesses, strict=True):
        if p["decision"] == "decided":
            decided.append(t["id"])
            answer = t.get("bank_nature", {})
            if answer["value"] == p["value"] and (not answer.get("kind") or answer["kind"] == p["kind"]):
                correct.append(t["id"])
    return dict(coverage=Decimal(len(decided)) / len(test) if test else None,
                precision=Decimal(len(correct)) / len(decided) if decided else None,
                basis=[t["id"] for t in test], decided=decided, correct=correct,
                reason=None if decided else "평가할 자동 결정이 없어요." if test else "대표 답변이 없어요.")
