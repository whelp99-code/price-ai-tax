"""Immutable card observations and provisional reconciliation, never journals."""
import re
from collections import Counter, defaultdict
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from itertools import combinations
from typing import NotRequired, TypedDict

from .auth import Actor
from .bank_entries import korean_time, trade_name, without_card_numbers
from .db import DomainError, digest, payload
from .merchant_kinds import kind_of
from .service import Service, WRITERS

STATEMENT_DAYS = 14
MIDDLE = 30            # So the month it covers has its middle about a month before the payment.
_MONEY = ("supplyAmount", "taxAmount", "serviceAmount", "totalAmount")
_TEXT = ("usedDate", "cardCompany", "cardNumber", "memberStoreName",
         "memberStoreRegNumber", "businessTypes", "businessItems", "deductionStatus", "note")


_FIXED = ("usedDate", "cardCompany", "cardNumber", "memberStoreName", "memberStoreRegNumber", *_MONEY)


class Purchase(TypedDict):
    id: str
    usedDate: str
    cardCompany: str
    cardNumber: NotRequired[str]
    memberStoreName: str | None
    businessTypes: str | None
    businessItems: str | None
    deductionStatus: str | None
    totalAmount: int


class Bank(TypedDict):
    id: str
    kind: str
    direction: str
    gross: int
    event_date: str
    counterparty: str
    memo: str
    state: str
    bank_nature: dict[str, str]


Figure = dict[str, str | int | list[str] | None]
Input = dict[str, str | int | None]




def _whole(item: Input, key: str) -> int:
    """Collected amounts arrive as numbers or text; anything but whole won is refused, never cut."""
    value = item.get(key)
    try:
        amount = Decimal(0) if value is None or value == "" else Decimal(str(value))
    except InvalidOperation as exc:
        raise DomainError("CARD_FORMAT", "카드 금액을 읽지 못했습니다.") from exc
    if isinstance(value, bool) or not amount.is_finite() or amount != int(amount):
        raise DomainError("CARD_FORMAT", "카드 금액은 정수 원화여야 합니다.")
    return int(amount)


def _hide_numbers(row: Input) -> Input:
    """A whole card number is never kept, wherever the export put it."""
    digits = re.sub(r"\D", "", str(row["cardNumber"] or ""))
    if len(digits) > 12:
        row["cardNumber"] = f"{digits[:6]}{'*' * (len(digits) - 10)}{digits[-4:]}"
    for key in _TEXT:
        if key not in ("cardNumber", "usedDate") and isinstance(row[key], str):
            row[key] = without_card_numbers(row[key])
    return row


def from_hometax(item: Input) -> Input:
    """The collected Hometax list names its fields differently and carries the whole card number, which is dropped."""
    if "cardNoDisplay" not in item:
        return item
    return dict({k: item.get(k) for k in _TEXT}, cardNumber=item["cardNoDisplay"], memberStoreRegNumber=item.get("memberStoreCorpNo"),
                supplyAmount=item.get("supplyValue"), taxAmount=item.get("taxAmount"), serviceAmount=item.get("tip"),
                totalAmount=item.get("totalAmount"))


def _visible_end(number: object) -> str:
    """The last digits every mask leaves visible; how many stars stand before them differs between exports."""
    return re.sub(r"\D", "", str(number))[-3:]


def from_approval(item: Input) -> Input:
    """A card company approval. It shows foreign and recent use before, or without, a Hometax record."""
    partly = item.get("cancelType") not in ("NONE", "FULL_CANCEL", None, "")
    if item.get("usedKrwAmount") in (None, "") or partly and item.get("canceledKrwAmount") in (None, ""):
        raise DomainError("CARD_FORMAT", "카드 승인 금액이 비어 있습니다.")  # Unknown is not zero.
    amount = 0 if item.get("cancelType") == "FULL_CANCEL" else _whole(item, "usedKrwAmount") - _whole(item, "canceledKrwAmount")
    return dict(source=f"approval|{_visible_end(item['cardNo'])}|{item['approvalNo']}|{korean_time(str(item['usedAt']))[:10]}|{issuer_name(item.get('cardCompany'))}", usedDate=korean_time(str(item["usedAt"]))[:10], cardCompany=item.get("cardCompany") or "카드사 미상", cardNumber=item["cardNo"],
                memberStoreName=item.get("memberStoreName"), memberStoreRegNumber=item.get("memberStoreCorpNo") or None,
                businessTypes=item.get("memberStoreType"), businessItems=None, supplyAmount=amount, taxAmount=0, serviceAmount=0,
                totalAmount=amount, approved=_whole(item, "usedKrwAmount"), deductionStatus=None, note=f"approval:{item['approvalNo']}")


