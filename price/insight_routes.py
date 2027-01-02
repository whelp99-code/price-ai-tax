"""One owner page of provisional money figures, and what the owner tells of work and payments to come.

Nothing here posts, pays or sends. What the owner tells is kept apart from the ledger, with its history.
"""
from datetime import date, datetime, timedelta, timezone
from threading import Lock

from typing import Annotated, Literal

from fastapi import Depends
from pydantic import Field

from . import ask, cash_forecast, morning_brief, owner_facts, provisional
from .auth import Actor
from .db import DomainError
from .models import Input, Money, PositiveMoney, RevisionInput, Text

KST = timezone(timedelta(hours=9))
KEPT = 4


class Question(Input):
    question: Text = Field(max_length=300)
    meant: Text | None = None


TOLD = ("unbilled_sale", "unbilled_cost", "planned_receipt", "planned_payment")


class Plan(Input):
    party: Annotated[str, Field(min_length=1, max_length=120)]
    date: date
    supply: PositiveMoney
    tax: Money = 0


class NewPlan(Plan):
    type: Literal[TOLD]


class PlanEdit(Plan):
    expected_revision: int = Field(gt=0, strict=True)


class PlanBill(Input):
    invoice_id: Text
    same: bool = Field(strict=True)
    expected_revision: int = Field(gt=0, strict=True)


class PayDay(Input):
    invoice_ids: list[Text] = Field(min_length=1, max_length=50)
    date: date


def today() -> date:
    return datetime.now(KST).date()


def _source(books: dict, ident: str) -> dict | None:
    row = books["by_id"].get(ident)
    if row is None:
        return None
    who = books["identities"].get(ident, {})
    if row.get("kind") in ("invoice", "bank"):
        kind = {"sale": "매출 계산서", "purchase": "매입 계산서", "receipt": "통장 입금", "payment": "통장 출금"}[row["direction"]]
        return dict(id=ident, date=row["event_date"], what=kind, amount=row["gross"],
                    party=who.get("party") or (who.get("names") or [row["counterparty"]])[0])
    if "usedDate" in row:
        return dict(id=ident, date=row["usedDate"], what="카드 사용", party=row["memberStoreName"], amount=row["totalAmount"])
    return dict(id=ident, date=row["date"], what="대표님이 알려 주신 내용", party=row["party"], amount=row.get("supply"))


