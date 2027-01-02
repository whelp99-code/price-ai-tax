"""Provisional owner statements. No journal, approval or transaction writes."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
from sqlite3 import Connection
from typing import Final

from .balances import LARGE, MOST_FEE
from .clobe_ledger import WIRE_FEE
from .auth import Actor
from .calculations import strict_money
from .db import DomainError, now
from .bank_entries import korean_time, trade_name, without_card_numbers
from .parties import Directory
from .service import Service

Row = dict[str, str | int | None]
KIND: Final = "owner_fact"
KST: Final = timezone(timedelta(hours=9))
WRITERS: Final = ("owner", "preparer")
DIRECTIONS: Final = {"unbilled_sale": "sale", "unbilled_cost": "purchase", "accrued_cost": "purchase"}
NO_INVOICE: Final = ("payroll_expense", "social_insurance_expense")
PLANS: Final = ("planned_receipt", "planned_payment")
BALANCES: Final = ("receivable", "payable", "cash", "loss_carryforward", "other")
# 법인세법 시행규칙 별표 4, 정률법 (per thousand), law.go.kr flSeq=168515325
RATES: Final = {4: 528, 5: 451, 6: 394, 7: 349, 8: 313}


def _invalid() -> DomainError:
    return DomainError("INVALID_OWNER_FACT", "사실의 종류, 날짜, 거래처, 금액과 연결 거래를 확인하세요.", 422)


def local_day(stamp: str | None) -> str:
    """The Korean calendar day of a recorded moment; without a zone it is already local."""
    if not stamp:
        return ""
    at = datetime.fromisoformat(stamp)
    return (at.astimezone(KST) if at.tzinfo else at).date().isoformat()


def _date(value: str | int | None) -> date:
    if not isinstance(value, str):
        raise _invalid()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _invalid() from exc


def _asset(data: Row) -> tuple[date, int]:
    life = data.get("life")
    if type(life) is not int or not 1 <= life <= 100 or data.get("method") not in ("straight", "declining"):
        raise _invalid()
    if data["method"] == "declining" and life not in RATES:
        raise _invalid()
    return _date(data.get("start_date", data.get("date"))), life


def _statement(data: Row) -> Row:
    kind, party, note = data.get("type"), data.get("party"), data.get("note", "")
    if not isinstance(party, str) or not party.strip() or not isinstance(note, str):
        raise _invalid()
    day = _date(data.get("date")).isoformat()
    fields: Row = {}
    if kind == "opening_balance":
        amount = strict_money(data.get("amount", data.get("supply")))
        if data.get("balance_type") not in BALANCES or data.get("supply", amount) != amount:
            raise _invalid()
        fields.update(balance_type=data["balance_type"], amount=amount)
    elif kind == "asset_in_use":
        start, life = _asset(data)
        if not data.get("link"):
            raise _invalid()
        fields.update(start_date=start.isoformat(), life=life, method=data["method"])
    elif kind not in DIRECTIONS and kind not in PLANS:
        raise _invalid()
    supply = strict_money(data.get("supply", fields.get("amount")), positive=kind != "opening_balance")
    tax = strict_money(data.get("tax", 0))
    if kind == "opening_balance" and tax:
        raise _invalid()
    for name in ("billed_by", "not_by"):  # Invoices the owner said are this work, and ones that are other work.
        told = data.get(name) or []
        if not isinstance(told, list) or not all(isinstance(i, str) and i for i in told) or told and kind not in DIRECTIONS:
            raise _invalid()
        if told:
            fields[name] = list(dict.fromkeys(told))
    return dict(fields, type=kind, date=day, party=without_card_numbers(party.strip()), supply=supply, tax=tax,
                note=without_card_numbers(note), link=data.get("link"), state="ACTIVE", status="estimated")


@dataclass(frozen=True, slots=True)
class OwnerFacts:
    """Bind the Service and company; recheck membership on every operation."""

    svc: Service
    actor: Actor
    company: str

    def get(self, fact_id: str) -> Row:
        with self.svc.db.connect() as c:
            self.svc.auth.guard(c, self.actor, self.company)
            return self.svc.db.get(c, self.company, KIND, fact_id)

    def list_active(self, as_of: date) -> list[Row]:
        """Effective through as_of, including upcoming cash plans for forecasting."""
        with self.svc.db.connect() as c:
            self.svc.auth.guard(c, self.actor, self.company)
            rows = self.svc.db.list(c, self.company, KIND)
        return [f for f in rows if f["state"] == "ACTIVE"
                and (f["type"] in PLANS or f["date"] <= as_of.isoformat())]

    def _insert(self, c: Connection, data: Row, previous: str | None = None, told: str | None = None) -> Row:
        body = _statement(data)
        link = body["link"]
        if link is not None:
            if not isinstance(link, str) or not link.strip():
                raise _invalid()
            tx = self.svc.db.active_transaction(c, self.company, link)
            side = DIRECTIONS.get(str(body["type"]), "purchase" if body["type"] in ("asset_in_use", "planned_payment") else "sale")
            if tx["direction"] not in (side, {"purchase": "payment", "sale": "receipt"}[side]):
                raise _invalid()
            if tx["kind"] == "invoice" and body.get("note") in NO_INVOICE:
                raise _invalid()  # Wages and insurance have no invoice to link.
        for ident in body.get("billed_by", []):
            bill = self.svc.db.active_transaction(c, self.company, ident)
            if bill["kind"] != "invoice" or bill["direction"] != DIRECTIONS[str(body["type"])] or body.get("note") in NO_INVOICE:
                raise _invalid()
        body.update(said_by=self.actor.id, said_at=told or now(), replaces=previous)
        row = self.svc.db.create(c, self.company, KIND, body)
        self.svc.db.audit(c, self.company, self.actor.id, "owner_fact.created", row["id"],
                          {"revision": 1, "replaces": previous})
        return row

    def create(self, data: Row, expected_revision: int) -> Row:
        with self.svc.db.transaction() as c:
            self.svc.auth.guard(c, self.actor, self.company, WRITERS)
            if type(expected_revision) is not int or expected_revision != 0:
                raise DomainError("STALE_VERSION", "새 사실의 시작 버전은 0입니다.")
            return self._insert(c, data)

    def _current(self, c: Connection, fact_id: str, expected: int) -> Row:
        self.svc.auth.guard(c, self.actor, self.company, WRITERS)
        row = self.svc.db.get(c, self.company, KIND, fact_id)
        if type(expected) is not int or row["revision"] != expected:
            raise DomainError("STALE_VERSION", "변경된 사실을 다시 확인하세요.")
        if row["state"] != "ACTIVE":
            raise DomainError("FACT_INACTIVE", "이미 처리한 사실입니다.")
        return row

    def _finish(self, c: Connection, row: Row, state: str, **refs: str) -> Row:
        ident, revision = str(row["id"]), row["revision"]
        if type(revision) is not int:
            raise _invalid()
        saved = self.svc.db.replace(c, self.company, KIND, ident, dict(row, state=state, **refs), revision)
        self.svc.db.audit(c, self.company, self.actor.id, "owner_fact." + state.lower(), ident,
                          {"revision": saved["revision"], **refs})
        return saved

    def replace(self, fact_id: str, data: Row, expected_revision: int) -> Row:
        with self.svc.db.transaction() as c:
            old = self._current(c, fact_id, expected_revision)
            new = self._insert(c, data, fact_id)
            self._finish(c, old, "REPLACED", replaced_by=str(new["id"]))
            return new

    def edit(self, fact_id: str, changes: Row, expected_revision: int) -> Row:
        """The same plan with another day, name or amount. It keeps the moment it was first told, and so its invoices."""
        with self.svc.db.transaction() as c:
            old = self._current(c, fact_id, expected_revision)
            live = {t["id"] for t in self.svc.db.list(c, self.company, "transaction")}  # An invoice cancelled since is no longer this work.
            new = self._insert(c, {**old, **changes, "billed_by": [i for i in old.get("billed_by") or [] if i in live]}, fact_id, str(old["said_at"]))
            self._finish(c, old, "REPLACED", replaced_by=str(new["id"]))
            return new

    def schedule(self, bills: Sequence[Row], day: str, standing: Mapping[str, str]) -> list[Row]:
        """The day on which these open invoices are to be paid. A plan that stood for the same invoice gives way.

        standing tells which plan, linked or not, the forecast already took for an invoice.
        """
        with self.svc.db.transaction() as c:
            self.svc.auth.guard(c, self.actor, self.company, WRITERS)
            told = [f for f in self.svc.db.list(c, self.company, KIND) if f["state"] == "ACTIVE" and f["type"] in PLANS]
            saved = []
            for bill in bills:
                new = self._insert(c, dict(bill, date=day))
                for old in (f for f in told if f.get("link") == bill["link"] or not f.get("link") and standing.get(str(bill["link"])) == f["id"]):
                    self._finish(c, old, "REPLACED", replaced_by=str(new["id"]))
                saved.append(new)
            return saved

    def bill(self, fact_id: str, invoice_id: str, same: bool, expected_revision: int) -> Row:
        """The owner's answer to whether an invoice is this work. Either way it is not asked again."""
        with self.svc.db.transaction() as c:
            row = self._current(c, fact_id, expected_revision)
            invoice = self.svc.db.active_transaction(c, self.company, invoice_id)
            if row["type"] not in DIRECTIONS or row.get("note") in NO_INVOICE or invoice["kind"] != "invoice" or invoice["direction"] != DIRECTIONS[str(row["type"])]:
                raise DomainError("INVOICE_MISMATCH", "이 예정 거래와 견줄 수 있는 세금계산서가 아닙니다.")
            lists = {name: [i for i in row.get(name) or [] if i != invoice_id] for name in ("billed_by", "not_by")}
            lists["billed_by" if same else "not_by"].append(invoice_id)
            saved = self.svc.db.replace(c, self.company, KIND, fact_id, dict(row, **lists), int(row["revision"]))
            self.svc.db.audit(c, self.company, self.actor.id, "owner_fact.billed" if same else "owner_fact.not_billed", fact_id,
                              {"revision": saved["revision"], "invoice_id": invoice_id})
            return saved

    def withdraw(self, fact_id: str, expected_revision: int) -> Row:
        with self.svc.db.transaction() as c:
            return self._finish(c, self._current(c, fact_id, expected_revision), "WITHDRAWN")

    def settle(self, fact_id: str, invoice_id: str, expected_revision: int) -> Row:
        """Recheck the actual invoice and prior claims under the same write lock."""
        with self.svc.db.transaction() as c:
            row = self._current(c, fact_id, expected_revision)
            invoice = self.svc.db.active_transaction(c, self.company, invoice_id)
            facts = self.svc.db.list(c, self.company, KIND)
            if not any(p["fact_id"] == fact_id for p in settle_candidates(facts, [invoice])):
                raise DomainError("INVOICE_MISMATCH", "일치하는 미사용 세금계산서가 아닙니다.")
            return self._finish(c, row, "SETTLED", settled_by=invoice_id)