def from_cash_receipt(item: Input) -> Input:
    """Its payment is already a bank row, so only the tax it carries is used."""
    if any(item.get(k) in (None, "") for k in ("totalAmount", "supplyAmount", "vatAmount")):
        raise DomainError("CARD_FORMAT", "현금영수증 금액이 비어 있습니다.")
    refund = -1 if item.get("transactionType") not in ("APPROVE", None) else 1
    whole = lambda k: refund * abs(_whole(item, k))
    return dict(source=f"cash|{item['id']}", usedDate=korean_time(str(item["usedDateTime"]))[:10], cardCompany="현금영수증", cardNumber="*", memberStoreName=item.get("supplierCompanyName"),
                memberStoreRegNumber=item.get("supplierBusinessRegNo"), businessTypes=None, businessItems=None,
                supplyAmount=whole("supplyAmount"), taxAmount=whole("vatAmount"), serviceAmount=whole("tipAmount"), totalAmount=whole("totalAmount"),
                deductionStatus="DEDUCTIBLE" if item.get("deductType") == "DEDUCT" else str(item.get("deductType")), note=f"cash:{item['id']}")


def is_cash(use: Purchase) -> bool:
    return use.get("source") == "cash"


_LATIN = {"bc": "비씨", "kb": "국민", "nh": "농협", "ibk": "기업"}


def issuer_name(name: str | None) -> str:
    """One spelling for one issuer: 'KB국민카드' is 국민카드 and 'BC카드' is 비씨카드. Another Korean word in front is another issuer."""
    shown = re.sub(r"^(?:신용카드|자동이체|카드대금)(?=.+카드$)", "", trade_name(name).lower())
    latin, rest = re.match(r"([a-z]*)(.*)", shown, re.S).groups()
    return _LATIN.get(latin, latin) + rest if rest in ("", "카드") else rest


def _names(issuer: str, text: str) -> bool:
    """Whether a bank's text names this issuer as a word of its own; 'the new A card' is not the A card."""
    return bool(issuer) and re.search(rf"(?:^|[^가-힣]|신용카드|자동이체|카드대금|은행|출금|결제){re.escape(issuer)}", text) is not None


def same_issuer(a: str | None, b: str | None) -> bool:
    x, y = issuer_name(a), issuer_name(b)
    if x == y or x.endswith("카드") and y.endswith("카드"):
        return x == y
    return _names(x, y) or _names(y, x)  # A bank's text may say more than the name, or less.


def one_spelling(uses: list[Purchase]) -> list[Purchase]:
    """Every purchase under the first spelling of its issuer, or one issuer would be two."""
    first: dict[str, str] = {}
    for name in sorted({u["cardCompany"] for u in uses if u.get("cardCompany")}):
        first.setdefault(issuer_name(name), name)
    return [dict(u, cardCompany=first[issuer_name(u["cardCompany"])]) if u.get("cardCompany") else u for u in uses]


def is_check_card(t: dict, who: dict) -> bool:
    """The bank printed a check card on this row: a purchase, or on a receipt its refund. Cash back is neither."""
    kind = str(who.get("transfer") or t.get("bank_type") or "").strip().upper()
    printed = re.sub(r"\s", "", "|".join(str(x) for x in (t.get("counterparty"), t.get("memo"), *(who.get("names") or [])) if x))
    if t["direction"] == "receipt" and re.search("캐[시쉬]백|적립|포인트|이벤트(?:당첨|지급|혜택)", printed):
        return False
    return kind == "DEBIT_CARD" or kind.startswith("체크") or bool(re.search("체크카드|체크승인|직불카드", printed))


