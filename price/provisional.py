"""Read-only calendar-year management statement, not a return or a journal."""
import re
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from typing import Final, TypedDict

from . import balances, card_uses, labels, owner_facts
from .accounts import ACCOUNT_INFO, EXPENSE_ACCOUNTS
from .auth import Actor
from .bank_entries import stated, trade_name
from .clobe_ledger import AMENDED, AMENDMENT
from .calculations import strict_money
from .merchant_kinds import kind_of, nightlife, private
from .parties import Directory
from .service import Service

Row = dict
D = Decimal
# Each schedule gives the lower bound and marginal rate, not a flat rate.
Bands = tuple[tuple[int, Decimal], ...]
Schedule = TypedDict("Schedule", {
    "법인세법 §55": Bands, "지방세법 §103의20": Bands, "법인세법 §25": tuple[int, Bands],
    "법인세법 §13": Decimal, "법인세법 §52, 시행령 §89, 시행규칙 §43": Decimal,
    "조세특례제한법 §7": tuple[Decimal, int], "조세특례제한법 §132": Decimal,
    "부가가치세법 §48·49, 국세기본법 §5": tuple[tuple[int, int], ...],
    "법인세법 §60": tuple[int, int], "지방세법 §103의23": tuple[int, int],
})
LAW: Final[dict[int, Schedule]] = {
    2026: {
        "법인세법 §55": ((0, D(".10")), (200_000_000, D(".20")), (20_000_000_000, D(".22")),
                      (300_000_000_000, D(".25"))),
        "지방세법 §103의20": ((0, D(".01")), (200_000_000, D(".02")), (20_000_000_000, D(".022")),
                          (300_000_000_000, D(".025"))),
        "법인세법 §25": (36_000_000, ((0, D(".003")), (10_000_000_000, D(".002")),
                                   (50_000_000_000, D(".0003")))),
        "법인세법 §13": D("1"),
        "법인세법 §52, 시행령 §89, 시행규칙 §43": D(".046"),
        "조세특례제한법 §7": (D(".10"), 100_000_000),
        "조세특례제한법 §132": D(".07"),
        "부가가치세법 §48·49, 국세기본법 §5": ((4, 25), (7, 25), (10, 25), (1, 25)),
        "법인세법 §60": (3, 31),
        "지방세법 §103의23": (4, 30),
    }
}


def _taken_back(tx: Row, day: str, known_at: str, part: Row | None = None) -> Row:
    """The later invoice that took this one back, whole or in part, which the ledger does not keep as a row."""
    if part:
        return dict(tx, id=f"{tx['id']}:{part['amendment']}", event_date=max(day, tx["event_date"]), reduces=tx["id"], created_at=known_at, **{k: -part[k] for k in ("net", "tax", "gross")})
    return dict(tx, id=tx["id"] + ":cancelled", event_date=max(day, tx["event_date"]), cancels=tx["id"], created_at=known_at, **{k: -tx[k] for k in ("net", "tax", "gross")})


def load(service: Service, actor: Actor, company: str) -> Row:
    """One guarded snapshot, retaining settled facts for historical cuts."""
    with service.db.connect() as c:
        c.execute("BEGIN")
        service.auth.guard(c, actor, company)
        rows = service.db.list
        # Read inside the same snapshot: a number taken later could name rows this snapshot has not seen.
        version = c.execute("SELECT coalesce(max(seq),0) FROM audit WHERE company_id=?", (company,)).fetchone()[0]
        identities = {i["transaction_id"]: i for i in rows(c, company, "row_identity")}
        transactions = [stated(t) for t in rows(c, company, "transaction")]
        # An amendment is read as its own invoice on its own day, and so is the one it took back.
        held = rows(c, company, AMENDMENT)
        notes = {n["transaction_id"]: n["amended_on"] for n in held if "amendment" not in n}
        backs = [_taken_back(t, n["amended_on"], n["created_at"], n if "amendment" in n else None) for n in held
                 for t in transactions if t["id"] == n["transaction_id"] and not ("amendment" in n and t["id"] in notes)]
        for t in rows(c, company, "transaction", include_cancelled=True):
            if t["kind"] == "invoice" and t.get("state") == "CANCELLED" and str(t.get("cancel_reason")).startswith(AMENDED):
                at, end = t.get("cancelled_at") or t["updated_at"], str(t["cancel_reason"])[-10:]
                original = stated({k: v for k, v in t.items() if k not in ("state", "cancel_reason", "cancelled_at", "cancelled_by")})
                transactions.append(original)
                backs.append(_taken_back(original, notes.get(t["id"]) or (end if re.fullmatch(r"\d{4}-\d\d-\d\d", end) else owner_facts.local_day(at)), at))
        identities |= {b["id"]: dict(identities[whole], transaction_id=b["id"]) for b in backs if (whole := b.get("cancels") or b["reduces"]) in identities}
        transactions += backs
        # A pay day for an invoice that was cancelled since moves no money.
        live, every = {t["id"] for t in transactions}, {t["id"] for t in rows(c, company, "transaction", include_cancelled=True)}
        facts = [dict(f, void=True) if f["type"] in owner_facts.PLANS and f.get("link") in every - live else f for f in rows(c, company, owner_facts.KIND)]
        return with_cards(dict(version=version, transactions=transactions, allocations=service.allocations(c, company), identities=identities,
                    card_uses=card_uses.one_spelling(rows(c, company, "card_use")), facts=facts,
                    uploaded=dict(Counter(r["kind"] for r in rows(c, company, "source_record") if r.get("lifecycle") == "CURRENT"))))


def with_cards(books: Row) -> Row:
    """The same books, with the card beside each purchase invoice that it paid.

    The bank and a person's allocations come first: a card can only have paid an invoice that no such money explains.
    """
    # What the bank printed as a check card is one, also before anybody answers what it was for.
    seen = lambda t: (t["kind"] == "bank" and (t.get("bank_nature") or {}).get("value") in (None, "unknown") and card_uses.is_check_card(t, books["identities"].get(t["id"], {})))
    books = dict(books, transactions=[dict(t, bank_nature=dict(value="debit_card" if t["direction"] == "payment" else "card_refund", origin="automatic")) if seen(t) else t for t in books["transactions"]])
    rows = [t for t in books["transactions"] if t.get("currency", "KRW") == "KRW"]
    if not rows or not (books["card_uses"] or any(t["kind"] == "bank" for t in rows)):
        return books
    told = [f for f in books["facts"] if f["type"] == "opening_balance" and f["balance_type"] in ("receivable", "payable") and f.get("state", "ACTIVE") in ("ACTIVE", "SETTLED")]
    latest = {f["balance_type"]: max(o["date"] for o in told if o["balance_type"] == f["balance_type"]) for f in told}
    since = {"sale": latest.get("receivable", ""), "purchase": latest.get("payable", "")}
    last = date.fromisoformat(max(t["event_date"] for t in rows))
    report = _settlements(dict(books, facts=[f for f in told if f["date"] == latest[f["balance_type"]]]), rows, last, since)[0]
    unpaid = {i["id"] for p in report["payable"]["parties"] for i in p["invoices"] if i["open"] == i["total"] > 0 and not i.get("refund")}
    paid = card_uses.paid_invoices(books["card_uses"], rows, books["identities"], [t for t in rows if t["id"] in unpaid and t["kind"] == "invoice"])
    return dict(books, transactions=[dict(t, card=paid[t["id"]]) if t["id"] in paid else t for t in books["transactions"]])