def settle_candidates(facts: list[Row], transactions: Sequence[Mapping[str, str | int | None]]) -> list[Row]:
    """One proposal per distinct pair; never pick a winner among equal invoices."""
    used = {f["settled_by"] for f in facts if f["state"] == "SETTLED"}
    invoices: dict[tuple[str, str, int], dict[str, None]] = {}
    for tx in transactions:
        if tx["kind"] != "invoice" or tx.get("currency", "KRW") != "KRW" or tx.get("state") == "CANCELLED" or tx["id"] in used:
            continue
        net = tx.get("net")
        if type(net) is int and net > 0:
            key = (str(tx["counterparty"]).strip(), str(tx["direction"]), net)
            invoices.setdefault(key, {})[str(tx["id"])] = None
    proposals: list[Row] = []
    for fact in {f["id"]: f for f in facts}.values():
        direction = DIRECTIONS.get(str(fact["type"]))
        supply = fact.get("supply")
        if fact["state"] != "ACTIVE" or direction is None or type(supply) is not int or fact.get("note") in NO_INVOICE:
            continue
        for ident in invoices.get((str(fact["party"]).strip(), direction, supply), {}):
            if fact.get("link") in (None, ident):
                proposals.append({"fact_id": fact["id"], "invoice_id": ident,
                                  "expected_revision": fact["revision"]})
    return proposals