def paid_invoices(uses: list[Purchase], transactions: list[dict], identities: dict[str, dict], bills: list[dict]) -> dict[str, dict]:
    """Of the bills no bank money pays, those a card paid: invoice id to the check-card debit or the slip that did.

    The shop must be the one that issued the invoice and the amount the same. The nearest day goes first. An invoice may
    be issued until the tenth of the next month, so up to 45 days apart still pair. One purchase pays one invoice, however
    many records tell of it, and a refunded one pays none.
    """
    near = lambda a, b: abs((date.fromisoformat(a) - date.fromisoformat(b)).days)
    who = lambda t: identities.get(t["id"], {})
    names = lambda t: {trade_name(n) for n in (who(t).get("party"), t["counterparty"], *(who(t).get("names") or [])) if n and trade_name(n)}
    nature = lambda t: (t.get("bank_nature") or {}).get("value")
    by_card = lambda t: t["direction"] == "payment" and (nature(t) == "debit_card" or is_check_card(t, who(t)) and nature(t) in (None, "unknown"))
    if not bills:
        return {}
    banks = [dict(t, bank_nature=dict(value="debit_card")) if by_card(t) else t for t in transactions if t["kind"] == "bank" and t.get("state") != "CANCELLED"]
    last = max([t["event_date"] for t in transactions] + [u["usedDate"] for u in uses])
    known, _, links, reverse, _ = _matches(uses, banks, date.fromisoformat(last))
    own, linked = _check_cards(known, links), set(links.values())
    shop = lambda u: {trade_name(u.get("memberStoreName") or "")} - {""}
    undone: set[str] = set()
    for back in (u for u in known.values() if u["totalAmount"] < 0):
        same = [u for u in known.values() if u["id"] not in undone and u["totalAmount"] == -back["totalAmount"] and u["usedDate"] <= back["usedDate"] and _one_card(u, back)
                and (u.get("memberStoreRegNumber") == back.get("memberStoreRegNumber") if u.get("memberStoreRegNumber") and back.get("memberStoreRegNumber") else shop(u) & shop(back))]
        undone.update(u["id"] for u in sorted(same, key=lambda u: (u["usedDate"], u["id"]))[-1:])
    debits = [t for t in banks if nature(t) == "debit_card" and t["direction"] == "payment"]
    for back in (t for t in banks if nature(t) == "card_refund" and t["direction"] == "receipt"):
        same = [t for t in debits if t["id"] not in undone and t["gross"] == back["gross"] and t["event_date"] <= back["event_date"] and names(t) & names(back)]
        undone.update(t["id"] for t in sorted(same, key=lambda t: (t["event_date"], t["id"]))[-1:])
    ways = []
    for t in debits:
        slip = known.get(links.get(t["id"], ""))
        ways.append(dict(ids=[t["id"], *([slip["id"]] if slip else [])], date=t["event_date"], gross=t["gross"], number=slip and slip.get("memberStoreRegNumber"), names=names(t) | (shop(slip) if slip else set())))
    ways += [dict(ids=[u["id"]], date=u["usedDate"], gross=u["totalAmount"], number=u.get("memberStoreRegNumber"), names=shop(u)) for u in known.values()
             if u["totalAmount"] > 0 and u["id"] not in linked and u["id"] not in reverse and _card(u) not in own]  # Those are told by the bank.
    ways = [w for w in ways if not undone & set(w["ids"])]
    found: dict[str, dict] = {}
    for reach in (7, 45):
        for t in sorted((t for t in bills if t["id"] not in found), key=lambda t: (t["event_date"], t["id"])):
            number = who(t).get("party_id")
            fits = [w for w in ways if w["gross"] == t["gross"] and near(w["date"], t["event_date"]) <= reach
                    and (number == w["number"] if number and w["number"] else bool(names(t) & w["names"]))]
            if fits:
                way = min(fits, key=lambda w: (near(w["date"], t["event_date"]), w["date"], w["ids"]))
                ways.remove(way)
                found[t["id"]] = dict(id=way["ids"][0], date=way["date"], ids=way["ids"])
    return found


def _card(use: Purchase) -> tuple[str, str] | None:
    """One card: its issuer and the digits its mask leaves visible. Two issuers may share the last four."""
    number = _visible_end(use.get("cardNumber") or "")
    return (issuer_name(use.get("cardCompany")), number + use.get("apart", "")) if number else None


def _one_card(a: Purchase, b: Purchase) -> bool:
    """The masks agree, and so do the issuers where both are named."""
    same, (x, y) = _same_card(a.get("cardNumber"), b.get("cardNumber")), (issuer_name(u.get("cardCompany")) for u in (a, b))
    return same is not False and (x == y or trade_name("카드사 미상") in (x, y))