def money(books: dict, as_of: date) -> dict:
    books = provisional.as_known(books, as_of)
    schedule = ask.tax_schedule(books, as_of, settled=True, late=True)
    taxes = ask.recent(schedule, as_of)
    misses = cash_forecast._misses(books, as_of)  # The slow part: the forecast and the morning text share it.
    ahead = cash_forecast.outlook(books, as_of, 60, taxes, misses)
    snapshot = cash_forecast._snapshot(books, as_of)
    owed = cash_forecast._balances(snapshot, as_of)
    year = provisional.statement(books, date(as_of.year, 1, 1), date(as_of.year, 12, 31))
    sides, told = {}, ask.told_beside(books, as_of)
    for side in ("receivable", "payable"):
        parties = [dict(party=p["party"], total=p["total"], invoices=[
            dict(id=i["id"], date=i["date"], total=i["total"], open=i["open"], status=i["status"], why=i.get("why", []),
                 payments=[dict(id=x["id"], date=x["date"], amount=x["amount"], via=x["via"], how=x["how"]) for x in i["payments"]])
            for i in p["invoices"] if i["open"]]) for p in owed[side]["parties"] if p["total"]]
        shown = [i for p in owed[side]["parties"] for i in p["invoices"] if i["open"] or not owed[side]["total"]]
        sides[side] = dict(total=owed[side]["total"], parties=parties, ids=list(dict.fromkeys(x for i in shown for r in (i, *i["payments"]) for x in (r["id"], *r.get("via", ()), *r.get("why", ())))), told=dict(amount=sum(x[1] for x in told[side]), ids=[i for ident, _, bills in told[side] for i in (ident, *bills)]))
    tax = year["corporate_tax"]
    # Long overdue: that quarter's own amount, never netted with another quarter.
    # What comes back stands below zero; its day is not known, so no balance counts it.
    dues = [*ask.vat_dues(books, as_of), *ask.vat_back(books, as_of)]
    vat = dict(due=dues[0]["due"], due_on=dues[0]["due_on"], ids=dues[0]["ids"], later=[dict(due=q["due"], due_on=q["due_on"], ids=q["ids"]) for q in dues[1:]]) if dues \
        else dict(due=0, due_on=None, ids=list(dict.fromkeys([*year["vat"]["ids"], *ask.last_filing(books, as_of)])), later=[])
    # Where nothing was ever recorded the figure is unknown, as the question box says too.
    for side, kind in (("receivable", "매출"), ("payable", "매입")):
        if not ask.recorded(books, as_of, side)[kind] and not sides[side]["total"]:
            sides[side]["total"] = None
    # A record of next year says nothing about this one.
    has = {k: [d for d in days if d <= f"{as_of.year}-12-31"] for k, days in ask.recorded(books, as_of).items()}
    if not (any(t["kind"] == "invoice" and t.get("state") != "CANCELLED" for t in books["transactions"]) or books["card_uses"]):
        vat = dict(vat, due=None)
    if not (has["매출"] or has["매입"] or has["카드"]):
        if not has["통장"]:
            year = dict(year, revenue=None, profit=None, range=None)
            tax = dict(tax, total=None, range=None)
    taxes_year = _taxes(as_of, snapshot, schedule, ask.taxes_ahead(books, as_of, schedule, dues), bool(has["통장"]))
    last, closing = as_of.year - 1, None
    # Told costs of these two years that neither wait for an invoice nor for their money any more.
    waits = {x[0] for side in told.values() for x in side}
    paid = [f["id"] for f in books["facts"] if f["type"] in owner_facts.DIRECTIONS and f["id"] not in waits and f["date"][:4] in (str(last), str(as_of.year))]
    unfiled = [t for t in taxes_year["rows"] if t["name"] in ("법인세", "법인지방소득세") and any(d["of"] == last and d["due"] for d in t["dues"])]
    # Last year stays on the page until its tax is filed and paid: its closing is what there is to decide on.
    if f"{last}-12-31" >= ask._opened(books) and any(d[:4] == str(last) for k in ("매출", "매입", "카드") for d in ask.recorded(books, as_of)[k]) and (as_of.month <= 4 or unfiled):
        past = provisional.statement(books, date(last, 1, 1), date(last, 12, 31))
        closing = dict(_profit(past, books), year=last, corporate_tax=dict(total=past["corporate_tax"]["total"], range=past["corporate_tax"]["range"]))
    asked = [*(closing or {}).pop("to_confirm", []), *year["to_confirm"]]
    return dict(as_of=as_of.isoformat(), balance=ahead["start"]["balance"], balance_on=max([t["event_date"] for t in snapshot["bank"]] + [f["date"] for f in snapshot["facts"] if f["type"] == "opening_balance" and f["balance_type"] == "cash"], default=None), reason=ahead["reason"],
                cards_until=max((u["usedDate"] for u in books["card_uses"]), default=None),
                points=ahead["points"], shortfall=ahead["shortfall"],
                known=[dict(date=i["date"], due=i.get("due"), party=i["party"], amount=i["amount"], ids=i["ids"], maybe=i.get("maybe")) for i in ahead["known"]],
                balance_ids=ahead["start"]["ids"], uncertain=ahead["uncertain"],
                **sides, unclear=owed["unclear"],
                year={k: v for k, v in _profit(year, books).items() if k != "to_confirm"}, closing=closing,
                plans=_plans(books, [*ahead["carried"], *paid]),
                to_confirm=list({(q["fact_id"], q["invoice_id"]): q for q in asked}.values()), unplanned=ahead["unplanned"],
                vat=vat, taxes=taxes_year,
                corporate_tax=dict(total=tax["total"], ids=tax["ids"], range=tax["range"], due_on=tax.get("due_on"), local_due_on=tax.get("local_due_on"),
                                   assumptions=tax["assumptions"]),
                brief=morning_brief.text(morning_brief.brief(books, as_of, taxes, misses)))


def _plans(books: dict, done: list[str]) -> list[dict]:
    """What the owner told of work and money to come, with how much of it has an invoice or has moved by now."""
    billed = owner_facts.invoiced(books["facts"], books["transactions"], books["identities"], books["allocations"])
    return sorted((dict(id=f["id"], revision=f.get("revision"), type=f["type"], party=f["party"], date=f["date"], supply=f["supply"], tax=f.get("tax", 0),
                        invoice=f.get("link"), billed=sum(amount for _, _, amount in billed.get(f["id"], [])), done=f["id"] in done, void=bool(f.get("void")))
                   for f in books["facts"] if f["state"] == "ACTIVE" and _editable(f)), key=lambda p: (p["date"], p["party"]))