def _came_after(invoice: Mapping, fact: Row) -> bool:
    return bool(invoice.get("created_at")) and korean_time(invoice["created_at"]) > korean_time(fact["said_at"])


def taken_back(transactions: Sequence[Mapping], identities: Mapping[str, Mapping]) -> dict[str, str]:
    """Invoices that a later one of the same company and amount cancelled: the invoice, and the one that did it."""
    live = sorted((t for t in transactions if t["kind"] == "invoice" and t.get("currency", "KRW") == "KRW" and t.get("state") != "CANCELLED"),
                  key=lambda t: (t["event_date"], t["id"]))
    names = Directory(transactions, identities)
    whose = lambda t: (t["direction"], names.key(t["counterparty"], identities.get(t["id"])))
    struck: dict[str, str] = {}
    for back in (t for t in live if t["net"] < 0):
        if back.get("reduces"):
            continue  # It made an invoice smaller and struck none.
        if back.get("cancels"):
            struck[back["cancels"]] = back["id"]
            continue
        for t in live:
            if t["net"] == -back["net"] and t["event_date"] <= back["event_date"] and t["id"] not in struck and whose(t) == whose(back):
                struck[t["id"]] = back["id"]
                break
    return struck


def invoiced(facts: Sequence[Row], transactions: Sequence[Mapping], identities: Mapping[str, Mapping], allocations: Sequence[Mapping] = ()) -> dict[str, list[tuple[str, str, int]]]:
    """Which invoices have since billed what the owner said was not billed yet: fact id to (invoice, its date, net).

    Only an invoice that reached the ledger after the owner spoke can bill it. An equal amount goes first; several
    invoices, or a different amount, use up the statement as far as they reach, so the same work never counts twice.
    """
    live = sorted((t for t in transactions if t["kind"] == "invoice" and t.get("currency", "KRW") == "KRW" and t.get("state") != "CANCELLED"),
                  key=lambda t: (t["event_date"], t["id"]))
    names = {side: Directory(transactions, identities) for side in ("sale", "purchase")}
    keys = {t["id"]: names[t["direction"]].add(t["counterparty"], identities.get(t["id"])) for t in live}
    struck = taken_back(transactions, identities)  # Such an invoice proves no work.
    bills = [t for t in live if t["net"] > 0 and t["id"] not in struck]
    banks = {t["id"] for t in transactions if t["kind"] == "bank"}
    settled = defaultdict(list)
    for a in allocations:
        if not a.get("released_by"):
            settled[a["bank_id"]].append(a["invoice_id"])
    room = {t["id"]: t["net"] for t in bills}
    days = {t["id"]: t["event_date"] for t in bills}
    sides = {t["id"]: t["direction"] for t in bills}
    found: dict[str, list[tuple[str, str, int]]] = {}
    for f in sorted((f for f in facts if f["type"] in DIRECTIONS and f.get("note") not in NO_INVOICE), key=lambda f: (f["date"], f["id"])):
        # A person's own pairing comes first. Work linked to its receipt is the invoice which that receipt paid.
        named = f["settled_by"] if f["state"] == "SETTLED" else f.get("link") if f["state"] == "ACTIVE" else None
        equal = lambda ident: (room.get(ident, 0) != f["supply"], days.get(ident, ""), ident)
        told = f.get("billed_by") or [] if f["state"] == "ACTIVE" else []
        for paired in [*told, *(sorted(settled[named], key=equal) if named in banks and f["type"] == "unbilled_sale" else [named])]:
            part = min(f["supply"] - sum(amount for _, _, amount in found.get(f["id"], [])), room.get(paired, 0))  # One invoice may bill several jobs.
            if part and sides[paired] == DIRECTIONS.get(f["type"]):
                found.setdefault(f["id"], []).append((paired, days[paired], part))
                room[paired] -= part
    for f in facts:
        if f["type"] == "opening_balance" and f["state"] == "ACTIVE" and f["balance_type"] in ("receivable", "payable"):
            names["sale" if f["balance_type"] == "receivable" else "purchase"].add(f["party"], None)
    # Wages and insurance have no tax invoice.
    rest = lambda f: f["supply"] - sum(amount for _, _, amount in found.get(f["id"], []))
    # Work the owner paired with an invoice still waits for the rest of it.
    waiting = sorted((f for f in facts if f["state"] == "ACTIVE" and f.get("note") not in NO_INVOICE and f["type"] in DIRECTIONS and f.get("said_at")
                      and (f["id"] not in found or f.get("billed_by") and rest(f))
                      and (not f.get("link") or f["type"] == "unbilled_sale" and f["link"] in banks)),
                     key=lambda f: (f["date"], f["id"]))
    came = {f["id"]: [t for t in bills if t["direction"] == DIRECTIONS[f["type"]] and _came_after(t, f) and t["id"] not in (f.get("not_by") or [])] for f in waiting}

    def parties(f: Row) -> list[str]:
        """The company told: its own name, or a job that begins with one. 'Hanbit warehouse' may be Hanbit Energy.

        Whole words decide, the longest first: a longer name is another company, and two that fit stay two.
        """
        side = names[DIRECTIONS[f["type"]]]
        if who := side.exact(f["party"]):
            return who
        words = f["party"].split()
        for n in range(len(words) - 1, 0, -1):
            if who := side.exact(" ".join(words[:n])):
                return who
        first = trade_name(words[0])
        if len(words) < 2 or len(first) < 2:
            return []
        return sorted({keys[t["id"]] for t in came[f["id"]] if trade_name(side.label[keys[t["id"]]]).startswith(first)})

    def use(f: Row, t: Mapping) -> None:
        part = min(f["supply"] - sum(amount for _, _, amount in found.get(f["id"], [])), room[t["id"]])
        if part:
            room[t["id"]] -= part
            found.setdefault(f["id"], []).append((t["id"], t["event_date"], part))

    for equal in (True, False):
        for f in waiting:
            for t in came[f["id"]] if len(who := parties(f)) == 1 else ():
                left = f["supply"] - sum(amount for _, _, amount in found.get(f["id"], []))
                if keys[t["id"]] == who[0] and (not equal or left == room[t["id"]]):
                    use(f, t)
    # A job that names no company: the same amount on both sides, and only once on each, is still the same work.
    before = {f["id"]: len(found.get(f["id"], [])) for f in waiting}
    asked = {f["id"]: rest(f) for f in waiting}
    for f in waiting:
        who = parties(f)
        # Where two names fit, only their invoices are compared.
        same = [t for t in came[f["id"]] if room[t["id"]] == t["net"] == asked[f["id"]] and (not who or keys[t["id"]] in who)]
        rivals = [o for o in waiting if same and asked[o["id"]] == asked[f["id"]] and DIRECTIONS[o["type"]] == DIRECTIONS[f["type"]] and len(found.get(o["id"], [])) == before[o["id"]] and same[0] in came[o["id"]]
                  and (o is f or " " in o["party"].strip() and (not (theirs := parties(o)) or keys[same[0]["id"]] in theirs))]
        if len(found.get(f["id"], [])) == before[f["id"]] and " " in f["party"].strip() and len(who) != 1 and len(same) == len(rivals) == 1:
            use(f, same[0])
    def hinted(f: Row) -> set[str]:
        """The companies of the books that the first word may be short for: another's invoice is then asked about, not taken."""
        first = trade_name(f["party"].split()[0])
        return {key for key, label in names[DIRECTIONS[f["type"]]].label.items() if len(first) > 1 and trade_name(label).startswith(first)}
    # A job of no known company and an invoice of nearly its size may be the same work. Until the owner says, they
    # count once: each job takes the nearest invoice that nothing else explains.
    near = sorted(((abs(t["net"] - asked[f["id"]]) * 1000 // asked[f["id"]], f["date"], f["id"], t["id"], f, t) for f in waiting if asked[f["id"]] and not parties(f) for short in [hinted(f)]
                   for t in came[f["id"]] if (not short or keys[t["id"]] in short) and t["net"] * 3 <= asked[f["id"]] * 4 and asked[f["id"]] * 3 <= t["net"] * 4), key=lambda p: p[:4])
    for *_, f, t in near:
        if len(found.get(f["id"], [])) == before[f["id"]] and room[t["id"]] == t["net"]:
            use(f, t)
    return found


def paid_already(facts: Sequence[Row], billed: Mapping, payments: Sequence[Mapping], identities: Mapping[str, Mapping]) -> dict[str, list[tuple[str, int]]]:
    """Told costs whose money left before the invoice came: fact id to its payments and what each paid of it.

    payments are debits with what nothing else explains of them. The payee must be the one told, or for insurance and
    withheld tax the use of the money. The oldest statement takes the oldest payment of its exact amount. What a
    supplier got in parts counts as far as the parts fit into the cost; wages are never read in parts.
    """
    left = {b["id"]: b["left"] for b in payments}
    ordered = sorted(payments, key=lambda b: (b["event_date"], korean_time(identities.get(b["id"], {}).get("at") or ""), b["id"]))
    found: dict[str, list[tuple[str, int]]] = {}
    use = lambda b: (b.get("bank_nature") or {}).get("value")

    def named(b: Mapping, f: Row) -> bool:
        words = f["party"].split()
        called = {trade_name(" ".join(words[:n])) for n in range(1, len(words) + 1)}
        return any(len(trade_name(n)) > 1 and trade_name(n) in called for n in identities.get(b["id"], {}).get("names") or [b["counterparty"]])

    def after(b: Mapping, f: Row) -> bool:
        at, told = korean_time(identities.get(b["id"], {}).get("at") or ""), korean_time(f["said_at"])
        return at >= told[:len(at)] if len(at) > 10 else b["event_date"] >= told[:10]

    def in_time(b: Mapping, f: Row) -> bool:
        """Work told for next year is not what was paid in this one, nor is next month's wage this month's."""
        size = 7 if f.get("note") in NO_INVOICE else 4
        return f["date"][:size] <= b["event_date"][:size]

    def cost(f: Row) -> int:
        rest = f["supply"] - sum(amount for _, _, amount in billed.get(f["id"], []))
        return rest + f.get("tax", 0) * rest // f["supply"]
    waiting = sorted((f for f in facts if f["state"] == "ACTIVE" and DIRECTIONS.get(f["type"]) == "purchase" and not f.get("link") and f.get("said_at") and cost(f) > 0),
                     key=lambda f: (korean_time(f["said_at"]), f["date"], f["id"]))
    for f in waiting:
        fits = lambda b: named(b, f) or use(b) == "social_insurance" and f.get("note") == "social_insurance_expense" or use(b) == "withholding_tax" and "원천" in f["party"]
        # Paid whole before a first invoice of several, the money is still that of the whole cost.
        amounts = {cost(f), f["supply"] + f.get("tax", 0)}
        # The transfer fee inside is a cost of its own.
        price = lambda b: next((a for fee in (0, WIRE_FEE, *(n for n in range(100, MOST_FEE + 1, 100) if n != WIRE_FEE)) for a in amounts
                                if left[b["id"]] - fee == a and (fee in (0, WIRE_FEE) or a >= LARGE)), 0)
        if one := next((b for b in ordered if left[b["id"]] and price(b) and after(b, f) and in_time(b, f) and fits(b)), None):
            found[f["id"]] = [(one["id"], price(one))]
            left[one["id"]] -= price(one)
    for f in waiting:
        if f["id"] in found or f.get("note") in NO_INVOICE:
            continue
        rest = cost(f)
        for b in ordered:
            if 0 < left[b["id"]] <= rest and after(b, f) and in_time(b, f) and named(b, f) and use(b) in (None, "unknown", "invoice_settlement"):
                found.setdefault(f["id"], []).append((b["id"], left[b["id"]]))
                rest -= left[b["id"]]
                left[b["id"]] = 0
    return found


def to_confirm(facts: Sequence[Row], transactions: Sequence[Mapping], identities: Mapping[str, Mapping], as_of: str, allocations: Sequence[Mapping] = ()) -> list[Row]:
    """Invoices that may be work already told, for the owner to say. once: it counts once until then; else both count."""
    found = invoiced(facts, transactions, identities, allocations)
    known = {t["id"]: t for t in transactions if t["kind"] == "invoice" and t.get("currency", "KRW") == "KRW" and t.get("state") != "CANCELLED" and t["event_date"] <= as_of}
    shown = lambda t: identities.get(t["id"], {}).get("party") or t["counterparty"]
    books = {side: Directory([t for t in transactions if t["kind"] == "invoice"], identities) for side in ("sale", "purchase")}
    for t in known.values():
        books[t["direction"]].add(t["counterparty"], identities.get(t["id"]))
    asked: list[Row] = []
    for f in facts:
        # Wages and insurance have no tax invoice.
        if f["state"] != "ACTIVE" or f["type"] not in DIRECTIONS or f.get("link") or not f.get("said_at") or f["date"] > as_of or f.get("note") in NO_INVOICE:
            continue
        ask = lambda t, once: asked.append(dict(fact_id=f["id"], revision=f.get("revision"), party=f["party"], supply=f["supply"], type=f["type"],
                                                invoice_id=t["id"], company=shown(t), net=t["net"], date=t["event_date"], once=once))
        said, pairs = f.get("billed_by") or [], [known[ident] for ident, _, _ in found.get(f["id"], []) if ident in known]
        for t in pairs:
            if t["id"] not in said and trade_name(shown(t)) not in trade_name(f["party"]):
                ask(t, True)
        rest, words = f["supply"] - sum(amount for _, _, amount in found.get(f["id"], [])), f["party"].split()
        if len(pairs) > len([i for i in said if i in known]) or not rest:
            continue
        # A job that names a company of the books is not another company's invoice.
        if any(books[DIRECTIONS[f["type"]]].exact(" ".join(words[:n])) for n in range(1, len(words) + 1)):
            continue
        side = [t for t in known.values() if t["direction"] == DIRECTIONS[f["type"]] and t["net"] > 0]
        used = {ident for some in found.values() for ident, _, _ in some} | set(f.get("not_by") or [])
        early = {trade_name(shown(t)) for t in side if not _came_after(t, f)}
        # An invoice of quite another size is other work.
        for t in [t for t in side if rest <= 2 * t["net"] and t["net"] <= 2 * rest and t["id"] not in used and _came_after(t, f) and trade_name(shown(t)) not in early][:3]:
            ask(t, False)
    return asked


def yearly(asset: Row, year: int) -> Row:
    """Estimated calendar-year KRW, including the month first used. No disposal assumption."""
    start, life = _asset(asset)
    cost = Decimal(strict_money(asset.get("supply"), positive=True))
    total = life * 12
    elapsed = (year - start.year) * 12 + 1 - start.month
    months = max(0, min(total, elapsed + 12) - max(0, elapsed))
    amount = Decimal(0)
    if months and asset["method"] == "straight":
        # Difference of cumulative amounts keeps fractional won from being lost.
        before = max(0, elapsed)
        amount = cost * (before + months) // total - cost * before // total
    elif months:
        rate = Decimal(RATES[life]) / 1000
        remaining = cost
        for current in range(start.year, year + 1):
            used = months if current == year else (13 - start.month if current == start.year else 12)
            amount = remaining * rate * used / 12
            remaining -= amount
    return {"fact_id": asset["id"], "transaction_id": asset["link"], "year": year,
            "months": months, "amount": int(amount.to_integral_value(rounding=ROUND_DOWN)),
            "status": "estimated"}