def _same_card(a: str | None, b: str | None) -> bool | None:
    """Compare the digits both masks leave visible; None when they show too little to tell."""
    ends = [(re.match(r"\d*", t := re.sub(r"[\s-]", "", n or ""))[0], re.search(r"\d*$", t)[0]) for n in (a, b)]
    first, last = (min(len(x[i]) for x in ends) for i in (0, 1))
    agree = ends[0][0][:first] == ends[1][0][:first] and ends[0][1][len(ends[0][1]) - last:] == ends[1][1][len(ends[1][1]) - last:]
    return agree if first > 3 and last > 2 else None if agree else False


def repeats(card_uses: list[Purchase]) -> tuple[list[Purchase], list[tuple[str, list[str]]]]:
    """Drop each approval that Hometax records of the same shop and card already show.

    The purchase is looked for by its first amount within a week, uncancelled approvals first, for those are surely
    filed. A cancellation may come back in several credits: sets that add up exactly go first, for every approval,
    before any partial one. What Hometax does not show of an approval stays, so the sum is right at every stage.
    The second result names, by the approval's day, the records that took its place.
    """
    approvals = [u for u in card_uses if u.get("source") == "approval"]
    if not approvals:
        return card_uses, []
    known = [u for u in card_uses if u.get("source") != "approval"]
    shops, taken = defaultdict(list), set()
    for u in known:
        shops[u.get("memberStoreRegNumber")].append(u)

    def near(a: Purchase, days: int, fits: Callable[[int], bool]) -> list[Purchase]:
        day, shop = date.fromisoformat(a["usedDate"]), a.get("memberStoreRegNumber")
        away = lambda u: abs((date.fromisoformat(u["usedDate"]) - day).days)
        return sorted((u for u in shops[shop] if shop and u["id"] not in taken and fits(u["totalAmount"]) and away(u) <= days
                       and _one_card(u, a)), key=lambda u: (away(u), u["usedDate"], u["id"]))
    first = {a["id"]: a.get("approved") or a["totalAmount"] for a in approvals}
    left = {a["id"]: a["totalAmount"] - first[a["id"]] for a in approvals}  # Cancelled, and not yet seen as a credit.
    order = sorted(approvals, key=lambda a: (left[a["id"]] != 0, a["usedDate"], a["id"]))
    seen: dict[str, list[str]] = {a["id"]: [] for a in approvals}
    filed = set()
    for a in order:
        if first[a["id"]] and (same := near(a, 7, lambda n: n == first[a["id"]])):
            filed.add(a["id"])
            taken.add(same[0]["id"])
            seen[a["id"]].append(same[0]["id"])
    for a in order:
        wanted = left[a["id"]]
        pool = near(a, 90, lambda n: wanted <= n < 0) if wanted else []
        chosen = next((some for size in range(1, min(len(pool), 6) + 1) for some in combinations(pool[:12], size)
                       if sum(u["totalAmount"] for u in some) == wanted), ())
        for u in chosen:
            taken.add(u["id"])
            seen[a["id"]].append(u["id"])
            left[a["id"]] -= u["totalAmount"]
    # Credits still to be completed are shared out, whichever approval each belongs to, so that the sum is right.
    spare: dict[str, int] = {}
    for a in order:
        for u in sorted(near(a, 90, lambda n: n < 0) if left[a["id"]] else [], key=lambda u: (u["totalAmount"], u["id"])):
            if u["id"] not in spare:
                open_ = sum(left[b["id"]] for b in order if left[b["id"]] and any(c is u for c in near(b, 90, lambda n: n < 0)))
                spare[u["id"]] = u["totalAmount"] if u["totalAmount"] >= open_ else 0  # A larger credit is for something else.
            if part := max(left[a["id"]], spare[u["id"]]):
                seen[a["id"]].append(u["id"])
                left[a["id"]] -= part
                spare[u["id"]] -= part
    kept, read = [], []
    for a in sorted(approvals, key=lambda u: (u["usedDate"], u["id"])):
        ident = a["id"]
        if seen[ident]:
            read.append((a["usedDate"], [ident, *seen[ident]]))
        rest = left[ident] + (0 if ident in filed else first[ident])
        if ident in filed and not rest:
            continue
        issuer = a["cardCompany"] if a["cardCompany"] != "카드사 미상" else next((u["cardCompany"] for u in known if _same_card(u.get("cardNumber"), a.get("cardNumber"))), a["cardCompany"])
        kept.append(Purchase(**{**a, "totalAmount": rest, "supplyAmount": rest, "shown_by": seen[ident], "cardCompany": issuer}))
    return known + kept, read


