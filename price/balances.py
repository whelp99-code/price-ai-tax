"""What is owed today, by party. A provisional reading that never writes.

A party's balance is its invoices less the money that moved, whichever invoice that
money paid. The pairing below only explains the total, and says how sure it is.
"""
from datetime import date, timedelta
from functools import lru_cache
from itertools import combinations

from .parties import Directory

Row = dict
SIDES = {"receipt": "sale", "payment": "purchase"}
FEES = (500,)          # Usual price of a transfer to another bank.
MOST_FEE = 1000        # No transfer of this bank cost more; on a large sum any such fee may be inside.
LARGE = 1_000_000
SHORT = 1000           # A customer who pays this little less kept the transfer fee.
LATE = 180             # Money this much before its invoice still pays it if nothing else can be meant.
AHEAD = 31             # Days an invoice may follow the money.
SEARCH = 14
SURE = {"allocated", "amendment", "reduction", "card", "exact", "fee", "combined"}


def _won(value) -> int:
    if type(value) is not int:
        raise ValueError("정수 원화 금액이 필요합니다.")
    return value


def _pay(line: Row, cash: Row, amount: int, how: str) -> None:
    how = "amount_only" if cash.get("guessed") and how != "allocated" else how
    line["settled"] += amount
    line["open"] -= amount
    cash["left"] -= amount
    line["payments"].append(dict(id=cash["id"], date=cash["event_date"], amount=amount, fee=cash["fee"], how=how, via=list(cash.get("via", ()))))


def _combination(lines: list[Row], target: int) -> list[Row]:
    """The one set of invoices that adds up to the money, or nothing."""
    options = [i for i in lines if 0 < i["open"] < target]
    if len(options) > SEARCH or sum(i["open"] for i in options) < target:
        return []
    found: list[Row] = []
    for size in range(2, len(options) + 1):
        for some in combinations(options, size):
            if sum(i["open"] for i in some) == target:
                if found:
                    return []
                found = list(some)
    return found


def _amounts(cash: Row, unusual: bool = False) -> list[tuple[int, int]]:
    """Money that may have reached the other side, with the fee that explains it. An unusual fee must fit one invoice exactly."""
    if cash["fee"] or cash["direction"] != "payment" or cash["transfer"] not in ("", "타행송금"):
        return [(cash["left"], cash["fee"])]
    rare = [f for f in range(100, MOST_FEE + 1, 100) if f not in FEES and cash["left"] - f >= LARGE] if unusual else []
    return [(cash["left"], 0), *((cash["left"] - f, f) for f in (*FEES, *rare) if cash["left"] > f)]


def _take(cash: Row, amount: int, fee: int) -> None:
    cash["left"], cash["fee"] = amount, fee


def _near(lines: list[Row], cash: Row, ahead: int = AHEAD) -> list[Row]:
    until = (date.fromisoformat(cash["event_date"]) + timedelta(ahead)).isoformat()
    return [i for i in lines if i["open"] > 0 and (i["date"] or "") <= until and not i.get("refund")]


@lru_cache(maxsize=1 << 14)
def _parts(amounts: tuple[int, ...], early: int, target: int) -> list[tuple[int, ...]]:
    """Up to two choices of two or more amounts that add up to the target, the first of them among the early ones."""
    rest = [sum(amounts[n:]) for n in range(len(amounts) + 1)]
    found: list[tuple[int, ...]] = []

    def walk(n: int, left: int, some: tuple[int, ...]) -> None:
        if not left:
            found.extend([some] * (len(some) > 1))
        elif 0 < left <= rest[n] and len(found) < 2 and (some or n < early):
            walk(n + 1, left - amounts[n], (*some, n))
            walk(n + 1, left, some)
    walk(0, target, ())
    return found[:2]