def as_known(books: Row, day: date) -> Row:
    """Won rows up to a day. Rows in another currency are listed apart, never added as won."""
    rows = [t for t in books["transactions"] if t["event_date"] <= day.isoformat()]
    foreign = [t for t in rows if t.get("currency", "KRW") != "KRW" and t.get("state") != "CANCELLED"]
    return dict(books, as_of=day.isoformat(), transactions=[t for t in rows if t.get("currency", "KRW") == "KRW"], foreign=[t["id"] for t in foreign],
                card_uses=[u for u in books["card_uses"] if u["usedDate"] <= day.isoformat() and u.get("currency", "KRW") == "KRW"])


def _progressive(base: int, bands: Bands) -> int:
    total = D(0)
    for threshold, rate in reversed(bands):
        total += max(0, base - threshold) * rate
        base = min(base, threshold)
    return int(total)


def _corporate(result: Row, adjustments: Row, year: int) -> Row:
    if year not in LAW:
        return dict.fromkeys(("base", "national", "local", "reduction", "total", "range")) | dict(
            status="unknown", reason="해당 연도 세율 미확인", assumptions=[], ids=result["ids"])
    law = LAW[year]
    fixed, schedule = law["법인세법 §25"]
    limit = fixed + _progressive(result["revenue"], schedule)
    additions = {"법인세법 §25 업무추진비 초과": max(0, adjustments["entertainment_expense"] - limit),
                 "법인세법 §27 사적 지출": adjustments["private"],
                 "법인세법 §52 인정이자": int(adjustments["days"] * law["법인세법 §52, 시행령 §89, 시행규칙 §43"] / 365)}
    rate, cap = law["조세특례제한법 §7"]

    unproven = adjustments["unproven"]

    def tax(profit: int, more: int = 0) -> Row:
        income = max(0, profit + more + sum(additions.values()))
        loss = min(adjustments["loss"], int(income * law["법인세법 §13"]))
        base = income - loss
        national = _progressive(base, law["법인세법 §55"])
        local = _progressive(base, law["지방세법 §103의20"])
        floor = int(base * law["조세특례제한법 §132"])
        reduction = min(cap, int(national * rate), max(0, national - floor))
        return dict(base=base, loss_used=loss, national=national, minimum=floor, reduction=reduction,
                    local=local, total=national - reduction + local)

    low, high = (tax(result["range"][key]) for key in ("low", "high"))
    likely = tax(result["profit"], unproven)
    additions = additions | {"법인세법 §19·§116 용도와 증빙이 없는 지출": unproven}
    return dict(likely, status="estimated", range=dict(low=low["total"], high=high["total"]),
                ids=result["ids"], add_backs=additions, entertainment_limit=limit,
                due_on=date(year + 1, *law["법인세법 §60"]).isoformat(),
                local_due_on=date(year + 1, *law["지방세법 §103의23"]).isoformat(),
                assumptions=["12월 결산 도소매 소기업, 전액 감면대상, 고용 감소 없음",
                             "기초 이월결손금 전액 유효, 일반 거래 매출 기준",
                             "대표 가지급금 무이자, 당좌대출이자율 가정, 같은 사람이 넣은 돈은 상계",
                             "용도와 증빙이 모두 없는 지출은 비용에서 제외, 범위는 미확인 비용 전액 인정~전액 부인"])


CARDS = ("debit_card", "card_bill", "card_refund")


def _quarter(day: str) -> int:
    return (date.fromisoformat(day).month - 1) // 3