def without_repeats(card_uses: list[Purchase]) -> list[Purchase]:
    return repeats(card_uses)[0]


def purchases(items: list[Input]) -> list[Input]:
    """Assign one stable identity per occurrence within a complete export."""
    if not isinstance(items, list):
        raise DomainError("CARD_FORMAT", "카드 사용 목록이 필요합니다.")
    # An approval in another currency carries its won amount; nothing else does.
    all_approved = bool(items) and all(isinstance(x, dict) and "approvalNo" in x for x in items)
    if foreign := next((i for i, x in enumerate(items, 1) if isinstance(x, dict) and not all_approved and x.get("currency") not in (None, "", "KRW")), None):
        raise DomainError("CARD_FORMAT", f"{foreign}행은 원화 금액이 아닙니다.")
    if items and all(isinstance(x, dict) and "approvalNo" in x for x in items):
        items = [from_approval(x) for x in items]
    elif items and all(isinstance(x, dict) and "usedDateTime" in x for x in items):
        items = [from_cash_receipt(x) for x in items]
    else:  # Only the two converters above may name an original; anything else in that field is not ours.
        items = [{k: v for k, v in x.items() if k != "source"} if isinstance(x, dict) else x for x in items]
    seen: Counter[str] = Counter()
    rows = []
    for i, item in enumerate(map(from_hometax, items) if all(isinstance(x, dict) for x in items) else items, 1):
        if (not isinstance(item, dict) or any(type(item.get(k)) is not int for k in _MONEY)
                or any(k not in item or not isinstance(item[k], (str, type(None))) for k in _TEXT)
                or not str(item["cardCompany"] or "").strip()
                or not re.search(r"[*xX●•]", str(item["cardNumber"] or ""))):
            raise DomainError("CARD_FORMAT", f"{i}행 카드 정보 또는 원화 금액 오류")
        row = _hide_numbers({k: item[k] for k in (*_TEXT, *_MONEY)})
        try:
            row["usedDate"] = date.fromisoformat(str(row["usedDate"] or "")).isoformat()
        except ValueError as exc:
            raise DomainError("CARD_DATE", f"{i}행 사용일 오류") from exc
        # An original with its own number is one record that may change; without one, equal lines are counted.
        # The tax office may decide on deduction later, so that and the notes do not make a new purchase.
        key = digest(dict(source=item["source"])) if item.get("source") else digest({k: _visible_end(row[k]) if k == "cardNumber" else issuer_name(row[k]) if k == "cardCompany" else row[k] for k in _FIXED})
        seen[key] += 1
        if item.get("source"):
            row["source"] = str(item["source"]).split("|")[0]
            if "approved" in item:
                row["approved"] = item["approved"]
            if seen[key] > 1:
                raise DomainError("CARD_FORMAT", f"{i}행 승인번호가 겹칩니다.")
        rows.append(dict(row, occurrence=seen[key], id=f"card_use_{key}_{seen[key]}"))
    return rows


def load_card_uses(svc: Service, actor: Actor, company: str) -> list[Purchase]:
    with svc.db.connect() as c:
        svc.auth.guard(c, actor, company)
        return [Purchase(**row) for row in svc.db.list(c, company, "card_use")]


def news(rows: list[Input], existing: dict[str, Input]) -> list[Input]:
    """The rows an import would write: new purchases, and known ones the export has changed since."""
    chosen = []
    for row in rows:
        old = existing.get(str(row["id"]))
        if old and "approved" in row:
            row = dict(row, approved=max(row["approved"], old.get("approved") or 0))  # The first amount is how the tax office lists it.
        if old is None:
            chosen.append(row)  # A cancelled approval is kept at zero, or an older export would bring it back.
        # A cancellation only takes away. A larger amount comes from an older export.
        elif old != payload(row) and not (row.get("source") == "approval" and abs(row["totalAmount"]) >= abs(old["totalAmount"])):
            chosen.append(row)
    return chosen