def _settle(lines: list[Row], money: list[Row]) -> None:
    for cash in money:
        for amount, fee in _amounts(cash, unusual=True):
            same = [i for i in _near(lines, cash) if i["open"] == amount]
            if same:
                _take(cash, amount, fee)
                _pay(same[0], cash, amount, "related" if cash.get("related") else "oldest" if len(same) > 1 else "fee" if fee else "exact")
                break
    for cash in money:
        for amount, fee in _amounts(cash) if cash["left"] else []:
            several = _combination(_near(lines, cash), amount)
            if several:
                _take(cash, amount, fee)
                for line in several:
                    _pay(line, cash, line["open"], "combined")
                break
    # A purchase paid in parts, the first before its invoice: debits that add up to it exactly, all with or all without a bank fee.
    for line in lines:
        if line["side"] == "purchase" and line["open"] > 0 and line["date"] and not line.get("refund"):
            fits = lambda c: c["direction"] == "payment" and 0 < c["left"] < line["open"] + MOST_FEE
            # Money sent while an older invoice of the same amount was open is for that one.
            older = [i["date"] or "" for i in lines if i is not line and i["open"] == line["open"] and not i.get("refund")]
            early = [c for c in money if fits(c) and c["event_date"] < line["date"] and _near([line], c) and not any(day <= c["event_date"] for day in older)]
            parts = [*early, *(c for c in money if fits(c) and 0 <= (date.fromisoformat(c["event_date"]) - date.fromisoformat(line["date"])).days <= LATE)] if early else []
            sets = []
            for fee in (0, *FEES) if len(parts) <= SEARCH else ():
                due = [next((x for x in _amounts(c) if x[1] == fee), (c["left"], c["fee"])) for c in parts]
                sets += [[(parts[n], *due[n]) for n in some] for some in _parts(tuple(a for a, _ in due), len(early), line["open"])
                         if not fee or any(due[n][0] != parts[n]["left"] for n in some)]
            for cash, amount, charge in sets[0] if len(sets) == 1 else ():
                _take(cash, amount, charge)
                _pay(line, cash, amount, "combined")
    charged = next((c["id"] for c in money if c["fee"] > 0), None)
    for cash in money:
        if not cash["left"]:
            continue
        # This party's other transfers show whether the bank took its fee from the same row.
        if not cash["fee"] and cash["transfer"] == "타행송금" and cash["direction"] == "payment" and charged and cash["left"] > FEES[0]:
            _take(cash, cash["left"] - FEES[0], FEES[0])
            cash["via"] = [charged, *(i["id"] for i in lines if any(p["id"] == charged for p in i["payments"]))]  # What shows this bank's fee.
        # A customer may pay before the invoice. Our own deposit is a whole transfer of a day when nothing was owed, said to
        # be for an invoice; what is left of a larger payment was sent by mistake and may come back.
        deposit = (cash.get("bank_nature") or {}).get("value") == "invoice_settlement" and cash["left"] + cash["fee"] == cash["gross"] and not _near(lines, cash, 0)
        for line in _near(lines, cash, AHEAD if deposit or cash["direction"] == "receipt" else 0):
            if cash["left"]:
                _pay(line, cash, min(line["open"], cash["left"]), "oldest")
    # Money sent beyond the invoices explains what the supplier sent back later.
    for back in (i for i in lines if i.get("refund") and i["open"]):
        for cash in money:
            if cash["left"] and cash["event_date"] <= back["date"]:
                _pay(back, cash, min(back["open"], cash["left"]), "returned")
    for line in lines:
        if line["payments"] and (line["side"] == "sale" or line.get("refund")) and 0 < line["open"] <= min(SHORT, line["total"] // 100):
            line["short"], line["open"] = line["open"], 0


def _state(line: Row) -> str:
    return "confirmed" if all(p["how"] in SURE for p in line["payments"]) and not line.get("short") else "estimated"


def _late(lines: list[Row], money: list[Row]) -> None:
    """Money left over that moved long before the only invoice of its amount: a deposit whose invoice came late.

    Where the company has another invoice or another transfer of that amount, as with a monthly fee, nobody can tell.
    The invoices stay open then, but as many transfers as there are such invoices were paid ahead: no cost of their own.
    """
    ahead: set[str] = set()
    for cash in [c for c in money if c["left"]]:
        fits = [(i, a, f) for a, f in _amounts(cash, unusual=True) for i in lines if i["open"] == a == i["total"] and i["date"] and not i.get("refund")
                and AHEAD < (date.fromisoformat(i["date"]) - date.fromisoformat(cash["event_date"])).days <= LATE]
        if len(fits) == 1 and sum(i["total"] == fits[0][1] for i in lines) == 1 and sum(c["gross"] == cash["gross"] for c in money) == 1:
            line, amount, fee = fits[0]
            _take(cash, amount, fee)
            _pay(line, cash, amount, "late")
        elif free := [i["id"] for i, _, _ in fits if i["id"] not in ahead]:
            ahead.add(free[0])
            cash["ahead_of"] = [i["id"] for i, _, _ in fits]


def open_balances(transactions: list[Row], allocations: list[Row], as_of: date, opening: list[Row],
                  identities: dict[str, Row] | None = None, opening_date: date | dict[str, date] | None = None, companies: list[Row] = ()) -> Row:
    """companies are invoices of any time that only say who is who.

    opening_date is one day, or a day for each side: an opening of what we owe says nothing about what is owed to us."""
    known, today = identities or {}, as_of.isoformat()
    dates = opening_date if isinstance(opening_date, dict) else dict.fromkeys(SIDES.values(), opening_date)
    start = {side: day.isoformat() if (day := dates.get(side)) else "" for side in SIDES.values()}
    books = {side: Directory([*transactions, *companies], known) for side in SIDES.values()}
    for t in companies:
        books[t["direction"]].add(t["counterparty"], known.get(t["id"]))
    accounts: dict[tuple[str, str], list[Row]] = {}
    lines, unclear, advances = {}, [], []

    def line(side: str, key: str, ident: str, day: str | None, amount: int) -> None:
        lines[ident] = dict(id=ident, date=day, total=amount, settled=0, open=amount, payments=[], side=side)
        accounts.setdefault((side, key), []).append(lines[ident])

    for n, row in enumerate(opening):
        side = {"receivable": "sale", "payable": "purchase"}[row["direction"]]
        line(side, books[side].add(row["party"], None), row.get("id") or f"opening:{n}", None, _won(row["amount"]))
    # Rows dated before the opening are already inside it.
    rows = sorted((t for t in transactions if t.get("state") != "CANCELLED" and t.get("currency", "KRW") == "KRW" and start[SIDES.get(t["direction"], t["direction"])] <= t["event_date"] <= today),
                  key=lambda t: (t["event_date"], t["id"]))
    amendments = []
    for t in rows:
        if t["kind"] == "invoice":
            key = books[t["direction"]].add(t["counterparty"], known.get(t["id"]))
            if _won(t["gross"]) < 0:
                amendments.append((key, t))
            else:
                line(t["direction"], key, t["id"], t["event_date"], t["gross"])
    money = {}
    for t in rows:
        if t["kind"] == "bank":
            fee = _won(t.get("bank_fee", 0))
            money[t["id"]] = dict(t, left=_won(t["gross"]) - fee, fee=fee, transfer=known.get(t["id"], {}).get("transfer", ""))
    before = {t["id"]: t for t in transactions if t["kind"] == "bank" and t.get("currency", "KRW") == "KRW" and t.get("state") != "CANCELLED" and t["event_date"] < start[SIDES[t["direction"]]]}
    past = {t["id"]: t for t in transactions if t["kind"] == "invoice" and t.get("currency", "KRW") == "KRW" and t["event_date"] < start[t["direction"]]}
    for link in allocations:
        cash, target = money.get(link["bank_id"]), lines.get(link["invoice_id"])
        if not cash and target and link["bank_id"] in before:
            # Paid before the opening for a bill after it: the bill is paid, and the money is not counted again.
            cash = dict(before[link["bank_id"]], left=link["amount"], fee=0, transfer="")
        if cash and not link.get("released_by"):
            if link["amount"] > cash["left"] or target and link["amount"] > target["open"]:
                raise ValueError("배분 금액 오류")
            if target:
                _pay(target, cash, link["amount"], "allocated")
                continue
            rest = link["amount"]
            if old := past.get(link["invoice_id"]):
                # That invoice is inside its company's opening balance, so the money pays the opening.
                side = books[old["direction"]]
                own = side.key(old["counterparty"], known.get(old["id"]))
                cash["via"] = [old["id"]]
                # Without a business number a like name may be the opening's; with one, only the same company is.
                like = [] if known.get(old["id"], {}).get("party_id") else side.find(old["counterparty"], known.get(old["id"]))
                for key in [own] if (old["direction"], own) in accounts else like if len(like) == 1 else []:
                    for item in accounts.get((old["direction"], key), []):
                        if item["date"] is None and rest and item["open"] > 0:
                            part = min(rest, item["open"])
                            _pay(item, cash, part, "allocated")
                            rest -= part
                cash["via"] = []
            if rest:
                cash["left"] -= rest
                advances.append(dict(id=cash["id"], party=cash["counterparty"], amount=rest, invoice_id=link["invoice_id"]))
    for t in rows:
        if (paid := t.get("card")) and paid["date"] <= today and (bill := lines.get(t["id"])) and bill["open"] == bill["total"]:
            cash = money.get(paid["id"]) or dict(id=paid["id"], event_date=paid["date"], left=bill["open"], fee=0)
            if cash["left"] == bill["open"]:
                _pay(bill, cash, bill["open"], "card")

    def cancel(key: str, t: Row) -> None:
        """Take back the invoice an amendment names, or else one of its amount that nobody has paid."""
        own = accounts.get((t["direction"], key), [])
        if smaller := next((i for i in own if i["id"] == t.get("reduces")), None):
            less = min(max(0, smaller["open"]), -t["gross"])
            if less:
                _pay(smaller, dict(id=t["id"], event_date=t["event_date"], left=less, fee=0), less, "reduction")
            if less < -t["gross"]:  # Paid already: a credit for what the price fell.
                line(t["direction"], key, t["id"], t["event_date"], t["gross"] + less)
                lines[t["id"]].update(part=True, why=[smaller["id"], *(p["id"] for p in smaller["payments"])])
            return
        named = [i for i in own if i["id"] == t.get("cancels")]
        equal = named or sorted((i for i in own if i["total"] == -t["gross"] and i["date"] and i["date"] <= t["event_date"]),
                                key=lambda i: (i["date"] < t["event_date"], i["date"]))  # One of the same day may be the new one.
        if unpaid := [i for i in equal if i["open"] == i["total"]]:
            _pay(unpaid[-1], dict(id=t["id"], event_date=t["event_date"], left=-t["gross"], fee=0), -t["gross"], "amendment")
            return
        rest = equal[-1]["open"] if equal and 0 < equal[-1]["open"] < equal[-1]["total"] else 0
        if rest:  # What was not paid yet is simply no longer owed.
            _pay(equal[-1], dict(id=t["id"], event_date=t["event_date"], left=rest, fee=0), rest, "amendment")
        line(t["direction"], key, t["id"], t["event_date"], t["gross"] + rest)  # Paid already: a credit with that company.
        lines[t["id"]]["of"] = -t["gross"]
        lines[t["id"]]["why"] = [x for i in equal[-1:] for x in (i["id"], *(p["id"] for p in i["payments"]))]

    def moved(direction: str, company: list[str], cash: Row) -> list[Row]:
        """Money for goods that this company paid or got up to that day. Only such money can be returned."""
        return [m for m in money.values() if m["direction"] == direction and m["event_date"] <= cash["event_date"] and (m.get("bank_nature") or {}).get("value") in ("invoice_settlement", None)
                and books[SIDES[direction]].find(m["counterparty"], known.get(m["id"])) == company]

    credits: dict[str, list[Row]] = {}

    def returned(side: str, company: str, cash: Row) -> list[str]:
        """The proof that this money went back: what had been paid for invoices that were cancelled or made smaller.

        It may go back before the document comes, but then only the very amount, within a month. A credit that an
        invoice issued again has used up can only go back whole.
        """
        paid = "receipt" if side == "sale" else "payment"
        if side not in credits:  # This side alone tells what was paid for them; the money that went back is on the other.
            alone = [t for t in transactions if t["direction"] in (side, paid)]
            banks = {t["id"] for t in alone if t["kind"] == "bank"}
            report = open_balances(alone, [a for a in allocations if a["bank_id"] in banks], as_of, opening, identities, opening_date,
                                   [*companies, *(t for t in transactions if t["kind"] == "invoice")])["receivable" if side == "sale" else "payable"]
            spent = {p["id"]: i["date"] for party in report["parties"] for i in party["invoices"] for p in i["payments"] if p["how"] == "amendment" and i["open"] <= i["total"]}
            credits[side] = [dict(id=i["id"], key=p["key"], date=i["date"], left=-i["total"], why=i.get("why"), spent=spent.get(i["id"]) if not i["open"] else None)
                             for p in report["parties"] for i in p["invoices"] if i["total"] < 0]
        own = [c for c in credits[side] if c["key"] == company and c["left"] and not (c["spent"] and c["spent"] <= cash["event_date"] and c["left"] != cash["left"])]
        for c in own:
            if not c["why"]:  # Its original is not in the books: what the company paid or got must cover it.
                came = moved(paid, [company], cash)
                c.update(left=min(c["left"], sum(m["gross"] for m in came)), why=[m["id"] for m in came])
        ready = [c for c in own if c["date"] <= cash["event_date"]]
        if cash["left"] > sum(c["left"] for c in ready):
            ready = [c for c in own if c["left"] == cash["left"] and 0 < (date.fromisoformat(c["date"]) - date.fromisoformat(cash["event_date"])).days <= AHEAD][:1]
        need, proof = cash["left"], []
        for c in ready:
            if take := min(need, c["left"]):
                c["left"] -= take
                need -= take
                proof += [c["id"], *c["why"]]
        return proof

    flows: dict[tuple[str, str], list[Row]] = {}
    shared: list[tuple[Row, str, list[str]]] = []
    for cash in money.values():
        use = (cash.get("bank_nature") or {}).get("value")
        if not cash["left"] or use not in ("invoice_settlement", None):
            continue
        side = SIDES[cash["direction"]]
        who = known.get(cash["id"])
        keys = books[side].find(cash["counterparty"], who)
        printed = [*(who or {}).get("names", []), cash["counterparty"]]
        exact = lambda s: {k for n in printed for k in books[s].exact(n)}
        if not exact(side) & set(keys) and (known_there := exact("purchase" if side == "sale" else "sale")) and not known_there & set(keys):
            keys, cash["elsewhere"] = [], cash["counterparty"]  # The very name is a company of the other side: neither a longer one found here nor any bill of its amount.
        other = "sale" if side == "purchase" else "purchase"
        partner = books[other].find(cash["counterparty"], who)
        if (len(partner) == 1 and (partner[0] in exact(other) or not exact(side)) and any(a["direction"] == other and k == partner[0] for k, a in amendments)
                and not any(i["open"] == cash["left"] for k in keys for i in _near(accounts.get((side, k), []), cash)) and (proof := returned(other, partner[0], cash))):
            line(other, partner[0], cash["id"], cash["event_date"], cash["left"])
            lines[cash["id"]].update(refund=True, via=proof)
            continue
        if len(keys) > 1:
            shared.append((cash, side, keys))  # Read last, when it is known what is still open.
            continue
        if len(keys) == 1:
            flows.setdefault((side, keys[0]), []).append(cash)
        elif (not keys and side == "sale" and len(back := books["purchase"].find(cash["counterparty"], who)) == 1
              and cash["left"] <= sum(m["gross"] for m in moved("payment", back, cash))):
            # A supplier that is not a customer sent money back, so more is owed to it again.
            line("purchase", back[0], cash["id"], cash["event_date"], cash["left"])
            lines[cash["id"]].update(refund=True, via=[m["id"] for m in moved("payment", back, cash)])
        elif use:
            unclear.append(dict(id=cash["id"], party=cash["counterparty"], amount=cash["left"], cash=cash, side=side,
                                candidates=[books[side].label[k] for k in keys],
                                reason="거래처 후보가 여럿입니다." if keys else "계산서가 있는 거래처를 찾지 못했습니다."))
    # One company may pay the bill of a sister company that carries its name.
    for (side, key), group in list(flows.items()):
        for cash in list(group):
            wanted = [a for a, _ in _amounts(cash)]
            fits = lambda k: [i for i in _near(accounts.get((side, k), []), cash) if i["open"] in wanted]
            # Only money beyond everything the sender itself owes can be a sister's.
            own_debt = sum(i["open"] for i in _near(accounts.get((side, key), []), cash))
            sisters = [] if fits(key) or cash["left"] <= own_debt else [k for k in books[side].related(key) if fits(k)]
            if len(sisters) == 1 and len(fits(sisters[0])) == 1:
                group.remove(cash)
                cash["related"] = True
                flows.setdefault((side, sisters[0]), []).append(cash)
    for (side, key), group in flows.items():
        # Money moved before a cancellation finds its invoice first; money moved after it cannot pay what was cancelled.
        for pair in sorted((a for a in amendments if a[0] == key and a[1]["direction"] == side), key=lambda a: (a[1]["event_date"], a[1]["id"])):
            _settle(sorted(accounts.get((side, key), []), key=lambda i: i["date"] or ""), [c for c in group if c["left"] and c["event_date"] <= pair[1]["event_date"]])
            cancel(*pair)
            amendments.remove(pair)
        own = sorted(accounts.get((side, key), []), key=lambda i: i["date"] or "")
        _settle(own, [c for c in group if c["left"]])
        _late(own, group)
        advances += [dict(id=c["id"], party=books[side].label[key], amount=c["left"], invoice_id=None, ahead_of=c.get("ahead_of", [])) for c in group if c["left"]]
    for cash, side, keys in shared:
        wanted = [a for a, _ in _amounts(cash)]
        fits = [k for k in keys if any(i["open"] in wanted for i in accounts.get((side, k), []))]
        if len(fits) == 1:
            cash["guessed"] = True  # Told apart by the amount alone.
            _settle(sorted(accounts[side, fits[0]], key=lambda i: i["date"] or ""), [cash])
            advances += [dict(id=cash["id"], party=books[side].label[fits[0]], amount=cash["left"], invoice_id=None)] * bool(cash["left"])
        elif (cash.get("bank_nature") or {}).get("value"):
            unclear.append(dict(id=cash["id"], party=cash["counterparty"], amount=cash["left"], cash=cash, side=side,
                                candidates=[books[side].label[k] for k in keys], reason="거래처 후보가 여럿입니다."))
    for item in list(unclear):
        cash, side = item.pop("cash"), item.pop("side")
        fits = [(i, a, f) for i in lines.values() if i["side"] == side and not i["payments"] and i["date"]
                for a, f in _amounts(cash, unusual=True) if i["open"] == a and abs((date.fromisoformat(cash["event_date"]) - date.fromisoformat(i["date"])).days) <= AHEAD]
        if len(fits) == 1 and not item["candidates"] and not cash.get("elsewhere"):
            target, amount, fee = fits[0]
            _take(cash, amount, fee)
            _pay(target, cash, amount, "amount_only")
            unclear.remove(item)

    for key, note in amendments:
        cancel(key, note)
    for own in accounts.values():  # A credit goes to money returned, then to an open bill of its amount, such as the one issued again.
        for credit in (i for i in own if i["open"] < 0):
            def use(line: Row, amount: int) -> None:
                _pay(line, dict(id=credit["id"], event_date=credit["date"], left=amount, fee=0, via=credit.get("why", ())), amount, "amendment")
                credit["open"] += amount
                credit["settled"] -= amount
                if line.get("refund") and credit.get("why"):
                    credit["why"] = [*credit["why"], line["id"]]  # The return is why less is left.
            for back in (i for i in own if i.get("refund") and i["open"] > 0):
                use(back, min(back["open"], -credit["open"]))
            fresh = [i for i in own if i["open"] > 0 and i["date"] and not i.get("refund")] if credit["open"] else []
            if same := next((i for i in fresh if i["open"] == -credit["open"]), None) or next((i for i in fresh if i["total"] == credit.get("of") and i["open"] > -credit["open"]), None):
                use(same, -credit["open"])

    def section(side: str) -> Row:
        parties = []
        for (s, key), own in accounts.items():
            if s == side:
                shown = [{k: v for k, v in i.items() if k != "side"} | {"status": _state(i)} for i in own]
                parties.append(dict(key=key, party=books[side].label[key], total=sum(i["open"] for i in own), invoices=shown))
        parties.sort(key=lambda p: (-p["total"], p["party"]))
        return dict(total=sum(p["total"] for p in parties), parties=parties)

    return dict(as_of=today, receivable=section("sale"), payable=section("purchase"), unclear=unclear, advances=advances)


def taken_back(report: Row) -> dict[str, str]:
    """Invoice to the amendment that cancelled it, as these balances paired them."""
    every = [i for side in ("receivable", "payable") for p in report[side]["parties"] for i in p["invoices"]]
    parts = {i["id"] for i in every if i.get("part")}  # These made an invoice smaller and cancelled none.
    credits = {i["id"]: i["why"][0] for i in every if i.get("why") and i["id"] not in parts}
    return {original: back for back, original in credits.items()} | {
        i["id"]: p["id"] for i in every for p in i["payments"] if p["how"] == "amendment" and p["id"] not in credits and p["id"] not in parts}
