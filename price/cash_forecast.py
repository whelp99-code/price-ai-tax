"""End-of-day cash projections from a single company's dated evidence."""
import re
from calendar import monthrange
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from itertools import groupby
from math import ceil, exp
from typing import Mapping, Sequence

from . import card_uses, labels
from .balances import LARGE, MOST_FEE, open_balances, taken_back
from .bank_entries import korean_time, trade_name
from .clobe_ledger import WIRE_FEE
from .calculations import strict_money
from .db import DomainError
from .owner_facts import KST, PLANS, local_day
from .parties import Directory, Row


EVERYDAY = "체크카드 일상 지출"


def _median(values: list[int]) -> int:
    ordered = sorted(values)
    middle = len(values) // 2
    return (ordered[middle] + ordered[(len(values) - 1) // 2] + 1) // 2


def _snapshot(books: Row, cut: date, *, replay: bool = False, cash_only: bool = False) -> Row:
    """Rows up to the cut. Only a replay forgets what was answered or said after it."""
    day = cut.isoformat()
    known = lambda at: not replay or local_day(at) <= day
    rows = [t for t in books["transactions"] if t["event_date"] <= day and t.get("state") != "CANCELLED" and t.get("currency", "KRW") == "KRW"]
    ids = {t["id"] for t in rows}
    # A replay also keeps what was still standing on the day and was withdrawn or settled only later.
    standing = lambda f: f.get("state", "ACTIVE") == "ACTIVE" or replay and local_day(f.get("updated_at")) > day
    facts = [f for f in books.get("facts", []) if standing(f) and not f.get("void")
             and known(f.get("said_at"))
             and (f["date"] <= day or f["type"] in PLANS and (not replay or f.get("said_at")))]
    links = [a for a in books.get("allocations", []) if a["bank_id"] in ids  # Money set aside for a later bill is not free for another.
             and known(a.get("created_at"))]
    identities = {k: v for k, v in books.get("identities", {}).items() if k in ids}
    # Who is who is read from all that is known, or the same money would change its company with the period asked about.
    every = rows if replay else [t for t in books["transactions"] if t.get("state") != "CANCELLED" and t.get("currency", "KRW") == "KRW"]
    whose = identities if replay else books.get("identities", {})
    directory = Directory(every, whose)
    for t in every:
        if not cash_only and t["kind"] == "invoice":
            directory.add(t["counterparty"], whose.get(t["id"]))
    bank = []
    for t in sorted(rows, key=lambda r: (r["event_date"], korean_time(identities.get(r["id"], {}).get("at") or ""))):
        if t["kind"] != "bank":
            continue
        who = identities.get(t["id"], {})
        keys = [] if cash_only else directory.find(t["counterparty"], who)
        printed = (who.get("names") or [who.get("guess") or t["counterparty"]])[0]
        party = directory.label[keys[0]] if len(keys) == 1 else printed
        if not known((t.get("bank_nature") or {}).get("answered_at")):
            t = dict(t, bank_nature=None)
        gross = strict_money(t["gross"])
        bank.append(dict(t, party=party, at=korean_time(who.get("at") or "") or None, balance=who.get("balance", t.get("balance")),
                         amount=gross if t["direction"] == "receipt" else -gross))
    invoices = [t for t in rows if t["kind"] == "invoice"]
    if replay and not cash_only:
        # Every row without an answer on the day is read the same way, whether it was answered later or never.
        by_bank = defaultdict(list)
        for link in links:
            by_bank[link["bank_id"]].append(link)
        history = [t for t in bank if t.get("bank_nature")]
        pending = [t for t in bank if not t.get("bank_nature")]
        for t in pending:
            t["allocations"] = by_bank[t["id"]]
        cards = [u for u in books.get("card_uses", []) if u["usedDate"] <= day]
        ready = labels.enrich(pending, invoices, identities, cards)
        for t, proposal in zip(pending, labels.propose(history, ready, invoices), strict=True):
            if proposal["decision"] == "decided":
                t["bank_nature"] = dict(value=proposal["value"], kind=proposal["kind"], origin="automatic")
    return dict(bank=bank, facts=facts, allocations=links, identities=identities, transactions=invoices + bank,
                companies=[t for t in every if t["kind"] == "invoice"], whose=whose)


def _fit(rows: list[Row], balance: int) -> list[Row] | None:
    """An order in which every printed balance follows from the one before, or None."""
    steps = 0

    def adding_up(left: tuple[int, ...], need: int):
        """Sets of rows without a balance that make up a difference. Equal amounts are one choice, not many."""
        left = tuple(sorted(left, key=lambda n: rows[n]["amount"]))
        amounts, dead = [rows[n]["amount"] for n in left], set()
        low = [sum(min(a, 0) for a in amounts[i:]) for i in range(len(left) + 1)]
        high = [sum(max(a, 0) for a in amounts[i:]) for i in range(len(left) + 1)]

        def some(i: int, need: int):
            if i == len(left):
                if not need:
                    yield ()
                return
            if not low[i] <= need <= high[i] or (i, need) in dead:
                return
            found = False
            for more in some(i + 1, need - amounts[i]):
                found = True
                yield (left[i], *more)
            other = next((k for k in range(i + 1, len(left)) if amounts[k] != amounts[i]), len(left))
            for more in some(other, need):
                found = True
                yield more
            if not found:
                dead.add((i, need))
        return some(0, need) if left else iter([()] if not need else [])

    def place(balance: int, printed: tuple[int, ...], silent: tuple[int, ...], order: tuple[int, ...]) -> tuple[int, ...] | None:
        nonlocal steps
        steps += 1
        if not printed or steps > 20000:
            return None if printed else (*order, *silent)
        for p in printed:
            for some in adding_up(silent, rows[p]["balance"] - rows[p]["amount"] - balance):
                done = place(rows[p]["balance"], tuple(n for n in printed if n != p), tuple(n for n in silent if n not in some), (*order, *some, p))
                if done or steps > 20000:
                    return done
        return None
    order = place(balance, tuple(n for n, t in enumerate(rows) if t.get("balance") is not None), tuple(n for n, t in enumerate(rows) if t.get("balance") is None), ())
    return [rows[n] for n in order] if order else None


def _in_order(rows: list[Row], before: int | None) -> list[Row] | None:
    """One day's rows in an order that their printed balances allow, or None when the last balance could be more than one."""
    whole = None if before is None else before + sum(t["amount"] for t in rows)
    if last := next((t for t in rows if whole is not None and t.get("balance") == whole), None):
        return [*(t for t in rows if t is not last), last]  # This balance counts every row of the day.

    def walk(start: int | None) -> dict[int | None, tuple[int, ...]]:
        ends, been, open_ = {}, set(), [(start, ())]
        while open_:
            balance, order = open_.pop()
            if (state := (frozenset(order), balance)) in been:
                continue
            been.add(state)
            if len(been) > 20000:
                return {None: ()}  # Too many ways to tell.
            if len(order) == len(rows):
                ends.setdefault(balance, order)
                if start is not None:
                    return ends  # From a known balance every order that fits ends at the same one.
            tried, silent, printed_next = set(), [], []
            for n, t in enumerate(rows):
                printed, after = t.get("balance"), None if balance is None else balance + t["amount"]
                if n in order or (t["amount"], printed) in tried or printed is not None and after not in (None, printed):
                    continue
                tried.add((t["amount"], printed))
                (silent if printed is None else printed_next).append((after if printed is None else printed, (*order, n)))
            open_ += silent + printed_next  # A printed row that fits is tried first.
        return ends
    # A balance from the day before that fits nothing means rows are missing in between.
    if before is not None and (order := _fit(rows, before)):
        return order
    ends = walk(None)
    return [rows[n] for n in next(iter(ends.values()))] if len(ends) == 1 and None not in ends else None


def _cash(snapshot: Row, day: date) -> Row:
    """The latest anchor, a printed balance or an opening the owner stated, plus every movement after it."""
    openings = defaultdict(list)
    for f in snapshot["facts"]:
        if f["type"] == "opening_balance" and f["balance_type"] == "cash":
            openings[f["date"]].append(f)
    moves = defaultdict(list)
    for t in snapshot["bank"]:
        if t.get("balance") is not None and type(t["balance"]) is not int:
            raise DomainError("INVALID_MONEY", "통장 잔액은 정수 원화여야 합니다.", 422)
        moves[t["event_date"]].append(t)
    balance, ids, status, mixed = None, [], "unknown", ""
    for when in sorted({*openings, *moves}):
        if openings[when]:
            balance, ids, status = sum(strict_money(f["amount"]) for f in openings[when]), [f["id"] for f in openings[when]], "estimated"
        rows = moves[when]
        times, led = {t["at"] for t in rows if t["at"]}, []
        if len(times) < len(rows) and any(t.get("balance") is not None for t in rows):
            led = [*ids, *(t["id"] for t in moves[when])] if balance is not None else [t["id"] for t in moves[when]]
            rows = _in_order(rows, balance)
            mixed = when if rows is None else ""
            if mixed:
                balance, ids, status = None, [t["id"] for t in moves[when]], "unknown"
        for t in rows or []:
            if t.get("balance") is not None:
                balance, ids, status, mixed = t["balance"], [t["id"]], "confirmed", ""
            elif balance is not None:
                balance += t["amount"]
                ids.append(t["id"])
        if rows and led:
            ids = list(dict.fromkeys([*led, *ids]))  # The order was read from these rows and the balance before them.
    return dict(date=day.isoformat(), balance=balance, id=ids[-1] if ids else None, ids=ids, status=status,
                reason=None if balance is not None else f"{mixed} 거래의 순서를 알 수 없어 잔액을 정하지 못했어요." if mixed else "통장 잔액이나 기초 현금 잔액이 필요해요.")


def _alike(a: str, b: str) -> bool:
    a, b = trade_name(a), trade_name(b)
    return bool(a and b) and (a == b or min(len(a), len(b)) > 2 and (a in b or b in a))


def _company(snapshot: Row, invoice: Row) -> str:
    """Who the invoice names. The ledger title may name a job instead."""
    return snapshot["identities"].get(invoice["id"], {}).get("party") or invoice["counterparty"]


def _in_the_books(snapshot: Row, name: str) -> bool:
    """Whether an invoice, a transfer or an opening already names this company."""
    return (any(_alike(_company(snapshot, t) if t["kind"] == "invoice" else t["party"], name) for t in snapshot["transactions"])
            or any(_alike(f["party"], name) for f in snapshot["facts"] if f["type"] == "opening_balance" and f["balance_type"] in ("receivable", "payable")))


def says_tax(said: str, label: str) -> bool:
    """Whether the bank's text names this very tax, and not the work of filing it or the other corporate tax."""
    local = "지방" in said and "소득세" in said or "법인" in said and "소득세" in said
    return not re.search(labels.TAX_WORK, said) and (local and "법인" in said if "소득세" in label else "법인세" in said and not local)


PLAN_USES = {"부가세": ("vat",), "부가가치세": ("vat",), "법인세": ("other_tax", "corporate_tax"), "지방소득세": ("other_tax",),
             "원천": ("withholding_tax",), "사회보험": ("social_insurance",), "4대보험": ("social_insurance",)}


def _arrived(snapshot: Row, plan: Row) -> set[str]:
    """The invoices that reached the books after the owner told of this plan."""
    told = plan.get("said_at")
    return {t["id"] for t in snapshot["transactions"] if t["kind"] == "invoice" and told and t.get("created_at") and korean_time(t["created_at"]) > korean_time(told)}


def _instead(ident: str, parties: list[Row], gone: dict[str, str]) -> Row | None:
    """The one equal invoice of the same company that took the place of a cancelled one."""
    party, old = next(((p, i) for p in parties for i in p["invoices"] if i["id"] == ident), (None, None))
    again = [i for i in party["invoices"] if i["id"] not in gone and i["id"] != ident and i["total"] == old["total"] and i["date"] and i["date"] >= old["date"]] if party and old["date"] else []
    return again[0] if len(again) == 1 else None


def _bill_of(plan: Row, amount: int, snapshot: Row, balances: Row, taken: set[str], gone: dict[str, str]) -> Row | None:
    """The invoice that this plan turned into. From then on, what is open on it is what is still to move.

    It is the one the plan is linked to, or the only new one of the full amount within a month of the planned day,
    of the company the plan names, or of any company if the plan names none of the books. One in gone was cancelled:
    nothing is to be paid for it, unless an equal one of the company took its place.
    """
    parties = balances["receivable" if amount > 0 else "payable"]["parties"]
    lines = [(p["party"], dict(i, open=0) if i["id"] in gone else i) for p in parties for i in p["invoices"] if i["date"] and i["id"] not in taken]
    if linked := next((i for _, i in lines if i["id"] == plan.get("link")), None):
        return linked["id"] in gone and _instead(linked["id"], parties, gone) or linked
    arrived, due = _arrived(snapshot, plan), date.fromisoformat(plan["date"])
    new = [(who, i) for who, i in lines if i["id"] in arrived and i["total"] == abs(amount) and abs((date.fromisoformat(i["date"]) - due).days) <= 30]
    named = [i for who, i in new if trade_name(who) == trade_name(plan["party"])]
    if not named and trade_name(plan["party"]) not in {trade_name(p["party"]) for side in ("receivable", "payable") for p in balances[side]["parties"]}:  # A known company is not another with a longer name.
        named = [i for who, i in new if _alike(who, plan["party"])]
    if not named and not _in_the_books(snapshot, plan["party"]):
        # Two new ones of this amount stay two, also when another plan has taken one of them.
        alike = [i for p in parties for i in p["invoices"] if i["date"] and i["id"] in arrived and i["id"] not in gone and i["total"] == abs(amount)
                 and abs((date.fromisoformat(i["date"]) - due).days) <= 30]
        named = [i for _, i in new] if len(alike) < 2 else []
    named = [i for i in named if i["id"] not in gone] or named[-1:]
    return named[0] if len(named) == 1 else None


def _since(row: Row, told: str) -> bool:
    """Whether money moved after the owner spoke; where the bank printed no time, on that day or later."""
    at = row.get("at") or ""
    return at >= told[:len(at)] if len(at) > 10 else row["event_date"] >= told[:10]


def _tax_money(plan: Row, amount: int, snapshot: Row, used: set[str]) -> list[Row] | None:
    """Payments of the tax a plan names, early, late or in parts; None if it names no tax."""
    key = next((k for k in PLAN_USES if k in trade_name(plan["party"])), None)
    if amount >= 0 or not key:
        return None
    due, told = date.fromisoformat(plan["date"]), korean_time(plan.get("said_at") or "")
    linked = {a["bank_id"] for a in snapshot["allocations"]}  # Money a person gave to an invoice is no tax.
    early, late = (45, 30) if key in ("부가세", "부가가치세", "법인세", "지방소득세") else (7, 7)  # Insurance and withheld tax come monthly.
    rows = []
    for t in snapshot["bank"]:
        if t["id"] in used or t["amount"] >= 0 or t["id"] in linked or not _since(t, told):
            continue
        said, value = " ".join([t["party"], t["counterparty"], t.get("memo") or "", *(snapshot["identities"].get(t["id"], {}).get("names") or [])]), (t.get("bank_nature") or {}).get("value")
        corporate = key in ("법인세", "지방소득세")
        if value not in PLAN_USES[key] and not (corporate and value in (None, "unknown") and says_tax(said, key)):
            continue
        alike = abs(t["amount"] + t.get("bank_fee", 0) - amount) * 10 <= abs(amount)
        if corporate and not says_tax(said, key) and (not alike or any(says_tax(said, k) for k in ("법인세", "지방소득세"))):
            continue
        if -early <= (date.fromisoformat(t["event_date"]) - due).days <= late:
            rows.append(t)
    return rows


def _parts(plan: Row, amount: int, snapshot: Row, used: set[str], paid_for: dict[str, dict[str, str]]) -> list[Row]:
    """Money to or from the company a plan names that no invoice explains yet: parts of the plan, as far as they fit in."""
    due, told, whose = date.fromisoformat(plan["date"]), korean_time(plan.get("said_at") or ""), trade_name(plan["party"])
    parts, rest = [], abs(amount)
    for t in snapshot["bank"]:
        at = t["at"] or ""
        if (t["id"] in used or t["amount"] * amount <= 0 or paid_for.get(t["id"]) or trade_name(t["party"]) != whose or abs(t["amount"]) - t.get("bank_fee", 0) > rest
                or (t.get("bank_nature") or {}).get("value") not in (None, "unknown", "invoice_settlement") or not -31 <= (date.fromisoformat(t["event_date"]) - due).days <= 30
                or (at < told[:len(at)] if len(at) > 10 else t["event_date"] <= told[:10])):
            continue
        parts.append(t)
        rest -= abs(t["amount"]) - t.get("bank_fee", 0)  # The bank's fee is no part of the price.
    if parts or _in_the_books(snapshot, plan["party"]):
        return parts
    # A plan that names no company is shown by rows of the only payee who got exactly its amount, as one such row would show it.
    groups = defaultdict(list)
    for t in snapshot["bank"]:
        if (t["id"] not in used and t["amount"] * amount > 0 and not paid_for.get(t["id"]) and (t.get("bank_nature") or {}).get("value") in (None, "unknown", "invoice_settlement")
                and abs((date.fromisoformat(t["event_date"]) - due).days) <= 7 and _since(t, told)):
            groups[trade_name(t["party"])].append(t)
    whole = [rows for rows in groups.values() if len(rows) > 1 and sum(abs(t["amount"]) - t.get("bank_fee", 0) for t in rows) == abs(amount)]
    return whole[0] if len(whole) == 1 else []


def _instalments(snapshot: Row, balances: Row, gone: dict[str, str]) -> dict[str, tuple[int, Row, list[str]]]:
    """Plans that each stand for a part of one linked invoice: what is left of each, the invoice, and the proof.

    The earliest is paid first. If the invoice was cancelled, the parts are of the one that took its place.
    """
    parties = [p for side in ("receivable", "payable") for p in balances[side]["parties"]]
    lines, moved = {i["id"]: i for p in parties for i in p["invoices"]}, {t["id"]: t for t in snapshot["bank"]}
    groups, left = defaultdict(list), {}
    size = lambda f: f.get("supply", f.get("amount")) + f.get("tax", 0)
    for f in snapshot["facts"]:
        if f["type"] in PLANS and f.get("link") in lines:
            groups[f["link"]].append(f)
    for ident, group in groups.items():
        whole, planned = lines[ident], sum(map(size, group))
        if planned > whole["total"] or len(group) == 1 and planned == whole["total"]:
            continue
        old, whole = whole, ident in gone and _instead(ident, parties, gone) or whole
        order, open_ = sorted(group, key=lambda f: (f["date"], f["id"])), {f["id"]: size(f) for f in group}
        paid = {p["id"]: p for i in (old, whole) for p in i["payments"] if p["id"] in moved}  # Money that moved, not a credit or a lower price.
        for p in sorted(paid.values(), key=lambda p: (moved[p["id"]].get("at") or p["date"], p["id"])):
            rest = p["amount"]
            for f in order:
                if _since(moved[p["id"]], korean_time(f.get("said_at") or "")):  # Paid before this part was told, it is no part of it.
                    take = min(rest, open_[f["id"]])
                    open_[f["id"]] -= take
                    rest -= take
        over = sum(open_.values()) - max(0, whole["open"])
        for f in order:
            cut = min(open_[f["id"]], max(0, over))
            over -= cut
            left[f["id"]] = open_[f["id"]] - cut, whole, list(dict.fromkeys([whole["id"], *(x for i in (whole, old) for p in i["payments"] for x in (p["id"], *p.get("via", ()))), *([old["id"]] if old is not whole else [])]))
    return left


def _maybe(plan: Row, amount: int, snapshot: Row, used: set[str], paid_for: dict[str, dict[str, str]]) -> Row | None:
    """The only row that may be this plan with another amount: near its day, within a tenth, for nothing but new bills.

    It is shown beside the plan as a question. No figure changes on it.
    """
    due, told, arrived = date.fromisoformat(plan["date"]), korean_time(plan.get("said_at") or ""), _arrived(snapshot, plan)
    like = [t for t in snapshot["bank"] if t["id"] not in used and t["amount"] * amount > 0 and abs(t["amount"] - amount) * 10 <= abs(amount)
            and t["event_date"] >= told[:10] and abs((date.fromisoformat(t["event_date"]) - due).days) <= 7
            and paid_for.get(t["id"]) and set(paid_for[t["id"]]) <= arrived]
    return dict(id=like[0]["id"], date=like[0]["event_date"], party=like[0]["party"], amount=like[0]["amount"]) if len(like) == 1 else None


def _carried_out(plan: Row, amount: int, snapshot: Row, used: set[str], paid_for: dict[str, dict[str, str]], by_hand: dict[str, set[str]]) -> str | None:
    """The one bank row that shows this plan was carried out.

    The payee must fit. A plan that names no known company, such as 'a used server', may instead be shown by the
    only row of that amount whose use nobody has explained otherwise. Money that moved before the owner spoke is
    something else, and so is money that paid another company's bill, or that a person gave to another bill than the plan's.
    paid_for holds the bills each row paid, with their companies.
    """
    due, told = date.fromisoformat(plan["date"]), plan.get("said_at") or ""
    day = local_day(told)
    clock = korean_time(told)
    companies = {trade_name(_company(snapshot, t)) for t in snapshot["transactions"] if t["kind"] == "invoice"}
    companies |= {trade_name(f["party"]) for f in snapshot["facts"] if f["type"] == "opening_balance" and f["balance_type"] in ("receivable", "payable")}
    whose = trade_name(plan["party"])
    # Banks cut names short, but two companies of the books that share a beginning are two.
    same = lambda who: trade_name(who) == whose or _alike(who, plan["party"]) and not {trade_name(who), whose} <= companies
    fits = lambda t: same(t["party"]) or trade_name(t["party"]) not in companies and same(t["counterparty"])
    near = [t for t in snapshot["bank"] if t["id"] not in used and abs((date.fromisoformat(t["event_date"]) - due).days) <= 7
            and (t["event_date"] > day or t["event_date"] == day and not (len(at := t["at"] or "") > 10 and at < clock[:len(at)]))]
    near.sort(key=lambda t: (abs((date.fromisoformat(t["event_date"]) - due).days), t["event_date"], t["id"]))
    if plan.get("note") == "card_bill":  # The final bill may differ a little from what was announced.
        near = [t for t in near if amount < 0 and (t.get("bank_nature") or {}).get("value") == "card_bill" and any(card_uses.same_issuer(plan["party"], t[k]) for k in ("party", "counterparty"))]
        return near[0]["id"] if near else None
    if amount < 0 and any(k in whose for k in PLAN_USES):
        return None  # Only money whose use is that tax pays it: see _tax_money.
    # A recorded fee is known to be no part of the price; without one the usual fee may be inside, and on a large sum any small one.
    fee = lambda t: 0 if amount > 0 or t.get("bank_fee") else amount - t["amount"]
    near = [t for t in near if t["amount"] + (t.get("bank_fee", 0) if amount < 0 else 0) == amount or fee(t) == WIRE_FEE or 0 < fee(t) <= MOST_FEE and -amount >= LARGE]

    def meant(t: Row) -> bool:
        if plan.get("link") and by_hand.get(t["id"]):
            return plan["link"] in by_hand[t["id"]]
        bills = paid_for.get(t["id"], {})
        return not bills or plan.get("link") in bills or any(same(who) for who in bills.values())
    # Money whose payee is a representative, but which paid the bill of the plan's company, is that company's.
    named = [t for t in near if (fits(t) or any(same(who) for who in paid_for.get(t["id"], {}).values())) and meant(t)]
    if named:
        return named[0]["id"]
    if _in_the_books(snapshot, plan["party"]):
        return None
    # A bill that came after the owner spoke may be the plan's own; money for an older one is something else.
    arrived = _arrived(snapshot, plan)
    linked = lambda t: not plan.get("link") or not by_hand.get(t["id"]) or plan["link"] in by_hand[t["id"]]
    free = [t for t in near if set(paid_for.get(t["id"], ())) <= arrived and linked(t) and (t.get("bank_nature") or {}).get("value") in (None, "unknown", "invoice_settlement")]
    return free[0]["id"] if len(free) == 1 else None


def _balances(snapshot: Row, cut: date) -> Row:
    opening = [dict(f, direction=f["balance_type"]) for f in snapshot["facts"]
               if f["type"] == "opening_balance" and f["balance_type"] in ("receivable", "payable")]
    latest = {side: max(f["date"] for f in opening if f["balance_type"] == side) for side in {f["balance_type"] for f in opening}}
    return open_balances(snapshot["transactions"], snapshot["allocations"], cut, [f for f in opening if f["date"] == latest[f["balance_type"]]],
                         snapshot["whose"], {{"receivable": "sale", "payable": "purchase"}[k]: date.fromisoformat(v) for k, v in latest.items()}, snapshot["companies"])


def _invoices(balances: Row) -> list[Row]:
    result = []
    for side, sign in (("receivable", 1), ("payable", -1)):
        parties = balances[side]["parties"]
        history = []
        for p in parties:
            for line in p["invoices"]:
                payments = line["payments"]
                if (line["open"] or not line["date"] or not payments or line.get("refund")
                        or any(x["how"] in ("amendment", "reduction", "card") for x in payments)):
                    continue
                lag = (date.fromisoformat(max(x["date"] for x in payments)) - date.fromisoformat(line["date"])).days
                if lag >= 0:
                    history.append((p, lag, [line["id"], *(x["id"] for x in payments)]))
        for p in parties:
            own = [h for h in history if h[0] is p]
            sample = own or history
            for line in p["invoices"]:
                if line["open"] <= 0:
                    continue
                ids = [line["id"], *(i for x in line["payments"] for i in (x["id"], *x.get("via", ())))]
                due, why = None, "계산서 날짜가 없어요."
                if line["date"]:
                    lag = _median([h[1] for h in sample]) if sample else 30
                    due = (date.fromisoformat(line["date"]) + timedelta(lag)).isoformat()
                    why = (f"{'거래처' if own else '같은 입출금 방향'} 결제 기간 중앙값 {lag}일"
                           if sample else "결제 이력이 없어 계산서 날짜에서 30일 후로 추정했어요.")
                    ids.extend(i for h in sample for i in h[2])
                result.append(dict(date=due, party=p["party"], amount=sign * line["open"], basis="invoice",
                                   confidence="estimated" if due else "unknown", ids=ids, why=why))
    return result


def _daily_debits(bank: list[Row], cut: date, end: date) -> list[Row]:
    last = cut.year * 12 + cut.month - 1 - int(cut.day < monthrange(cut.year, cut.month)[1])
    totals = [0, 0, 0]
    ids = []
    for t in bank:
        if (t.get("bank_nature") or {}).get("value") != "debit_card" or t["amount"] >= 0:
            continue
        day = date.fromisoformat(t["event_date"])
        age = last - (day.year * 12 + day.month - 1)
        if 0 <= age < 3:
            totals[age] += t["gross"]
            ids.append(t["id"])
    if not all(totals):
        return []
    items = []
    for n in range(1, (end - cut).days + 1):
        day = cut + timedelta(n)
        count = monthrange(day.year, day.month)[1]
        # Give the final remainder days one extra won, preserving ordered bounds.
        low, amount, high = [-((value + day.day - 1) // count) for value in sorted(totals, reverse=True)]
        items.append(dict(date=day.isoformat(), party=EVERYDAY, amount=amount, low=low, high=high,
                          basis="recurring", confidence="estimated", ids=ids, why="최근 온전한 3개월 체크카드 월 합계 중앙값을 일별로 나눴어요."))
    return items


def _recurring(bank: list[Row], cut: date, end: date) -> list[Row]:
    groups = defaultdict(lambda: defaultdict(list))
    for t in bank:
        nature = (t.get("bank_nature") or {}).get("value")
        if t["amount"] >= 0 or not nature or nature in ("unknown", "invoice_settlement", "owner_related", "vat", "other_tax", "debit_card"):
            continue
        day = date.fromisoformat(t["event_date"])
        groups[trade_name(t["party"]), nature][day.year * 12 + day.month - 1].append(t)
    items = _daily_debits(bank, cut, end)
    current = cut.year * 12 + cut.month - 1
    for (name, nature), months in groups.items():
        last = current - 1 if {current-3, current-2, current-1} <= months.keys() else current
        if not name or not {last-2, last-1, last} <= months.keys():
            continue
        sample = [months[m] for m in range(last-2, last+1)]
        amounts = [sum(t["gross"] for t in group) for group in sample]
        typical = _median([int(group[-1]["event_date"][-2:]) for group in sample])
        ids = [t["id"] for group in sample for t in group]
        monthly_tax = nature in ("withholding_tax", "social_insurance")
        for month in range(last + 1, end.year * 12 + end.month):
            year, index = divmod(month, 12)
            due = date(year, index + 1, min(typical, monthrange(year, index + 1)[1]))
            paid = months.get(month, [])
            if paid and len(paid) >= _median([len(group) for group in sample]):
                continue
            spent = sum(t["gross"] for t in paid)
            remaining = _median(amounts) - spent
            if remaining <= 0 or (cut - due).days > 5:
                continue
            due = max(due, cut + timedelta(1))
            if due <= end:
                items.append(dict(date=due.isoformat(), party=sample[-1][-1]["party"], amount=-remaining,
                                  low=spent-max(amounts), high=min(0, spent-min(amounts)),
                                  basis="tax" if monthly_tax else "recurring", confidence="estimated",
                                  ids=ids + [t["id"] for t in paid], why="최근 3개월 월 합계와 출금일 중앙값에서 이번 달 지급분 차감"))
    return items


def forecast(books: Row, balances: Row | None, as_of: date, days: int, taxes: Sequence[Row] = ()) -> Row:
    """Signed KRW; tax inputs are positive dues. Day one is tomorrow."""
    return _project(_snapshot(books, as_of), balances, as_of, days, taxes)


def _project(snapshot: Row, balances: Row | None, as_of: date, days: int, taxes: Sequence[Row]) -> Row:
    start = _cash(snapshot, as_of)
    if not balances or balances.get("as_of") != start["date"]:
        balances = _balances(snapshot, as_of)
    end = as_of + timedelta(days)
    items = _invoices(balances) + _recurring(snapshot["bank"], as_of, end)
    used: set[str] = set()
    billed: set[str] = set()  # Invoices that a plan already stands for.
    billed_by = {t["id"]: _company(snapshot, t) for t in snapshot["transactions"] if t["kind"] == "invoice"}
    paid_for, by_hand = defaultdict(dict), defaultdict(set)
    for a in snapshot["allocations"]:
        by_hand[a["bank_id"]].add(a["invoice_id"])
        paid_for[a["bank_id"]][a["invoice_id"]] = billed_by.get(a["invoice_id"], "")
    for side in ("receivable", "payable"):
        for party in balances[side]["parties"]:
            for i, p in ((i, p) for i in party["invoices"] for p in i["payments"]):
                paid_for[p["id"]][i["id"]] = party["party"]
    # Taxes come first, so that a plan of the owner replaces the tax it names.
    supplied = {(str(t["date"])[:7], trade_name(t["label"])) for t in taxes}
    items = [i for i in items if i["basis"] != "tax" or (i["date"][:7], trade_name(i["party"])) not in supplied]
    proof: set[str] = set()  # Payments that are why a tax is no longer due.
    for tax in taxes:
        if tax["amount"] == 0:
            proof.update(tax["ids"])
            continue
        late = str(tax["date"]) <= start["date"]  # Due today or not seen in the bank yet: still to be paid.
        items.append(dict(date=(as_of + timedelta(1)).isoformat() if late else str(tax["date"]), due=str(tax["date"]) if late else None, party=tax["label"],
                          amount=None if tax["amount"] is None else -strict_money(tax["amount"]), basis="tax", confidence=tax["status"], ids=tax["ids"],
                          why="납부 예정액을 알 수 없어요." if tax["amount"] is None else "제공된 세금 납부 일정"))
    names_tax = lambda f: any(k in trade_name(f["party"]) for k in PLAN_USES)
    alike = Counter(i["amount"] for i in items if i["basis"] == "invoice")  # Before any plan took its bill: two of one amount stay two.
    gone = taken_back(balances)
    instalments = _instalments(snapshot, balances, gone)

    def same_tax(item: Row, f: Row) -> bool:
        """The computed tax that the owner's plan is about, whatever its amount."""
        label, told = trade_name(item["party"]).replace("부가가치세", "부가세"), trade_name(f["party"]).replace("부가가치세", "부가세")
        return (item["basis"] == "tax" and names_tax(f) and (label in told or told in label) and bool(item["date"])
                and abs((date.fromisoformat(item.get("due") or item["date"]) - date.fromisoformat(f["due"] if f.get("due") else f["date"])).days) <= 31)
    for f in sorted((f for f in snapshot["facts"] if f["type"] in PLANS), key=lambda f: (not f.get("link"), not _in_the_books(snapshot, f["party"]), f["date"], f["id"])):
        # A plan that names its company goes first: what it takes cannot be meant by one that names none.
        amount = strict_money(f.get("supply", f.get("amount"))) + strict_money(f.get("tax", 0))
        if f["type"] == "planned_payment":
            amount = -amount
        shares, other = None, []
        if f["id"] in instalments:
            rest, bill, why = instalments[f["id"]]
            billed.add(bill["id"])
            used.update(why)
            if not rest:
                used.update([bill["id"], f["id"]])
                continue
            amount = rest if amount > 0 else -rest
        else:
            shares = _tax_money(f, amount, snapshot, used)
            if shares:
                used.update(t["id"] for t in shares)
                whole, amount = amount, amount - sum(t["amount"] + t.get("bank_fee", 0) for t in shares)
                if amount * 10 >= whole:  # What was filed differs a little from what was planned.
                    items = [i for i in items if not same_tax(i, f)]  # The estimate of a tax that is paid is over too.
                    used.add(f["id"])  # This plan is why.
                    continue
            elif shares is None and f.get("note") != "card_bill" and not f.get("link"):
                exact = _carried_out(f, amount, snapshot, used, paid_for, by_hand)
                if not exact and not _bill_of(f, amount, snapshot, balances, billed, gone) and (shares := _parts(f, amount, snapshot, used, paid_for)):
                    used.update(t["id"] for t in shares)
                    amount -= sum(t["amount"] + (t.get("bank_fee", 0) if amount < 0 else 0) for t in shares)
                    if not amount:
                        used.add(f["id"])
                        continue
            linked = f.get("link") and _bill_of(f, amount, snapshot, balances, billed, gone)
            if not linked and (shown := _carried_out(f, amount, snapshot, used, paid_for, by_hand)):
                used.update([f["id"], shown])  # On its day, late, or a few days early.
                billed.update(paid_for.get(shown, {}))  # Its invoice cannot stand for another plan.
                continue
            # Money of this amount that went to another bill is why the plan still stands.
            other = [] if names_tax(f) or _in_the_books(snapshot, f["party"]) else [x for b in snapshot["bank"] if b["amount"] == amount and b["id"] not in used and paid_for.get(b["id"])
                     and abs((date.fromisoformat(b["event_date"]) - date.fromisoformat(f["date"])).days) <= 7 for x in (b["id"], *paid_for[b["id"]])]
            bill = _bill_of(f, amount, snapshot, balances, billed, gone) if f.get("note") != "card_bill" and not names_tax(f) else None
            if bill:
                billed.add(bill["id"])
                if bill["open"] <= 0:
                    used.update([f["id"], bill["id"], *(p["id"] for p in bill["payments"])])  # Paid late or in parts.
                    continue
                used.update(p["id"] for p in bill["payments"])  # Spent on this plan, though not enough.
                amount = bill["open"] if amount > 0 else -bill["open"]
        if f["date"] <= start["date"]:
            # The day has come, but the plan stands until the bank shows the money or a month goes by.
            if (as_of - date.fromisoformat(f["date"])).days > 30:
                continue
            f = dict(f, due=f["date"], date=(as_of + timedelta(1)).isoformat())
        told = trade_name(f["party"]).replace("부가가치세", "부가세")
        covers = {}
        if f["id"] in instalments:  # It stands for its part only; the rest of the invoice stays.
            covers[bill["id"]] = abs(amount)
            for i in [i for i in items if i["basis"] == "invoice" and i["ids"][0] == bill["id"]]:
                i["amount"] -= amount
                i["ids"] = [*i["ids"], f["id"]]
                if not i["amount"]:
                    items.remove(i)
        matches = [] if covers else [i for i in items if i["basis"] == "invoice" and i["ids"][0] == bill["id"]] if bill else [
            i for i in items if same_tax(i, f) or i["basis"] != "owner" and i["amount"] == amount
            and (trade_name(i["party"]) == told or i["basis"] == "tax" and trade_name(i["party"]) in told)]
        if not matches and not bill and not names_tax(f) and not _in_the_books(snapshot, f["party"]):
            # The plan names no company in the books: the only open bill of that amount is what it is about.
            same = [i for i in items if i["basis"] == "invoice" and i["amount"] == amount]
            matches = same if len(same) == alike[amount] == 1 else []
        ids, replaces = [f["id"], *(t["id"] for t in shares or ()), *other, *(instalments[f["id"]][2] if f["id"] in instalments else [])], []
        if matches:
            closest = min(matches, key=lambda i: (f.get("link") != i["ids"][0],
                          abs((date.fromisoformat(i["date"]) - date.fromisoformat(f["date"])).days) if i["date"] else days+1))
            items.remove(closest)
            ids.extend(closest["ids"])
            replaces = closest["ids"] if closest["basis"] != "tax" else []  # The bills a tax cites are still to be paid.
        items.append(dict(date=f["date"], party=f["party"], amount=amount, basis="owner",
                          confidence="estimated", ids=ids, replaces=replaces, covers=covers, due=f.get("due"), why="대표가 알려 준 입출금 계획",
                          maybe=None if bill or matches or names_tax(f) else _maybe(dict(f, date=f.get("due") or f["date"]), amount, snapshot, used, paid_for)))
    scheduled = sorted((i for i in items if i["date"] and start["date"] < i["date"] <= end.isoformat()),
                       key=lambda i: i["date"])
    daily = defaultdict(list)
    for item in scheduled:
        daily[item["date"]].append(item)
    path = []
    balance = low = high = start["balance"]
    ids, reason = dict.fromkeys([*start["ids"], *sorted(used | proof)]), start["reason"]
    shortfall, sure = None, start["balance"]  # What is certain keeps running when one amount is unknown.
    for offset in range(days + 1):
        day = (as_of + timedelta(offset)).isoformat()
        for item in daily[day]:
            ids.update(dict.fromkeys(item["ids"]))
            if sure is not None:
                sure += item["amount"] or 0
            if item["amount"] is None:
                balance = low = high = None
                reason = item["why"]
            elif balance is not None:
                balance += item["amount"]
                low += item.get("low", item["amount"])
                high += item.get("high", item["amount"])
        sources = list(ids)
        if sure is not None and sure < 0 and shortfall is None:
            shortfall = dict(date=day, amount=-sure, ids=sources)
        if offset:
            path.append(dict(date=day, balance=balance, low=low, high=high, ids=sources, reason=reason,
                             status="unknown" if balance is None else "estimated"))
    return dict(start=start, days=path, items=scheduled, carried=sorted(used | proof), shortfall=shortfall,
                overdue=[i for i in items if i["date"] and i["date"] <= start["date"]],
                undated=[i for i in items if not i["date"]])


HORIZONS = (7, 14, 30, 60)
PULL = 2               # Two imaginary bills at the 30-day average keep a short history from sounding certain.
FAMILIAR = 3           # Below this many paid bills, a party is judged by everybody's history.


def _chance(lags: list[int], age: int, days: int) -> float:
    """Of the bills that waited longer than this one has, how many were paid within the next days."""
    usual = 1 - exp(-days / 30)
    return (sum(age < lag <= age + days for lag in lags) + PULL * usual) / (sum(lag > age for lag in lags) + PULL)


def _basis(snapshot: Row, cut: date) -> Row:
    """What the expected balance is built from, all known on the cut day."""
    balances = _balances(snapshot, cut)
    lags, opened = {}, {}
    for side in ("receivable", "payable"):
        paid = [(p["key"], (date.fromisoformat(max(x["date"] for x in i["payments"])) - date.fromisoformat(i["date"])).days)
                for p in balances[side]["parties"] for i in p["invoices"]
                if i["date"] and i["payments"] and not i["open"] and not i.get("refund")
                and all(x["how"] not in ("amendment", "reduction", "card") for x in i["payments"])]
        lags[side] = [(key, lag) for key, lag in paid if lag >= 0]
        opened[side] = [(p["key"], i) for p in balances[side]["parties"] for i in p["invoices"] if i["open"] > 0]
    settled = [t for t in snapshot["bank"] if (t.get("bank_nature") or {}).get("value") == "invoice_settlement"]
    came = sum(t["gross"] for t in settled if t["amount"] > 0)
    went = sum(t["gross"] for t in settled if t["amount"] < 0)
    ids = [x for side in ("receivable", "payable") for p in balances[side]["parties"] for i in p["invoices"]
           for x in (i["id"], *(k for q in i["payments"] for k in (q["id"], *q.get("via", ()))))] + [t["id"] for t in settled]
    months = [0, 0, 0]
    for t in snapshot["bank"]:
        age = (cut - date.fromisoformat(t["event_date"])).days
        use = (t.get("bank_nature") or {}).get("value")
        if t["amount"] < 0 and age < 90 and use not in (None, "unknown", "invoice_settlement", "owner_related", "vat", "own_transfer"):
            months[age // 30] += t["gross"]
            ids.append(t["id"])
    return dict(lags=lags, open=opened, supplier_share=min(1.0, went / came) if came else 0.7, monthly=sorted(months)[1],
                ids=list(dict.fromkeys(ids)))


def _expected(start: int, basis: Row, cut: date, days: int, skip: frozenset[str] = frozenset(), covered: Mapping[str, int] = {}) -> int:
    """Dates of single bills cannot be known two weeks ahead, so they enter gradually from day 14 to day 30.

    A reseller pays suppliers out of what customers pay: money in brings its usual share out,
    even when the supplier's bill has not arrived.
    """
    flow = {}
    for side in ("receivable", "payable"):
        everybody = [lag for _, lag in basis["lags"][side]]
        flow[side] = 0.0
        for key, line in basis["open"][side]:
            still = line["open"] - covered.get(line["id"], 0)  # Less what the owner scheduled.
            if line["id"] in skip or still <= 0:
                continue
            own = [lag for k, lag in basis["lags"][side] if k == key]
            age = max(0, (cut - date.fromisoformat(line["date"])).days) if line["date"] else 90
            flow[side] += still * _chance(own if len(own) >= FAMILIAR else everybody, age, days)
    weight = min(1.0, max(0.0, (days - 14) / 16))
    net = flow["receivable"] - max(basis["supplier_share"] * flow["receivable"], flow["payable"])
    return round(start + weight * net - basis["monthly"] * days / 30)


def _misses(books: Row, as_of: date, weeks: int = 40) -> dict[int, list[int]]:
    """How far the same method was off in this company's own past, by horizon."""
    first = min((t["event_date"] for t in books["transactions"] if t["kind"] == "bank" and t.get("currency", "KRW") == "KRW"), default=as_of.isoformat())
    misses: dict[int, list[int]] = {h: [] for h in HORIZONS}
    for n in range(1, weeks + 1):
        cut = as_of - timedelta(7 * n)
        if (cut - date.fromisoformat(first)).days < 30:
            break
        frozen = _snapshot(books, cut, replay=True)
        start = _cash(frozen, cut)["balance"]
        if start is None:
            continue
        basis = _basis(frozen, cut)
        for h in HORIZONS:
            if cut + timedelta(h) <= as_of:
                actual = _cash(_snapshot(books, cut + timedelta(h), replay=True, cash_only=True), cut + timedelta(h))["balance"]
                if actual is not None:
                    misses[h].append(abs(actual - _expected(start, basis, cut, h)))
    return misses


def _spread(misses: dict[int, list[int]], days: int, share: float = 0.8) -> int | None:
    """Half width that held the wanted share of past misses, rounded against us. A longer horizon is never narrower."""
    widths = []
    for h in HORIZONS:
        past = sorted(misses[h])
        if len(past) >= 8:
            widths.append(past[min(len(past) - 1, ceil((len(past) + 1) * share) - 1)])
        if h >= days:
            break
    return max(widths) if widths else None


def outlook(books: Row, as_of: date, days: int = 60, taxes: Sequence[Row] = (), misses: dict[int, list[int]] | None = None) -> Row:
    """Expected balance with its usual error, beside the days that known plans alone would run short."""
    snapshot = _snapshot(books, as_of)
    start = _cash(snapshot, as_of)
    if start["balance"] is None:
        return dict(start=start, points=[], known=[], shortfall=None, uncertain=start["reason"], reason=start["reason"], carried=[], unplanned=None)
    basis = _basis(snapshot, as_of)
    misses = _misses(books, as_of) if misses is None else misses
    end = (as_of + timedelta(days)).isoformat()
    # All plans are read whatever the horizon, or the same bill would count today and be gone on a longer view.
    far = max([days, 366, *((date.fromisoformat(f["date"]) - as_of).days for f in snapshot["facts"] if f["type"] in PLANS)])
    plan = _project(snapshot, None, as_of, far, taxes)
    schedule = [i for i in plan["items"] if i["basis"] == "owner" or i["basis"] == "tax" and i["party"] in {t["label"] for t in taxes}]
    # A plan replaces the bill it names. A tax only cites its bills; they are still to be paid.
    skip = frozenset(x for i in schedule for x in i.get("replaces", ()))
    covered: Counter[str] = Counter()
    for i in schedule:
        covered.update(i.get("covers") or {})
    replaced = [x for i in schedule if i["basis"] == "owner" and len(i["ids"]) > 1 for x in i["ids"]]
    known = [i for i in schedule if i["date"] <= end]
    points = []
    for h in sorted({h for h in HORIZONS if h <= days} | {days}):
        until = (as_of + timedelta(h)).isoformat()
        coming = [i for i in known if i["date"] <= until]
        ids = list(dict.fromkeys([*start["ids"], *plan["carried"], *basis["ids"], *replaced, *(x for i in coming for x in i["ids"])]))
        # One amount nobody knows makes the sum unknown, not smaller.
        blind = next((i["why"] for i in coming if i["amount"] is None), None)
        planned = None if blind else sum(i["amount"] for i in coming)
        likely = None if planned is None else _expected(start["balance"], basis, as_of, h, skip, covered) + planned
        spread = None if likely is None else _spread(misses, h)
        points.append(dict(date=until, days=h, likely=likely, low=None if spread is None else likely - spread,
                           high=None if spread is None else likely + spread, planned=planned, ids=ids, reason=blind))
    balance, ids, uncertain = start["balance"], list(dict.fromkeys([*start["ids"], *plan["carried"]])), None
    shortfall = dict(date=as_of.isoformat(), amount=-balance, ids=list(ids)) if balance < 0 else None
    for when, today in groupby(sorted(known, key=lambda i: i["date"]), key=lambda i: i["date"]):
        for item in today:
            ids.extend(item["ids"])
            uncertain = item["why"] if item["amount"] is None else uncertain
            balance += item["amount"] or 0
        # Nobody knows the order within a day, so only its end counts.
        if balance < 0 and shortfall is None:
            shortfall = dict(date=when, amount=-balance, ids=list(dict.fromkeys(ids)))
    return dict(start=start, points=points, known=known, carried=plan["carried"], shortfall=shortfall, uncertain=uncertain, reason=None,
                unplanned=_unplanned(start["balance"], [i for i in schedule if i["date"] <= (as_of + timedelta(HORIZONS[-1])).isoformat()], basis["open"]["payable"], skip, covered))


def _unplanned(balance: int, known: list[Row], debts: list[tuple[str, Row]], skip: frozenset[str], covered: Mapping[str, int]) -> Row | None:
    """What is owed to suppliers without a day to pay it: no shortage counts it, so it is told beside them."""
    rest = [(i["id"], i["open"] - covered.get(i["id"], 0)) for _, i in debts if i["id"] not in skip and i["open"] > covered.get(i["id"], 0)]
    if not rest:
        return None
    amount, moves = sum(a for _, a in rest), [i["amount"] for i in known]
    return dict(amount=amount, ids=[i for i, _ in rest], left_now=balance - amount, left_after=None if None in moves else balance + sum(moves) - amount)


def debts_said(debts: Row | None) -> str:
    """One sentence on what the shortage leaves out, the same wherever a shortage is told."""
    if not debts:
        return ""
    left = lambda n: f"{abs(n):,}원 {'모자랍니다' if n < 0 else '남습니다'}"
    after = "" if debts["left_after"] is None else f". 알려진 일정대로 들어오고 나간 뒤 모두 내면 {left(debts['left_after'])}"
    return f"모자라는 날 계산에는 지급일을 모르는 줄 돈 {debts['amount']:,}원을 넣지 않았습니다. 지금 통장으로 모두 내면 {left(debts['left_now'])}{after}."


def backtest(books: Row, cuts: Sequence[date], horizons: Sequence[int]) -> Row:
    """Compare absolute KRW errors only inside observed bank history."""
    rows, evidence = [], {}
    through = max((t["event_date"] for t in books["transactions"]
                   if t["kind"] == "bank" and t.get("state") != "CANCELLED" and t.get("currency", "KRW") == "KRW"), default="")
    for cut in cuts:
        frozen = _snapshot(books, cut, replay=True)
        start = _cash(frozen, cut)
        basis = _basis(frozen, cut)
        misses = _misses(books, cut) if start["balance"] is not None else {h: [] for h in HORIZONS}
        baseline, actual_ids = start["balance"], {}
        for horizon in horizons:
            target = cut + timedelta(horizon)
            actual = _cash(_snapshot(books, target, replay=True, cash_only=True), target)
            observed = actual["balance"] if target.isoformat() <= through else None
            if observed is not None:
                actual_ids.update(dict.fromkeys(actual["ids"]))
            guess = None if baseline is None else _expected(baseline, basis, cut, horizon)
            spread = _spread(misses, horizon)
            error = flat = closer = held = None
            reason = start["reason"] or actual["reason"] or "해당 날짜까지의 통장 자료가 없어요."
            if observed is not None and guess is not None:
                error, flat = abs(guess - observed), abs(baseline - observed)
                closer = "forecast" if error < flat else "baseline" if flat < error else "tie"
                held = None if spread is None else error <= spread
                reason = None
            rows.append(dict(cut=cut.isoformat(), horizon=horizon, forecast=guess, baseline=baseline, actual=observed,
                             forecast_error=error, baseline_error=flat, closer=closer, spread=spread, held=held, reason=reason))
        evidence[cut.isoformat()] = dict(forecast=list(dict.fromkeys([*start["ids"], *basis["ids"]])), actual=list(actual_ids))
    return dict(rows=rows, ids=evidence, totals=_totals(rows),
                by_horizon={h: _totals([r for r in rows if r["horizon"] == h]) for h in horizons})


def _totals(rows: list[Row]) -> Row:
    scored = [r for r in rows if r["closer"]]
    totals: Row = {key: sum(r["closer"] == key for r in scored) for key in ("forecast", "baseline", "tie")}
    totals.update({key: sum(r[key] for r in scored) if scored else None for key in ("forecast_error", "baseline_error")})
    judged = [r["held"] for r in scored if r.get("held") is not None]
    totals.update(held=sum(judged), judged=len(judged))
    totals.update(scored=len(scored), unknown=len(rows)-len(scored), reason=None if scored else "비교할 잔액이 없어요.")
    return totals