def import_card_uses(svc: Service, actor: Actor, company: str, items: list[Input]) -> dict[str, int]:
    rows = purchases(items)
    with svc.db.transaction() as c:
        svc.auth.guard(c, actor, company, WRITERS)
        existing = {r["id"]: r for r in svc.db.list(c, company, "card_use")}
        created = updated = 0
        for row in news(rows, {ident: payload(old) for ident, old in existing.items()}):
            ident = str(row["id"])
            if ident in existing:
                revision = existing[ident]["revision"]
                svc.db.replace(c, company, "card_use", ident, row, revision)
                svc.db.audit(c, company, actor.id, "card_use.updated", ident, {"revision": revision + 1})
                updated += 1
                continue
            svc.db.create(c, company, "card_use", row, ident)
            svc.db.audit(c, company, actor.id, "card_use.created", ident, {"revision": 1})
            created += 1
    return {"created": created, "unchanged": len(rows) - created - updated} | ({"updated": updated} if updated else {})


def _amount(bank: Bank) -> int:
    return -bank["gross"] if bank["direction"] == "receipt" else bank["gross"]


def _bank_rows(transactions: list[Bank], as_of: date, *nature: str) -> list[Bank]:
    return [t for t in transactions if t["kind"] == "bank" and t.get("currency", "KRW") == "KRW" and t.get("state") != "CANCELLED"
            and (t.get("bank_nature") or {}).get("value") in nature
            and date.fromisoformat(t["event_date"]) <= as_of]


def _told_apart(uses: dict[str, Purchase]) -> dict[str, Purchase]:
    """Mark cards of one issuer that end alike but whose other visible digits differ, or two cards would be one."""
    masks = defaultdict(set)
    for use in uses.values():
        if number := _card(use):
            masks[number].add(use["cardNumber"])
    apart: dict[tuple, str] = {}
    for number, seen in masks.items():
        cards: list[list[str]] = []
        for mask in sorted(seen, key=lambda m: (-len(re.sub(r"\D", "", m)), m)):
            fits = [c for c in cards if all(_same_card(mask, other) is not False for other in c)]
            if len(fits) == 1:
                fits[0].append(mask)
            else:  # A mask that shows too little to choose between two cards stays one of its own.
                cards.append([mask])
        if len(cards) > 1:
            apart |= {(number, mask): f"#{n}" for n, card in enumerate(cards) for mask in card}
    return {uid: dict(use, apart=mark) if (mark := apart.get((_card(use), use.get("cardNumber")))) else use for uid, use in uses.items()}


def _matches(card_uses: list[Purchase], transactions: list[Bank], as_of: date) -> tuple[
        dict[str, Purchase], list[Bank], dict[str, str], dict[str, list[str]], dict[str, str]]:
    """Purchases, bank rows, pairs, open candidates, and the pairs that the shop's name itself shows."""
    uses = {u["id"]: u for u in without_repeats([u for u in card_uses if date.fromisoformat(u["usedDate"]) <= as_of and u.get("currency", "KRW") == "KRW" and not is_cash(u)])
            if u["totalAmount"]}
    uses = _told_apart(uses)
    banks = _bank_rows(transactions, as_of, "debit_card", "card_refund")
    by_amount = defaultdict(list)
    for uid, use in uses.items():
        by_amount[use["totalAmount"]].append((uid, date.fromisoformat(use["usedDate"]),
                                              trade_name(use["memberStoreName"])))
    candidates = defaultdict(list)
    reverse = defaultdict(list)
    for b in banks:
        day = date.fromisoformat(b["event_date"])
        names = [trade_name(b.get("counterparty")), trade_name(b.get("memo"))]
        for uid, used, merchant in by_amount[_amount(b)]:
            if abs((day - used).days) > 3 or not merchant:
                continue
            if any(n == merchant or (min(len(n), len(merchant)) >= 3 and
                                    (merchant in n or n in merchant)) for n in names):
                candidates[b["id"]].append(uid)
                reverse[uid].append(b["id"])
    links = {bid: ids[0] for bid, ids in candidates.items()
             if len(ids) == 1 and len(reverse[ids[0]]) == 1}
    # A card seen on the bank's own debits is a check card, so the same day and amount is enough for the rest.
    own, direct = _check_cards(uses, links), dict(links)
    taken = set(links.values())
    near, back = defaultdict(list), defaultdict(list)
    for b in banks:
        if b["id"] not in links and b["id"] not in candidates:
            day = date.fromisoformat(b["event_date"])
            for uid, used, _ in by_amount[_amount(b)]:
                if uid not in taken and uid not in reverse and _card(uses[uid]) in own and abs((day - used).days) <= 3:
                    near[b["id"]].append(uid)
                    back[uid].append(b["id"])
    links.update({bid: ids[0] for bid, ids in near.items() if len(ids) == 1 and len(back[ids[0]]) == 1})
    return uses, banks, links, reverse, direct