def _editable(fact: dict) -> bool:
    return fact["type"] in TOLD or fact["type"] == "accrued_cost" and not fact.get("link")


def _profit(year: dict, books: dict) -> dict:
    return dict(revenue=year["revenue"], profit=year["profit"], profit_range=year["range"], lines=year["lines"], to_confirm=year["to_confirm"],
                balance_gap=year["balance_check"]["difference"], assumptions=_left_out(books) + [f"원화가 아닌 거래 {len(books['foreign'])}건은 더하지 않았습니다."] * bool(books["foreign"]) + year["assumptions"], questions=year["open_questions"][:30])


def _taxes(as_of: date, snapshot: dict, schedule: list[dict], ahead: list[dict], bank: bool) -> dict:
    """Every tax of the year in one table: what left the bank, and what is still to pay with its day."""
    first = f"{as_of.year}-01-01"
    paid = ask.named_as_scheduled(ask.taxes_paid(snapshot, first), schedule)
    rows = [dict(name=name, paid=sum(t["gross"] for t in paid[name]) if bank else None,
                 dues=[dict(due=t["due"], due_on=t["due_on"], year=t.get("year"), of=t.get("of")) for t in ahead if t["name"] == name])
            for name in ask.TAXES if name != "그 밖의 세금" or paid[name]]
    nature = lambda t: (t.get("bank_nature") or {}).get("value")
    year = [t for t in snapshot["transactions"] if t["kind"] == "bank" and t["event_date"] >= first]
    payments = [dict(id=t["id"], name=name, date=t["event_date"], amount=t["gross"]) for name in ask.TAXES for t in paid[name]]
    return dict(paid=sum(p["amount"] for p in payments) if bank else None, due=ask.tax_total(ahead),
                rows=rows, payments=sorted(payments, key=lambda p: p["date"]),
                unanswered=sum(t["gross"] for t in ask.taxes_unanswered(snapshot, first, {p["id"] for p in payments})),
                refunded=sum(t["gross"] for t in year if t["direction"] == "receipt" and nature(t) == "tax_refund"),
                insurance=sum(t["gross"] - t.get("bank_fee", 0) for t in year if t["direction"] == "payment" and nature(t) == "social_insurance") if bank else None)


UPLOADS = {"card_transactions": "카드 사용", "tax_invoice_list": "세금계산서", "tax_invoice_xml": "세금계산서", "bank_statement": "통장 거래"}


def _left_out(books: dict) -> list[str]:
    """Files given on the upload screen wait for bookkeeping; none of their rows is in these figures yet."""
    counts: dict[str, int] = {}
    for kind, n in books.get("uploaded", {}).items():
        if kind in UPLOADS:
            counts[UPLOADS[kind]] = counts.get(UPLOADS[kind], 0) + n
    named = ", ".join(f"{name} {n}건" for name, n in counts.items())
    return [f"화면에서 올리신 자료({named})는 아직 이 금액에 넣지 않았습니다. 이익과 세금이 실제와 다를 수 있습니다."] if named else []