def _quarter_end(year: int, index: int) -> date:
    return date(year + index // 3, (3 * index + 3) % 12 + 1, 1) - timedelta(1)


def _vat(start: date, end: date, banks: list[Row]) -> dict[int, Row]:
    quarters = {}
    for i, (month, day) in enumerate(LAW[2026]["부가가치세법 §48·49, 국세기본법 §5"]):
        due = date(start.year + (month == 1), month, day)
        while due.weekday() >= 5:
            due += timedelta(days=1)
        quarters[i] = dict(label=f"{start.year}Q{i+1}", due_on=due.isoformat(), output=0, input=0,
                           card_input=0, card_tax=0, card_credit=0, settled_less=0, paid=0, payment_ids=[], closed_by=[], ids=[], status="estimated", settled=False,
                           input_status="confirmed", estimated_input=0, estimated_input_ids=[])
    for b in banks:
        if b["direction"] == "payment" and (b.get("bank_nature") or {}).get("value") == "vat":
            paid_for = _quarter(b["event_date"]) - 1  # The quarter that ended last; in January that is last year's fourth.
            year = int(b["event_date"][:4]) - (paid_for < 0)
            q = quarters.get(paid_for % 4) if year == start.year else None
            if q:
                q["payment_ids"].append(b["id"])
                q["closed_by"].append(b["id"])
                q["paid"] += b["gross"] - b.get("bank_fee", 0)
                q["ids"].append(b["id"])
                q.update(status="confirmed", settled=True)
    for i in (1, 3):
        earlier, final = quarters.get(i - 1), quarters.get(i)
        if earlier and final and final["settled"] and not earlier["settled"]:
            earlier.update(status="confirmed", settled=True)
            earlier["ids"].extend(final["ids"])
            earlier["closed_by"] = final["closed_by"]
    # Whether a quarter is closed may be told by a payment for the next one, so the cut to the period comes last.
    return {i: q for i, q in quarters.items() if _quarter(start.isoformat()) <= i <= _quarter(end.isoformat())}


def _vat_left(quarters: dict[int, Row], told_tax: Counter[int], refunds: list[Row]) -> dict[int, tuple[int | None, list[str]]]:
    """Quarters that payments and refunds do not leave as they look: what each got, or None if its refund came, and the refunds.

    The law settles a half-year as one: a preliminary payment counts toward it, and a refund may be of both quarters.
    Less than the bills say still closes it if card tax can explain the gap. If it does not cover both quarters, the
    payment is of its own quarter first, and what exceeds that is of the earlier one.
    """
    found: dict[int, tuple[int | None, list[str]]] = {}
    year, spare = int(quarters[0]["label"][:4]), sorted(refunds, key=lambda r: (r["event_date"], r["id"]))

    def take(after: str, until: str, back: int, slack: int) -> list[Row]:
        got: list[Row] = []
        for r in list(spare) if back > 0 else ():
            if after < r["event_date"] <= until and sum(x["gross"] for x in got) + r["gross"] < back + slack + 10:
                got.append(r)
                spare.remove(r)
        return got

    for a, b in ((0, 1), (2, 3)):
        (ta, ca, da, pa), (tb, cb, db, pb) = ((q["output"] - q["input"], q["card_tax"] + told_tax[i], q["card_credit"], q["paid"]) for i, q in ((a, quarters[a]), (b, quarters[b])))
        middle, end, until = (_quarter_end(year, i).isoformat() for i in (a, b, b + 2))
        early = take(middle, end, da - ta, ca - da)  # Before the half-year is filed only a quarter of more purchases is refunded.
        came = sum(r["gross"] for r in early)
        filed = pb > 0
        pb = min(pb, max(0, ta + tb - pa + came))  # The final payment is what the return says: more than the bills is no claim.
        late = take(end, until, pa + pb - came - ta - tb + da + db, ca + cb - da - db)
        came += sum(r["gross"] for r in late)
        ids = [r["id"] for r in (*early, *late)]
        if not filed and not late:  # Only the first quarter was filed so far.
            if early:
                found[a] = (None if pa - ta + da - came < 10 else pa - came, ids)
            elif pa and ta - pa >= max(10, ca + 1):
                found[a] = (pa, [])
            elif pa and (ahead := pa - ta + da) >= 10:  # Card tax not taken off yet and money beyond the bills go to the second quarter.
                if da:
                    found[a] = (ta - da, [])
                if tb:  # By itself it makes no refund.
                    found[b] = (min(ahead, tb - db) if tb > db else ahead if tb < 0 else 0, [])
            elif not pa and ta < da and tb > db:  # What the first quarter gets back is taken off what the second owes.
                back = min(da - ta, tb - db)
                found[a], found[b] = (-back, []), (back, [])
            continue
        gap = ta + tb - pa - pb + came
        if came:
            back, first = max(0, da + db - gap), max(0, pa - ta + da)
            rest = min(back, max(0, first - came))  # The oldest is refunded first, and what the other quarter owes is taken off.
            found[a] = (None if rest < 10 else ta - da + rest, ids)
            found[b] = (None if back - rest < 10 else tb - db + back - rest, ids)
            continue
        exact = not pa and ta >= 10 and 0 <= tb - pb < 10
        if not exact and gap < max(10, ca + cb + 1):  # The tax office drops what is under ten won.
            continue
        ra, rb = ta - pa, 0 if exact else tb - pb
        ra, rb = (0, rb + ra) if ra < 0 else (ra + rb, 0) if rb < 0 else (ra, rb)
        if ra >= (max(10, ca + 1) if pa else 10):
            found[a] = (ta - ra, [])
        if rb >= max(10, cb + 1):
            found[b] = (tb - rb, [])
    return found


def _settlements(books: Row, rows: list[Row], end: date, since: dict[str, str]) -> tuple[Row, Counter[str], Row]:
    """Reuse the pairing, including split payments and fees embedded in transfers."""
    opening = [dict(f, direction=f["balance_type"]) for f in books["facts"]
               if f["type"] == "opening_balance" and f["balance_type"] in ("receivable", "payable")]
    report = balances.open_balances(rows, books["allocations"], end, opening, books["identities"],
                                    {side: date.fromisoformat(day) for side, day in since.items() if day})
    used, fees = Counter(), {}
    for side in ("receivable", "payable"):
        for party in report[side]["parties"]:
            for line in party["invoices"]:
                for p in line["payments"]:
                    used[p["id"]] += p["amount"]
                    fees[p["id"]] = p["fee"]
    for advance in report["advances"]:
        if advance["invoice_id"]:
            used[advance["id"]] += advance["amount"]
    return report, used, fees


def _kind(row: Row) -> str | None:
    nature = row.get("bank_nature") or {}
    kind = nature.get("kind") or row.get("invoice_kind") or row.get("expense_kind") or row.get("use_type")
    if kind == "resale" or nature.get("value") == "cost_of_sales":
        return "cost_of_sales"
    return kind if kind in EXPENSE_ACCOUNTS - {"expense"} or kind == "private" else None


def _ordered(lines: Row) -> list[Row]:
    priority = {"revenue": 0, "cost_of_sales": 1, "unknown": 3}
    return sorted(lines.values(), key=lambda r: (priority.get(r["code"], 2), -r["amount"], r["code"]))


def _purposes(questions: list[Row]) -> list[Row]:
    largest = {}
    for q in sorted(questions, key=lambda r: (-abs(r["amount"]), r["id"])):
        largest.setdefault(trade_name(q["party"]) or q["id"], q)
    return list(largest.values())


def _year(books: Row, year: int, seen: date, unpaid: dict[int, tuple[int | None, list[str]]] | None = None) -> Row:
    """Everything the year counts, each amount once and on its own day, matched over all that is known on `seen`.

    A period is a cut of these entries, so its months always add up to it.
    """
    first, last = f"{year}-01-01", f"{year}-12-31"
    start, end = date(year, 1, 1), date(year, 12, 31)
    known = [r for r in books["transactions"] if r["event_date"] <= seen.isoformat() and r.get("state") != "CANCELLED"]
    known = [r for r in known if r.get("currency", "KRW") == "KRW"]
    rows = [r for r in known if first <= r["event_date"] <= last]
    identities = books["identities"]
    billed = owner_facts.invoiced(books["facts"], known, identities, books["allocations"])
    # Work told by the owner and its invoice are one sale: it counts on the earlier day, and the later one only adds the rest.
    less, proof = Counter(), {}
    came_in = {r["id"] for r in known if r["direction"] == "receipt"}
    for f in books["facts"]:
        for ident, day, amount in billed.get(f["id"], []):
            later, earlier = (ident, f["id"]) if f["date"] <= day else (f["id"], ident)
            less[later] += amount
            proof.setdefault(later, []).extend([earlier, *([f["link"]] if f.get("link") in came_in else [])])
    # By day, not as written: two facts may name one payment, and the earlier one takes it.
    facts = sorted((f for f in books["facts"] if f["state"] in ("ACTIVE", "SETTLED")), key=lambda f: (f["date"], f["id"]))
    opening = [f for f in facts if f["type"] == "opening_balance" and f["date"] <= first]
    latest = {f["balance_type"]: max(o["date"] for o in opening if o["balance_type"] == f["balance_type"]) for f in opening}
    opening = [f for f in opening if f["date"] == latest[f["balance_type"]]]  # A newer opening replaces the older one.
    assets: dict[str, list[Row]] = {}  # What was bought, by the purchase it came with.
    for f in facts:
        if f["type"] == "asset_in_use":
            assets.setdefault(f["link"], []).append(f)
    # The newest opening of each kind, also one inside the year, but none of a later year.
    openings = {f["balance_type"]: f["date"] for f in facts if f["type"] == "opening_balance" and f["date"] <= min(seen.isoformat(), last)}
    invoices = [r for r in rows if r["kind"] == "invoice"]
    banks = [r for r in rows if r["kind"] == "bank"]
    linked = {a["bank_id"] for a in books["allocations"] if not a.get("released_by")}
    since = {"sale": latest.get("receivable", ""), "purchase": latest.get("payable", "")}  # Each side has its own opening.
    # Money may leave before its bill comes, and a card purchase may reach the bank next month: pairs are sought up to
    # what is known today, and only the amounts are cut to the period.
    history = [r for r in known if since[balances.SIDES.get(r["direction"], r["direction"])] <= r["event_date"]]
    cards_from = max(openings.values(), default="")
    cards = [u for u in books["card_uses"] if cards_from <= u["usedDate"] <= seen.isoformat() and u.get("currency", "KRW") == "KRW"]
    by_id = {r["id"]: r for r in history}
    whole = openings == latest and len(set(latest.values())) <= 1 and seen <= end and all(d >= first for d in [r["event_date"] for r in history] + [u["usedDate"] for u in cards]) and all(f["date"] >= first for f in facts if f["id"] in billed)
    report, used, fees = _settlements(dict(books, facts=opening), known, seen, since)
    # Of two equal invoices the one cancelled must be the same here as in the balances.
    paired = balances.taken_back(report)
    undone = {k: v for k, v in owner_facts.taken_back(known, identities).items() if v not in paired.values()} | paired
    for ident, back in undone.items():
        proof.setdefault(ident, []).append(back)
    quarters = _vat(start, end, [r for r in known if r["kind"] == "bank" and r["id"] not in linked])  # Money a person gave to an invoice is no tax.
    for i, (got, came_back) in (unpaid or {}).items():
        q = quarters[i]
        if got is None:
            q.update(refunded=not q["settled"], status="confirmed")
        else:
            q.update(settled=False, status="estimated", got=got)
        q.update(ids=[*q["ids"], *came_back], closed_by=[*q["closed_by"], *came_back])
    entries, rules, questions = [], {}, []
    owner_flows: dict[str, list[tuple[str, int]]] = {}
    assumed: list[tuple[str, int]] = []
    partly: list[tuple[str, str]] = []
    totals = Counter()     # Opening balances and what only the balance check needs.
    unproven: list[tuple[str, int]] = []
    differences, transfers = [], []

    def difference(row: Row, amount: int, reason: str) -> None:
        if amount:
            differences.append(dict(id=row["id"], date=row.get("event_date") or row.get("date"),
                                    amount=amount, reason=reason))

    refunds, settles = set(), {}  # Which bills a bank row paid: proof of why it is no cost of its own.
    for side in ("receivable", "payable"):
        for party in report[side]["parties"]:
            for line in party["invoices"]:
                for p in line["payments"]:
                    settles.setdefault(p["id"], []).extend([line["id"], *p["via"]])
                if line.get("refund"):
                    refunds.add(line["id"])
                    settles.setdefault(line["id"], []).extend(line["via"])
                if line.get("short"):
                    difference(line, line["short"] * (-1 if side == "receivable" else 1), "송금 차액")
    prepaid = {a["id"]: a["ahead_of"] for a in report["advances"] if a.get("ahead_of")}
    for advance in report["advances"]:
        if advance["invoice_id"]:
            settles.setdefault(advance["id"], []).append(advance["invoice_id"])
            bank = by_id[advance["id"]]
            sign = 1 if bank["direction"] == "receipt" else -1
            difference(bank, sign * advance["amount"], "기간 밖 계산서 배분")
    # An asset named by its payment is the purchase which that payment settled.
    for link, group in list(assets.items()):
        bought = [by_id[i] for i in settles.get(link, []) if by_id.get(i, {}).get("direction") == "purchase"] if by_id.get(link, {}).get("kind") == "bank" else []
        if bought:
            del assets[link]
            exact = lambda f, bills: next((r for fits in (lambda r: (r["net"], r["tax"]) == (f["supply"], f.get("tax", 0)), lambda r: r["net"] == f["supply"],
                                                          lambda r: r["gross"] == f["supply"]) for r in bills if fits(r)), None)
            for f in sorted(group, key=lambda f: exact(f, bought) is None):
                free = [r for r in bought if r["id"] not in assets] or bought
                bill = exact(f, free) or max(free, key=lambda r: r["gross"])
                assets.setdefault(bill["id"], []).append(f)
    names = Directory(known, identities)
    bills = [r for r in history if r["kind"] == "invoice"]
    suppliers = {r["id"]: names.add(r["counterparty"], identities.get(r["id"]))
                 for r in bills if r["direction"] == "purchase"}
    resale = {suppliers[r["id"]]: r["id"] for r in bills if r["id"] in suppliers and _kind(r) == "cost_of_sales"}
    for enriched in labels.enrich([r for r in history if r["kind"] == "bank"], bills, identities, cards):
        b = dict(enriched)
        partners = b["partner"]
        if b["direction"] == "payment" and _kind(b) == "cost_of_sales" and isinstance(partners, list):
            resale.update({suppliers[i]: b["id"] for i in partners})
    for link in books["allocations"]:
        if not link.get("released_by") and link["invoice_id"] in suppliers and _kind(by_id.get(link["bank_id"], {})) == "cost_of_sales":
            resale[suppliers[link["invoice_id"]]] = link["bank_id"]
    for f in facts:
        if f["type"] == "unbilled_cost" and len(keys := names.find(f["party"], None)) == 1:
            resale[keys[0]] = f["id"]

    def ask(row: Row, amount: int | None, reason: str) -> None:
        who = identities.get(row["id"], {})
        party = who.get("party") or (who.get("names") or [row.get("counterparty") or row.get("party")])[0]
        questions.append(dict(id=row["id"], date=row["event_date"], party=party, amount=amount, reason=reason))

    def add(code: str | None, amount: int, status: str, row: Row) -> None:
        if type(amount) is not int:
            raise ValueError("정수 원화 필요")
        if not code:
            code, status = "unknown", "unknown"
            ask(row, amount, "지출 용도 또는 증빙 확인 필요")
        entries.append(dict(id=row["id"], date=row.get("event_date") or row["date"], code=code, amount=amount, status=status,
                            ids=list(dict.fromkeys([*row.get("source_ids", [row["id"]]), *proof.get(row["id"], []), *settles.get(row["id"], [])]))))

    reissued: set[str] = set()
    for original, back in undone.items():
        # Cancelled and issued again: the new invoice is the one of the equipment.
        again = next((r["id"] for r in invoices if original in assets and r["direction"] == "purchase" and r["net"] == by_id.get(original, r)["net"] and r["id"] not in assets and r["id"] not in reissued
                      and r["id"] not in undone and r["id"] != original and r["event_date"] >= by_id.get(back, r)["event_date"] and suppliers[r["id"]] == suppliers.get(original)), None)
        if again:
            reissued.add(again)
    # It takes back the equipment, or lowers its price, and no cost.
    void = {back for original, back in undone.items() if original in assets} | {r["id"] for r in invoices if r.get("reduces") in assets}
    for r in invoices:
        ident, q = r["id"], quarters[_quarter(r["event_date"])]
        q["ids"].append(ident)
        if r["direction"] == "sale":
            difference(r, r["gross"] - r["net"] - r["tax"], "매출 공급가액·세액과 합계 불일치")
            q["output"] += r["tax"]
            add("revenue", r["net"] - less[ident], "confirmed", r)
            rules[ident] = "작성일 매출"
            continue
        source = resale.get(suppliers[ident])
        explicit = _kind(r)
        hint = kind_of(names.label[suppliers[ident]], r.get("item") or r.get("item_name") or r.get("memo"))
        code = explicit or ("cost_of_sales" if source else hint or "cost_of_sales")
        car = (r.get("passenger_car") and r.get("vehicle_direct_business_exception") is False
               or r.get("invoice_kind") == "non_business_passenger_car")
        excluded = (r.get("deductible") is False or r.get("tax_category") == "exempt"
                    or code == "entertainment_expense" or car)
        credit = 0 if excluded else r["tax"]
        estimated = credit != 0 and r.get("deductible") is None
        if estimated:
            q["input_status"] = "estimated"
            q["estimated_input"] += credit
            q["estimated_input_ids"].append(ident)
        q["input"] += credit
        if ident in assets or ident in void or ident in reissued:
            rules[ident] = "사용 자산: " + assets[ident][0]["id"] if ident in assets else "사용 자산의 계산서를 취소하거나 다시 끊음"
            totals["equipment"] += r["gross"] - credit
        else:
            rules[ident] = explicit or (f"재판매 거래처: {source}" if source else
                                        f"공급자·품목 추정: {hint}" if hint else "증빙 매입 원가 추정")
            if not explicit and not source and not hint:
                assumed.append((r["event_date"], r["gross"] - credit))
            add(code, r["gross"] - credit - less[ident], "estimated" if not explicit or estimated else "confirmed",
                dict(r, source_ids=[ident, source]) if source and not explicit else r)

    for f in opening:
        totals[f["balance_type"]] += f["amount"]
        if f["balance_type"] == "tax_receivable" or (f["balance_type"] == "other" and f.get("note") == "tax_receivable"):
            totals["opening_refund"] += f["amount"]
    totals["loss"] = max(0, totals["loss_carryforward"])
    free = [dict(b, left=b["gross"] - fees.get(b["id"], b.get("bank_fee", 0)) - used[b["id"]]) for b in known if b["kind"] == "bank" and b["direction"] == "payment"
            and b["id"] not in linked and b["id"] not in {f.get("link") for f in facts if f["type"] in owner_facts.DIRECTIONS} and not card_uses.is_check_card(b, identities.get(b["id"], {}))
            and (b.get("bank_nature") or {}).get("value") in (None, "unknown", "invoice_settlement", "wage", "social_insurance", "withholding_tax", "insurance", "utilities_rent")]
    paid_told = owner_facts.paid_already(facts, billed, free, identities)
    told_open: dict[str, list[tuple[str, int, list[str]]]] = {"sale": [], "purchase": []}  # Told, neither invoiced nor paid; with its tax.
    for f in facts:
        if f["type"] in owner_facts.DIRECTIONS and f["date"] >= since[owner_facts.DIRECTIONS[f["type"]]]:
            sale = f["type"] == "unbilled_sale"
            paid = by_id.get(f.get("link") or "", {})
            ahead = paid_told.get(f["id"], [])  # Its money left before the invoice.
            if paid.get("direction") == "receipt":
                paid = {}  # Money that came in bought nothing.
            if not sale and paid.get("kind") == "bank" and paid["id"] in assets:
                settles.setdefault(paid["id"], []).append(f["id"])
                continue  # What became equipment in use costs its yearly share only.
            if not sale and paid.get("kind") == "bank":
                # The owner named what this very payment bought. A bill that already took the money tells the same cost.
                cost = f["supply"] + f.get("tax", 0)
                if paid["gross"] - fees.get(paid["id"], paid.get("bank_fee", 0)) - used[paid["id"]] < cost:
                    continue
                used[paid["id"]] += cost
                settles.setdefault(paid["id"], []).append(f["id"])
            undone_asset = next((a for a in assets if a in undone and (a in (f.get("link"), f.get("settled_by")) or not f.get("link") and not f.get("settled_by") and a in by_id and f.get("said_at")
                                 and owner_facts._came_after(by_id[a], f) and f.get("note") not in owner_facts.NO_INVOICE
                                 and by_id[a]["net"] == f["supply"] and trade_name(by_id[a]["counterparty"]) == trade_name(f["party"]))), None)
            if not sale and undone_asset:
                settles.setdefault(undone_asset, []).append(f["id"])
                continue  # Its invoice was cancelled, but the equipment is in use and costs its yearly share only.
            for ident, _ in ahead:
                settles.setdefault(ident, []).append(f["id"])
            if any(ident in assets for ident, _ in ahead):
                continue  # What became equipment in use costs its yearly share only.
            for ident, amount in ahead:
                used[ident] += amount
            taken = sum(amount for _, _, amount in billed.get(f["id"], []))
            if not first <= f["date"] <= last:
                continue
            sent = sum(amount for _, amount in ahead)
            sent_net = min(f["supply"] - taken, sent * f["supply"] // (f["supply"] + f.get("tax", 0))) if sent else 0
            totals["advance"] += sent - sent_net  # Tax, and what an invoice has billed since, was paid ahead.
            if 0 < taken < f["supply"]:
                partly.append((f["date"], f"{f['party']}: 알려 주신 {f['supply']:,}원 가운데 {taken:,}원은 계산서가 들어왔습니다."))
            account = "cost_of_sales" if f["type"] == "unbilled_cost" else "accrued_expense"
            if f.get("note") in EXPENSE_ACCOUNTS:
                account = f["note"]
            # The part its invoice has confirmed since, and the part that is still only told.
            proof[f["id"]] = [ident for ident, _, _ in billed.get(f["id"], [])] + [x for x in (f.get("link"), *(ident for ident, _ in ahead)) if x in by_id]
            proof[f["id"]] += [undone[x] for x in (f.get("link"), f.get("settled_by")) if x in undone]
            proven = sum(amount for _, day, amount in billed.get(f["id"], []) if f["date"] <= day)
            rest = f["supply"] - less[f["id"]] - proven
            # What became equipment in use costs its yearly share only.
            owned = sum(amount for ident, day, amount in billed.get(f["id"], []) if f["date"] <= day and ident in assets or f["date"] <= day and ident in reissued)
            proven -= owned
            for ident, day, amount in billed.get(f["id"], []):
                if f["date"] <= day and ident not in assets and ident not in reissued:
                    add("revenue" if sale else account, amount, "confirmed", f)
                    entries[-1]["of"] = ident  # A joint job belongs to each company that was billed.
            if rest or not proven and not owned:
                add("revenue" if sale else account, rest, "estimated", f)
            if not sale and paid.get("kind") == "bank":
                continue
            rest_told = f["supply"] - taken - sent_net
            totals["accrual_asset" if sale else "accrual_debt"] += rest_told
            if rest_told:
                told_open["sale" if sale else "purchase"].append((f["id"], rest_told + f.get("tax", 0) * rest_told // f["supply"], [*(ident for ident, _, _ in billed.get(f["id"], [])), *(ident for ident, _ in ahead)]))
    for bought, f in [(bought, f) for bought, group in assets.items() for f in group]:
        settles.setdefault(bought, []).append(f["id"])  # Why the purchase itself is no cost.
        dep = owner_facts.yearly(f, year)
        if dep["months"]:
            # Whole months of use, so the months of a year add up to the year.
            begun = int(f["start_date"][5:7]) if f["start_date"][:4] == str(year) else 1
            until = lambda n: strict_money(dep["amount"]) * n // dep["months"]
            for n in range(dep["months"]):
                if f"{year}-{begun + n:02}" > books.get("as_of", last)[:7]:
                    break  # Equipment costs nothing yet for the months to come.
                add("depreciation_expense", until(n + 1) - until(n), "estimated",
                    dict(id=f["id"], event_date=max(f["start_date"], f"{year}-{begun + n:02}-01"), source_ids=list(dict.fromkeys([f["id"], f["link"], bought]))))

    card_banks = []
    for b in history:
        who, value = identities.get(b["id"], {}), (b.get("bank_nature") or {}).get("value")
        by_card = b["direction"] == "payment" and card_uses.is_check_card(b, who)
        if b["kind"] != "bank" or b["event_date"] < cards_from or value not in CARDS and not by_card:
            continue
        # A person's allocation, or a use that is not a card's, counts the money elsewhere.
        elsewhere = value not in CARDS or b["id"] in linked and b["direction"] == "payment"
        left = 0 if elsewhere else b["gross"] - fees.get(b["id"], b.get("bank_fee", 0)) - used[b["id"]]
        row = dict(b, counterparty=(who.get("names") or [b["counterparty"]])[0])
        if value == "card_bill":
            if left:
                card_banks.append(dict(row, gross=left))
        else:  # The debit still shows which card purchase it was, even if a bill took all of its money.
            card_banks.append(dict(row, left=left, bank_nature=dict(b.get("bank_nature") or {}, value=value if value in CARDS else "debit_card")))
    for b in banks:
        ident, nature = b["id"], b.get("bank_nature") or {}
        value, out = nature.get("value"), b["direction"] == "payment"
        fee = fees.get(ident, b.get("bank_fee", 0))
        amount = b["gross"] - fee - used[ident]
        totals["cash"] += (-1 if out else 1) * b["gross"]
        if fee:
            add("commission_expense", fee, "confirmed" if b.get("bank_fee") else "estimated", b)
        if not amount or ident in refunds:
            continue
        if value == "own_transfer":
            transfers.append((b, -amount if out else amount))
            continue
        if ident in prepaid and out and value in (None, "unknown", "invoice_settlement"):
            totals["advance"] += amount  # One of these invoices holds the cost; which one is not known.
            settles.setdefault(ident, []).extend(prepaid[ident])
            ask(b, amount, "같은 금액의 계산서가 여럿이라 어느 계산서의 대금인지 확인 필요")
        elif ident in linked and out:
            add(None, amount, "unknown", b)
        elif value in CARDS:
            continue  # Counted below with the purchases it paid for.
        elif value in ("owner_related", "owner_loan", "owner_advance"):
            advance = (nature.get("kind") or value) == "owner_advance" or value == "owner_related" and out and not nature.get("kind")
            who = (identities.get(ident, {}).get("names") or [b["counterparty"]])[0]
            owner_flows.setdefault(trade_name(who), []).append((b["event_date"], amount if out else -amount))
            if advance:
                totals["advance"] += amount if out else -amount
            else:
                totals["loan"] += -amount if out else amount
        elif value == "withholding_tax":
            add("payroll_expense", amount, "estimated", b)  # Held back from this year's wages, so part of them.
        elif value in ("vat", "other_tax", "tax_refund", "corporate_tax") and _kind(b) != "taxes_dues_expense":
            totals["tax_paid"] += amount if out else -amount
        elif ident in assets:
            totals["equipment"] += amount
        elif out or value == "interest_income":
            code = {"bank_fee": "commission_expense", "wage": "payroll_expense", "insurance": "insurance_expense",
                    "utilities_rent": "building_expense", "social_insurance": "social_insurance_expense",
                    "private": "private"}.get(value or "") or _kind(b)
            if used[ident] or value == "invoice_settlement":
                code = None
            if out and not code and value in (None, "unknown"):
                unproven.append((b["event_date"], amount))
            add(code if out else "interest_income", amount, "estimated" if nature.get("origin") == "automatic" else "confirmed", b)
        else:
            ask(b, amount, "입금 사유 확인 필요")
            difference(b, amount, "대응 매출·채무 없는 입금")

    unmatched: dict[int, list[Row]] = {}
    for bank, signed_amount in transfers:
        if unmatched.get(-signed_amount):
            unmatched[-signed_amount].pop()
        else:
            unmatched.setdefault(signed_amount, []).append(bank)
    for signed_amount, pending in unmatched.items():
        for bank in pending:
            difference(bank, signed_amount, "대응 이체 미확인")

    uses = {u["id"]: u for u in cards}
    reads = card_uses.repeats([u for u in cards if not card_uses.is_cash(u)])[1]  # Rows that explain why something on a day adds nothing.
    told_tax: Counter[int] = Counter()  # Slip tax of a filed quarter that the owner already told apart from the cost.
    bank_until = max((b["event_date"] for b in known if b["kind"] == "bank"), default=None)
    by_card = {x for i in report["payable"]["parties"] for line in i["invoices"] if any(p["how"] == "card" for p in line["payments"]) for x in by_id[line["id"]]["card"]["ids"]}
    for figure in card_uses.expense_rows(cards, card_banks, seen, bank_until):
        r = dict(figure)
        if r["id"] in by_card:  # It paid an invoice, which carries the cost and the tax.
            reads.append((r["event_date"], r["source_ids"]))
            continue
        if not isinstance(r["source_ids"], list) or not isinstance(r["event_date"], str):
            raise ValueError("카드 근거 또는 날짜 오류")
        if not first <= r["event_date"] <= last:
            continue
        q = quarters[_quarter(r["event_date"])]
        use = uses.get(r["id"]) or uses.get(r["source_ids"][-1], {})
        r["party"] = use.get("memberStoreName") or by_id.get(r["id"], {}).get("counterparty")
        if r["amount"] is None:
            reads.append((r["event_date"], r["source_ids"]))
            q["ids"].extend(r["source_ids"])
            if "중복 후보" in str(r.get("reason")):
                ask(dict(r, counterparty=r["party"]), use["totalAmount"], "통장에서 빠진 체크카드와 같은 건인지 확인 필요")
            elif r["id"] in uses and str(r.get("reason")).startswith("체크카드라서"):
                ask(dict(r, counterparty=r["party"]), use["totalAmount"], "체크카드 전표에 맞는 통장 출금을 찾지 못했습니다")
                partly.append((r["event_date"], f"체크카드 전표 {r['party']} {use['totalAmount']:,}원({r['event_date']})은 맞는 통장 출금을 찾지 못해 비용에 넣지 않았습니다."))
            told = next((f for f in facts if f.get("link") == r["id"] and f["type"] in owner_facts.DIRECTIONS), None)
            if told and r["id"] not in linked and r["deductionStatus"] == "DEDUCTIBLE" and use.get("taxAmount"):
                # The owner named what it bought; the card slip still carries the tax.
                q["card_credit"] += use["taxAmount"]
                if not (q["settled"] and told.get("tax")):  # A cost told without its tax is already net of it.
                    q["card_tax"] += use["taxAmount"]
                else:
                    told_tax[_quarter(r["event_date"])] += use["taxAmount"]
                if not q["settled"]:
                    q["card_input"] += use["taxAmount"]
                    if not told.get("tax"):
                        add("card_vat_credit", -use["taxAmount"], "confirmed", r)
            continue
        credit = use["taxAmount"] if not q["settled"] and r["deductionStatus"] == "DEDUCTIBLE" else 0
        q["card_credit"] += use["taxAmount"] if r["deductionStatus"] == "DEDUCTIBLE" else 0
        if q["settled"] and r["deductionStatus"] == "DEDUCTIBLE":
            r["source_ids"] = [*r["source_ids"], *q["closed_by"]]
        q["card_input"] += credit
        q["ids"].extend(r["source_ids"])
        if type(r["amount"]) is not int:
            raise ValueError("카드 금액 오류")
        q["card_tax"] += use.get("taxAmount") or 0
        if r.get("pending"):
            totals["accrual_debt"] += r["amount"]  # The bank has not shown this debit yet.
        if r["id"] in assets:
            totals["equipment"] += r["amount"] - credit  # Its cost is the yearly share above.
            continue
        kind, industry = r["kind"], f"{use.get('businessTypes') or ''} {use.get('businessItems') or ''}"
        if not kind and private(r["party"], industry):
            kind = "entertainment_expense" if nightlife(r["party"], industry) else "private"
            r["status"] = "estimated"
            ask(dict(r, counterparty=r["party"]), r["amount"], "누구와 무슨 일로 썼는지 확인 필요")
        elif not kind and not use:
            unproven.append((r["event_date"], r["amount"]))
        add(str(kind) if kind else None, r["amount"] - credit, str(r["status"]), r)
    # Paid before the opening day, though announced for a day after it: that bill is over too.
    over = [(trade_name((identities.get(b["id"], {}).get("names") or [b["counterparty"]])[0]), date.fromisoformat(b["event_date"])) for b in known
            if b["kind"] == "bank" and b["direction"] == "payment" and b["event_date"] < cards_from and (b.get("bank_nature") or {}).get("value") == "card_bill"]
    announced = [f for f in books["facts"] if f["type"] == "planned_payment" and f["state"] == "ACTIVE" and f.get("note") == "card_bill"]
    done: set[str] = set()
    for who, day in sorted(over, key=lambda o: o[1]):  # Each payment closes one announcement, the nearest.
        away = lambda f: abs((date.fromisoformat(f["date"]) - day).days)
        near = [f for f in announced if f["id"] not in done and away(f) <= 7 and card_uses.same_issuer(f["party"], who)]
        done.update(f["id"] for f in sorted(near, key=lambda f: (away(f), f["date"], f["id"]))[:1])
    # A bill announced for a day before the opening is inside it, even if it was paid a few days after.
    inside: set[str] = set()
    for f in sorted((f for f in announced if f["date"] < cards_from and f["id"] not in done), key=lambda f: f["date"]):
        away = lambda b: abs((date.fromisoformat(b["event_date"]) - date.fromisoformat(f["date"])).days)
        near = [b for b in card_banks if b["bank_nature"]["value"] == "card_bill" and b["direction"] == "payment" and b["id"] not in inside and away(b) <= 7
                and card_uses.same_issuer(f["party"], b["counterparty"])]
        inside.update(b["id"] for b in sorted(near, key=lambda b: (away(b), b["id"]))[:1])
    card_banks = [b for b in card_banks if b["id"] not in inside]
    coming = [(f["party"], f["supply"] + f.get("tax", 0), date.fromisoformat(f["date"]), f["id"]) for f in announced
              if f["date"] >= cards_from and f["id"] not in done and owner_facts.local_day(f.get("said_at")) <= seen.isoformat()]
    issuers = card_uses.summary(cards, card_banks, seen, coming)
    for name, group in issuers.items():
        for gap in group["gaps"]:
            add(None if gap["amount"] > 0 else "unknown", gap["amount"], "unknown", dict(id=gap["id"], event_date=gap["date"], counterparty=name, source_ids=gap["ids"]))
    reads += [(read["date"], read["ids"]) for group in issuers.values() for read in group["reads"]]
    # What the card companies are owed on a day: purchases and unexplained parts up to it, less the bills paid.
    moves = [(day, cost) for g in issuers.values() for day, _, cost in g["purchases"]] + [(gap["date"], gap["amount"]) for g in issuers.values() for gap in g["gaps"]]
    moves += [(b["event_date"], b["gross"] if b["direction"] == "receipt" else -b["gross"]) for b in card_banks if b["bank_nature"]["value"] == "card_bill"]
    totals["card_debt"] = sum(amount for day, amount in moves if day <= last)
    totals["card_opening"] = sum(amount for day, amount in moves if day < first)

    receipts = [u for u in cards if first <= u["usedDate"] <= last and card_uses.is_cash(u) and u["deductionStatus"] == "DEDUCTIBLE"]
    for u in receipts:
        q = quarters[_quarter(u["usedDate"])]
        q["card_tax"] += u["taxAmount"]
        q["card_credit"] += u["taxAmount"]
        q["ids"].append(u["id"])
        if not q["settled"]:
            q["card_input"] += u["taxAmount"]
            add("card_vat_credit", -u["taxAmount"], "confirmed", dict(id=u["id"], event_date=u["usedDate"]))
    # A filed period is closed by its payment. If less was paid than the bills say, the rest is not owed any more:
    # the filing took it off. Which purchases it took off is not known, so it is an estimate and no card credit.
    refunded = [r for r in known if r["kind"] == "bank" and r["direction"] == "receipt" and r["id"] not in linked and (r.get("bank_nature") or {}).get("value") in ("vat", "tax_refund")]
    if unpaid is None and (short := _vat_left(quarters, told_tax, refunded)):
        return _year(books, year, seen, short)
    cards_until = max((u["usedDate"] for u in cards), default="")
    halves = []
    for a, b in ((0, 1), (2, 3)):
        pair = [quarters[a], quarters[b]]
        for i, q in ((a, pair[0]), (b, pair[1])):
            if (q.get("got") is not None and (pair[1]["paid"] or i == a and q["paid"]) and q["output"] - q["input"] - q["card_input"] - q["got"] >= 10
                    and cards_until < _quarter_end(year, i).isoformat()):
                partly.append((_quarter_end(year, i).isoformat(), f"{i + 1}분기 부가세는 계산보다 적게 냈습니다. 카드 기록이 분기 끝까지 없어, 남은 금액은 카드로 공제받은 세금일 수 있습니다."))
        filed = [q for q in (pair if pair[1]["paid"] else pair[:1]) if q["settled"]]
        if not any(q["paid"] for q in filed) or any(q.get("refunded") for q in pair):
            continue
        taken = sum(q["output"] - q["input"] - q["paid"] for q in filed)
        apart = sum(told_tax[i] for i in (a, b) if any(quarters[i] is q for q in filed))
        if 0 < taken <= sum(q["card_tax"] for q in filed) + apart:
            filed[-1]["settled_less"] = taken
            taken -= min(taken, apart)
            if taken:
                halves.append(dict(start=f"{year}-{3 * a + 1:02}-01", end=_quarter_end(year, b).isoformat(), amount=taken,
                                   ids=[*(x for q in filed for x in q["payment_ids"]), *(x for q in filed for x in q["ids"])]))
    for a, b in ((0, 1), (2, 3)):  # What one quarter owes depends on the bills of both once money moved for the half-year, or if the first gets some back.
        pair = [quarters[a], quarters[b]]
        if any(q["closed_by"] or q.get("got") is not None for q in pair) or pair[0]["output"] - pair[0]["input"] < pair[0]["card_credit"]:
            shared = list(dict.fromkeys(x for q in pair for x in (*q["ids"], *q["closed_by"])))
            closing = list(dict.fromkeys(x for q in pair for x in q["closed_by"]))
            for q in pair:
                q["ids"] = shared
                if q["settled"] or q.get("refunded") or q.get("got") is not None:
                    q["closed_by"] = closing
    return dict(told_open=told_open, card_ids=[x for g in issuers.values() for x in g["source_ids"]], entries=entries, halves=halves, quarters=quarters, rules=rules, questions=questions, assumed=assumed, partly=partly, totals=totals,
                unproven=unproven, owner_flows=owner_flows, differences=differences, report=report, opening=opening, whole=whole, known=known,
                rows=rows, settles=settles, reads=reads, facts=facts, cards=cards, by_id=by_id)


NAMES = {"unknown": "미확인 지출", "private": "사적 지출", "card_vat_credit": "공제받는 카드·현금영수증 부가세", "vat_settled_less": "신고 때 덜 낸 부가세"}


def statement(books: Row, start: date, end: date, paid_through: date | None = None) -> Row:
    """Inclusive period; income and expense lines are both positive before amendments.

    paid_through is the day whose knowledge is used: a later payment or bill may explain a row inside the period.
    """
    if start > end or start.year != end.year:
        raise ValueError("같은 사업연도 안에서 기간을 지정하세요.")
    first, last = start.isoformat(), end.isoformat()
    y = _year(books, start.year, max(paid_through or end, end))
    entries = [e for e in y["entries"] if first <= e["date"] <= last]
    # A filing belongs to its whole half-year, so it is shown only when all of it is asked for.
    entries += [dict(id=h["ids"][0], date=h["end"], code="vat_settled_less", amount=-h["amount"], status="estimated", ids=h["ids"])
                for h in y["halves"] if first <= h["start"] and h["end"] <= last]
    lines, totals = {}, Counter({k: v for k, v in y["totals"].items()})
    for e in entries:
        line = lines.setdefault(e["code"], dict(code=e["code"], name=NAMES.get(e["code"]) or ACCOUNT_INFO[e["code"]][0], amount=0,
                                                confirmed=0, estimated=0, unknown=0, ids=[]))
        line[e["status"]] += e["amount"]
        line["amount"] += e["amount"]
        line["ids"] = list(dict.fromkeys([*line["ids"], *e["ids"]]))
        totals[e["code"]] += e["amount"]
    totals["unproven"] = sum(amount for day, amount in y["unproven"] if first <= day <= last)
    for flows in y["owner_flows"].values():
        balance = 0
        for day, amount in sorted(f for f in flows if first <= f[0] <= last):
            before, balance = max(0, balance), balance + amount
            totals["days"] += (max(0, balance) - before) * ((end - date.fromisoformat(day)).days + 1)
    quarters = {i: q for i, q in y["quarters"].items() if _quarter(first) <= i <= _quarter(last)}
    for q in quarters.values():
        got = q.pop("got", 0)
        q["due"] = 0 if q["settled"] or q.get("refunded") else q["output"] - q["input"] - q["card_input"] - got
    vat = dict(quarters=list(quarters.values()), due=sum(q["due"] for q in quarters.values()),
               ids=list(dict.fromkeys(i for q in quarters.values() for i in q["ids"])),
               assumptions=["공제 여부 미표시 일반 매입세금계산서는 공제로 추정"] if any(
                   q["estimated_input_ids"] for q in quarters.values()) else [])
    expenses = sum(l["amount"] for k, l in lines.items() if k not in ("revenue", "interest_income", "cost_of_sales"))
    profit = totals["revenue"] + totals["interest_income"] - totals["cost_of_sales"] - expenses
    ids = [r["id"] for r in y["rows"] if first <= r["event_date"] <= last]
    ids += [f["id"] for f in y["facts"] if f["type"] not in owner_facts.PLANS and f["date"] <= last]
    ids += [u["id"] for u in y["cards"] if first <= u["usedDate"] <= last]
    ids += [a["id"] for a in books["allocations"] if a.get("id") and not a.get("released_by") and a["bank_id"] in y["by_id"]]
    ids = list(dict.fromkeys([*ids, *(i for e in entries for i in e["ids"]), *(i for q in quarters.values() for i in q["closed_by"]),
                              *(i for r in y["rows"] if first <= r["event_date"] <= last for i in y["settles"].get(r["id"], [])),
                              *(i for day, found in y["reads"] if first <= day <= last for i in found),
                              *(i for f in y["facts"] if f.get("link") and first <= f["date"] <= last for i in [f["link"], *y["settles"].get(f["link"], [])])]))
    questions = [q for q in y["questions"] if first <= q["date"] <= last]
    assumed = [amount for day, amount in y["assumed"] if first <= day <= last]
    partly = [text for day, text in y["partly"] if first <= day <= last]
    result = dict(period=dict(start=first, end=last), lines=_ordered(lines), ids=ids, entries=entries, invoice_rules={k: v for k, v in y["rules"].items() if first <= y["by_id"][k]["event_date"] <= last},
                  revenue=totals["revenue"], cost_of_sales=totals["cost_of_sales"], expenses=expenses, profit=profit,
                  range=dict(low=min(profit, profit + totals["unknown"]), high=max(profit, profit + totals["unknown"])), vat=vat,
                  assumptions=[f"종류를 모르는 매입 계산서 {len(assumed)}건 {sum(assumed):,}원은 사 온 값으로 보았습니다."] * bool(assumed) + partly,
                  to_confirm=owner_facts.to_confirm(books["facts"], y["known"], books["identities"], last, books["allocations"]), open_questions=_purposes(questions))
    result["told_open"] = {side: some for side, some in y["told_open"].items()}
    result["corporate_tax"] = _corporate(result, totals, start.year)
    if first[5:] != "01-01" or last[5:] != "12-31" or not y["whole"]:
        # A part of the history has no opening of its own to balance against.
        result["balance_check"] = dict(assets=None, liabilities=None, equity=None, difference=None, difference_items=[], ids=ids,
                                       reason="기초부터 한 해를 계산할 때만 대조할 수 있어요.")
        return result
    report, opening, differences = y["report"], y["opening"], y["differences"]
    tax_balance = (sum(q["output"] - q["input"] - q["card_input"] - q["settled_less"] for q in quarters.values())
                   - totals["tax_paid"] - totals["opening_refund"])
    assets_total = (totals["cash"] + report["receivable"]["total"] + totals["equipment"] - totals["depreciation_expense"]
                    + totals["advance"] + totals["accrual_asset"] + max(0, -tax_balance))
    debt = (report["payable"]["total"] + totals["loan"] + totals["card_debt"] + totals["accrual_debt"]
            + max(0, tax_balance))
    equity = (totals["receivable"] - totals["payable"] - totals["card_opening"] + totals["opening_refund"]
              + sum(f["amount"] for f in opening if f["balance_type"] == "cash") + profit)
    result["balance_check"] = dict(assets=assets_total, liabilities=debt, equity=equity,
                                   difference=assets_total - debt - equity, difference_items=differences, ids=list(dict.fromkeys([*ids, *y["card_ids"]])))
    return result