def _check_card_proof(uses: dict[str, Purchase], links: dict[str, str]) -> dict[str, list[str]]:
    """For each card known to be a check card, the first bank debit and purchase that show it."""
    proof: dict[str, list[str]] = {}
    for bank, uid in sorted(links.items(), key=lambda pair: (uses[pair[1]]["usedDate"], pair)):
        if number := _card(uses[uid]):
            proof.setdefault(number, [bank, uid])
    return proof


def _check_cards(uses: dict[str, Purchase], links: dict[str, str]) -> set[str]:
    return {number for uid in links.values() if (number := _card(uses[uid]))}


def industries(card_uses: list[Purchase], links: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """Registered industry per linked bank row, and per shop this company has used before."""
    text = {u["id"]: f"{u.get('businessTypes') or ''} {u.get('businessItems') or ''}".strip() for u in card_uses}
    shops = {trade_name(u["memberStoreName"]): text[u["id"]] for u in card_uses if u["memberStoreName"] and text[u["id"]]}
    return {bank: text[use] for bank, use in links.items() if text[use]}, shops


def debit_links(card_uses: list[Purchase], transactions: list[Bank], as_of: date) -> dict[str, str]:
    """Only mutually unique bank id -> purchase id pairs."""
    return _matches(card_uses, transactions, as_of)[2]


def expense_rows(card_uses: list[Purchase], transactions: list[Bank], as_of: date, bank_until: str | None = None) -> list[Figure]:
    """Bank wins; expose unresolved candidate purchases without adding their amounts.

    A check-card slip later than the last bank record cannot be in the bank yet, so it counts by itself.
    """
    uses, banks, links, reverse, direct = _matches(card_uses, transactions, as_of)
    linked, own = set(links.values()), _check_cards(uses, links)
    rows = []
    for bank in banks:
        bid = bank["id"]
        use = uses.get(links.get(bid, ""))
        shown = _check_card_proof(uses, direct)[_card(use)] if use and bid not in direct else []
        row: Figure = dict(id=bid, source_ids=[bid, *shown, *([links[bid]] if use else [])],
                         event_date=bank["event_date"], amount=_amount(bank), status="confirmed",
                         kind=(bank["bank_nature"].get("kind") or
                               (_kind(use) if use else kind_of(bank.get("counterparty"), None))),
                         deductionStatus=use.get("deductionStatus") if use else None)
        if "left" in bank:  # What an invoice or a told cost already took is not counted here again.
            row["amount"] = -bank["left"] if bank["direction"] == "receipt" else bank["left"]
            if not bank["left"]:
                row.update(amount=None, status="unknown", reason="계산서나 알려 주신 비용으로 이미 셌습니다.")
        rows.append(row)
    for uid, use in uses.items():
        if uid in linked:
            continue
        row = dict(id=uid, source_ids=[uid, *use.get("shown_by", ())], event_date=use["usedDate"], amount=use["totalAmount"],
                   status="estimated", kind=_kind(use), deductionStatus=use["deductionStatus"])
        if uid in reverse:
            row.update(amount=None, status="unknown", reason="체크카드 중복 후보 확인 필요",
                       source_ids=[uid, *reverse[uid]])
        elif _card(use) in own and bank_until and use["usedDate"] > bank_until:
            row["pending"] = True
        elif _card(use) in own:
            row.update(amount=None, status="unknown", reason="체크카드라서 통장 출금으로 이미 셌습니다.",
                       source_ids=[uid, *_check_card_proof(uses, direct)[_card(use)]])
        rows.append(row)
    return rows


def _kind(row: Purchase) -> str | None:
    industry = f"{row.get('businessTypes') or ''} {row.get('businessItems') or ''}"
    return kind_of(row.get("memberStoreName"), industry)


def summary(card_uses: list[Purchase], transactions: list[Bank], as_of: date, coming: list[tuple[str, int, date, str]] = ()) -> dict[str, Figure]:
    """Net credit purchases against bills, by card company. coming holds bills known but not paid: name, amount, day, id.

    Paid and coming bills stand in one row by their day, so paying a bill changes nothing about what it was for. A bill
    closes about two weeks before its day. What all bills up to one ask beyond the purchases closed by then is unexplained;
    a bill that raises or lowers that sum says so in the middle of the month it covers.
    """
    uses, _, links, reverse, direct = _matches(card_uses, transactions, as_of)
    companies = {u["cardCompany"] for u in uses.values()}
    groups, unsure, bills = defaultdict(list), defaultdict(list), defaultdict(list)
    linked, own = set(links.values()), _check_cards(uses, links)
    for uid, use in uses.items():
        if uid not in linked and _card(use) not in own:
            # Perhaps the same purchase as a bank debit: not proof of what a bill was for.
            (unsure if uid in reverse else groups)[use["cardCompany"]].append(use)

    def company(*texts: str | None) -> str:
        text = " ".join(trade_name(x) for x in texts)
        if exact := [c for c in sorted(companies) if issuer_name(c) and issuer_name(c) == issuer_name(texts[0])]:
            return exact[0]
        matches = [c for c in sorted(companies) if same_issuer(c, texts[0]) or not issuer_name(texts[0]).endswith("카드") and _names(issuer_name(c), text.lower())]
        return matches[0] if len(matches) == 1 else "카드사 미상" if matches else texts[0] or "카드사 미상"

    for b in _bank_rows(transactions, as_of, "card_bill"):
        bills[company(b.get("counterparty") or b.get("memo"), b.get("memo"))].append((date.fromisoformat(b["event_date"]), _amount(b), b["id"], ()))
    paid = {name: list(rows) for name, rows in bills.items()}
    settled: set[str] = set()
    for name, amount, day, ident in sorted(coming, key=lambda c: (c[2], c[3])):
        issuer = next((c for c in paid if issuer_name(c) == issuer_name(name)), None) or next((c for c in paid if same_issuer(c, name)), None) or company(name)
        # A payment around its day is this very bill. It keeps the day it was announced for, or paying a day early
        # would change which purchases it covers.
        near = [row for row in paid.get(issuer, []) if row[2] not in settled and abs((row[0] - day).days) <= 7]
        if near:
            row = min(near, key=lambda r: (abs((r[0] - day).days), r))
            bills[issuer][bills[issuer].index(row)] = (day, row[1], row[2], (ident,))
            settled.add(row[2])
        else:
            bills[issuer].append((day, amount, ident, ()))
    # Approvals that name no issuer belong to the only one there is.
    if len(only := (companies | bills.keys()) - {"카드사 미상"}) == 1:
        groups[min(only)] += groups.pop("카드사 미상", [])
    result, proof = {}, _check_card_proof(uses, direct)
    for name in sorted(companies | bills.keys()):
        set_aside = [x for number in sorted({_card(u) for u in uses.values() if u["cardCompany"] == name and _card(u) in own}) for x in proof[number]]
        bought = sorted((u["usedDate"], u["id"], u["totalAmount"]) for u in groups[name])
        ambiguous = [x for u in unsure[name] for x in (u["id"], *reverse[u["id"]])]
        gaps, reads, asked, gap, ids = [], [], 0, 0, []
        for day, amount, ident, announced in sorted(bills[name]):
            closed = (day - timedelta(STATEMENT_DAYS)).isoformat()
            asked += amount
            ids += [ident, *announced]
            covered = [(uid, cost) for when, uid, cost in bought if when <= closed]
            change = max(0, asked - sum(cost for _, cost in covered)) - gap
            gap += change
            read = dict(id=ident, date=(day - timedelta(MIDDLE)).isoformat(), amount=change, ids=[*ids, *(uid for uid, _ in covered), *set_aside])
            reads.append(read)  # A fully explained bill adds nothing, and these rows are why.
            if change:
                gaps.append(read)
        total, billed = sum(cost for _, _, cost in bought), sum(row[1] for row in paid.get(name, []))
        row: Figure = dict(uses=total, billed=billed, unbilled=max(0, total + gap - billed), purchases=bought, unexplained=gap, gaps=gaps, reads=reads, status="estimated",
                           use_ids=[uid for _, uid, _ in bought], bill_ids=ids, source_ids=list(dict.fromkeys([uid for _, uid, _ in bought] + ids + ambiguous)))
        if ambiguous:
            row.update(status="unknown", reason="체크카드 중복 후보 확인 필요")
        result[name] = row
    return result