def register_insight_routes(app, service, actor_dependency):
    prefix = "/api/companies/{company}"
    kept: dict[tuple, dict] = {}
    lock = Lock()

    def books_of(actor: Actor, company: str) -> dict:
        """Load with the caller's own rights every time; only the arithmetic is remembered."""
        books = provisional.load(service, actor, company)
        rows = [*books["transactions"], *books["card_uses"], *books["facts"]]
        return dict(books, by_id={r["id"]: r for r in rows})

    @app.get(prefix + "/owner/money")
    def owner_money(company: str, a: Actor = Depends(actor_dependency)):
        books = books_of(a, company)
        key = (company, books["version"], today())
        with lock:
            if key not in kept:
                while len(kept) >= KEPT:
                    kept.pop(next(iter(kept)))
                kept[key] = money(books, key[2])
            return kept[key]

    @app.get(prefix + "/owner/money/lines/{code}")
    def owner_money_line(company: str, code: str, year: int | None = None, a: Actor = Depends(actor_dependency)):
        books = books_of(a, company)
        with lock:
            page = kept.get((company, books["version"], today()))
        page = page or money(books, today())
        lines = (page["closing"] if page["closing"] and page["closing"]["year"] == year else page["year"])["lines"]
        ids = next((line["ids"] for line in lines if line["code"] == code), [])
        found = [row for ident in dict.fromkeys(ids) if (row := _source(books, ident))]
        found.sort(key=lambda r: -abs(r["amount"] or 0))
        return dict(rows=found[:200], count=len(found))

    def told(a: Actor, company: str, ident: str | None = None) -> owner_facts.OwnerFacts:
        facts = owner_facts.OwnerFacts(service, a, company)
        if ident and not _editable(facts.get(ident)):
            raise DomainError("FACT_NOT_A_PLAN", "화면에서 고칠 수 있는 예정 거래가 아닙니다.", 422)
        return facts

    @app.post(prefix + "/owner/plans", status_code=201)
    def add_plan(company: str, data: NewPlan, a: Actor = Depends(actor_dependency)):
        note = {"unbilled_cost": "cost_of_sales"}.get(data.type, "")
        return dict(id=told(a, company).create(dict(data.model_dump(mode="json"), note=note), 0)["id"])

    @app.post(prefix + "/owner/plans/{ident}")
    def edit_plan(company: str, ident: str, data: PlanEdit, a: Actor = Depends(actor_dependency)):
        changes = data.model_dump(mode="json", exclude={"expected_revision"})
        return dict(id=told(a, company, ident).edit(ident, changes, data.expected_revision)["id"])

    @app.post(prefix + "/owner/plans/{ident}/withdraw")
    def withdraw_plan(company: str, ident: str, data: RevisionInput, a: Actor = Depends(actor_dependency)):
        return dict(state=told(a, company, ident).withdraw(ident, data.expected_revision)["state"])

    @app.post(prefix + "/owner/plans/{ident}/bill")
    def bill_plan(company: str, ident: str, data: PlanBill, a: Actor = Depends(actor_dependency)):
        return dict(revision=told(a, company, ident).bill(ident, data.invoice_id, data.same, data.expected_revision)["revision"])

    @app.post(prefix + "/owner/paydays", status_code=201)
    def pay_day(company: str, data: PayDay, a: Actor = Depends(actor_dependency)):
        if data.date < today():
            raise DomainError("PAY_DAY_PAST", "오늘이나 앞으로의 날짜를 골라 주세요.", 422)
        books = provisional.as_known(books_of(a, company), today())
        owed = cash_forecast._balances(cash_forecast._snapshot(books, today()), today())
        lines = {i["id"]: (p["party"], i, kind) for side, kind in (("payable", "planned_payment"), ("receivable", "planned_receipt"))
                 for p in owed[side]["parties"] for i in p["invoices"] if i["open"] > 0 and i["date"]}
        if len(set(data.invoice_ids)) != len(data.invoice_ids) or not set(data.invoice_ids) <= set(lines):
            raise DomainError("INVOICE_NOT_OPEN", "남은 금액이 있는 계산서가 아닙니다. 화면을 새로 고쳐 주세요.")
        # The plan is for the whole invoice, so what it still moves is what is open on that day, whatever was paid before.
        bills = [dict(type=kind, party=party, supply=line["total"], tax=0, link=ident) for ident in data.invoice_ids for party, line, kind in [lines[ident]]]
        plans = cash_forecast._project(cash_forecast._snapshot(books, today()), owed, today(), 366, ())["items"]
        standing = {bill: item["ids"][0] for item in plans if item["basis"] == "owner" for bill in item["replaces"] if bill in lines}
        return dict(saved=len(told(a, company).schedule(bills, data.date.isoformat(), standing)))

    @app.post(prefix + "/owner/ask")
    def owner_ask(company: str, data: Question, a: Actor = Depends(actor_dependency)):
        books = books_of(a, company)
        result = ask.answer(data.question, books, today(), data.meant)
        ids = list(dict.fromkeys(i for f in result["figures"][:1] for i in f["ids"]))
        rows = sorted((row for i in ids if (row := _source(books, i))), key=lambda r: -abs(r["amount"] or 0))
        return dict(status=result["status"], text=result["text"], period=result["period"], options=result.get("options", []),
                    figures=result["figures"], rows=rows[:50], count=len(rows))
