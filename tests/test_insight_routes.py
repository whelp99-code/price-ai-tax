from collections.abc import Iterator
from datetime import date

import pytest
from fastapi.testclient import TestClient

from price.api import create_app
from price.bank_entries import NatureAnswer
from price.owner_facts import OwnerFacts
from tests.conftest import PASSWORD, World


@pytest.fixture
def client(w: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    monkeypatch.setattr("price.insight_routes.today", lambda: date(2026, 9, 20))
    w.tx()
    w.tx(counterparty="둘째 고객", net=2000, tax=200, gross=2200)
    w.tx(kind="bank", direction="receipt", event_date="2026-09-15", net=1100, tax=0)
    with TestClient(create_app(w.db.path)) as web:
        yield web


def login(client: TestClient, username: str) -> None:
    answer = client.post("/api/login", json={"username": username, "password": PASSWORD})
    assert answer.status_code == 200
    client.headers["x-csrf-token"] = answer.json()["csrf"]


def test_money_page_agrees_with_the_ledger_and_follows_a_change(client: TestClient, w: World) -> None:
    login(client, w.owner.username)
    path = f"/api/companies/{w.company}/owner/money"
    page = client.get(path).json()
    assert page["receivable"]["total"] == 2200
    assert [(p["party"], p["total"]) for p in page["receivable"]["parties"]] == [("둘째 고객", 2200)]
    assert page["year"]["revenue"] == page["year"]["profit"] == 3000
    # No printed balance and no opening cash: unknown, never zero.
    assert page["balance"] is None and page["reason"] and page["points"] == []
    rows = client.get(path + "/lines/revenue").json()
    assert (rows["count"], [r["amount"] for r in rows["rows"]]) == (2, [2200, 1100])
    w.tx(counterparty="셋째 고객")
    assert client.get(path).json()["receivable"]["total"] == 3300


def test_a_remembered_page_is_not_shown_to_another_company(client: TestClient, w: World) -> None:
    base = f"/api/companies/{w.company}/owner"
    assert client.get(base + "/money").status_code == 401
    login(client, w.owner.username)
    assert client.get(base + "/money").status_code == 200
    login(client, w.other_owner.username)
    assert client.get(base + "/money").status_code == 404
    assert client.get(base + "/money/lines/revenue").status_code == 404
    assert client.post(base + "/ask", json={"question": "받을 돈 얼마야"}).status_code == 404


def test_asking_answers_with_rows_and_writes_nothing(client: TestClient, w: World) -> None:
    login(client, w.owner.username)
    path = f"/api/companies/{w.company}/owner/ask"

    def stored() -> tuple:
        with w.db.connect() as c:
            return tuple(c.execute("SELECT (SELECT count(*) FROM objects), (SELECT count(*) FROM object_history), (SELECT count(*) FROM audit)").fetchone())

    before = stored()
    told = client.post(path, json={"question": "받을 돈 얼마야"}).json()
    assert (told["status"], told["figures"][0]["amount"], [r["amount"] for r in told["rows"]]) == ("answered", 2200, [2200])
    assert client.post(path, json={"question": "둘째 고객한테 돈 보내줘"}).json()["status"] == "refused"
    assert stored() == before
    del client.headers["x-csrf-token"]
    assert client.post(path, json={"question": "받을 돈 얼마야"}).status_code == 403


def test_the_tax_table_agrees_with_the_answer_and_the_other_figures(client: TestClient, w: World) -> None:
    tax = w.tx(kind="bank", direction="payment", counterparty="국고", event_date="2026-07-25", net=300, tax=0, gross=300)
    w.svc.record_bank_nature(w.preparer, w.company, tax["id"], NatureAnswer(expected_revision=tax["revision"], value="vat"))
    login(client, w.owner.username)
    base = f"/api/companies/{w.company}/owner"
    page = client.get(base + "/money").json()
    taxes, rows = page["taxes"], {r["name"]: r for r in page["taxes"]["rows"]}
    assert (taxes["paid"], rows["부가세"]["paid"], [p["id"] for p in taxes["payments"]]) == (300, 300, [tax["id"]])
    assert sum(d["due"] for name in ("법인세", "법인지방소득세") for d in rows[name]["dues"]) == page["corporate_tax"]["total"]
    assert rows["부가세"]["dues"][0]["due"] == page["vat"]["due"]
    ask = lambda q: client.post(base + "/ask", json={"question": q}).json()["figures"][0]["amount"]
    assert (ask("올해 세금 얼마 냈어?"), ask("앞으로 낼 세금 얼마야?")) == (taxes["paid"], taxes["due"])


def test_a_new_year_without_rates_keeps_the_tax_of_the_year_before(client: TestClient, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    login(client, w.owner.username)
    path = f"/api/companies/{w.company}/owner/money"
    old = client.get(path).json()["corporate_tax"]["total"]
    monkeypatch.setattr("price.insight_routes.today", lambda: date(2027, 1, 5))
    dues = [d["due"] for r in client.get(path).json()["taxes"]["rows"] if r["name"] in ("법인세", "법인지방소득세") for d in r["dues"]]
    assert old > 0 and sum(d for d in dues if d is not None) == old and None in dues


def test_books_with_the_bank_alone_do_not_know_what_is_still_to_pay(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("price.insight_routes.today", lambda: date(2026, 9, 20))
    tax = w.tx(kind="bank", direction="payment", counterparty="국고", event_date="2026-07-25", net=300, tax=0, gross=300)
    w.svc.record_bank_nature(w.preparer, w.company, tax["id"], NatureAnswer(expected_revision=tax["revision"], value="vat"))
    with TestClient(create_app(w.db.path)) as web:
        login(web, w.owner.username)
        base = f"/api/companies/{w.company}/owner"
        taxes = web.get(base + "/money").json()["taxes"]
        assert (taxes["paid"], taxes["due"], [d["due"] for r in taxes["rows"] for d in r["dues"]]) == (300, None, [None, None, None])
        assert web.post(base + "/ask", json={"question": "앞으로 낼 세금 얼마야?"}).json()["figures"] == []
        assert [f["amount"] for f in web.post(base + "/ask", json={"question": "올해 세금 얼마야?"}).json()["figures"]] == [300]


def page_of(client: TestClient, w: World) -> dict:
    return client.get(f"/api/companies/{w.company}/owner/money").json()


def test_the_owner_adds_changes_and_withdraws_a_plan(client: TestClient, w: World) -> None:
    login(client, w.owner.username)
    plans = f"/api/companies/{w.company}/owner/plans"
    before = page_of(client, w)["year"]["revenue"]
    made = client.post(plans, json=dict(type="unbilled_sale", party="창고 공사", date="2026-09-18", supply=5000, tax=500))
    assert made.status_code == 201
    shown, = page_of(client, w)["plans"]
    assert page_of(client, w)["year"]["revenue"] == before + 5000 and (shown["supply"], shown["tax"], shown["billed"]) == (5000, 500, 0)
    edit = dict(party="창고 공사", date="2026-09-19", supply=7000, tax=700)
    assert client.post(f"{plans}/{shown['id']}", json=dict(edit, expected_revision=shown["revision"] + 1)).status_code == 409
    assert client.post(f"{plans}/{shown['id']}", json=dict(edit, expected_revision=shown["revision"])).status_code == 200
    changed, = page_of(client, w)["plans"]
    assert page_of(client, w)["year"]["revenue"] == before + 7000 and changed["id"] != shown["id"]
    assert client.post(f"{plans}/{shown['id']}/withdraw", json=dict(expected_revision=shown["revision"])).status_code == 409
    assert client.post(f"{plans}/{changed['id']}/withdraw", json=dict(expected_revision=changed["revision"])).status_code == 200
    assert page_of(client, w)["plans"] == [] and page_of(client, w)["year"]["revenue"] == before
    with w.db.connect() as c:
        assert w.db.verify_audit(c, w.company)["valid"] and len(w.db.list(c, w.company, "owner_fact")) == 2


def test_plans_keep_roles_companies_and_other_facts_apart(client: TestClient, w: World) -> None:
    plans, plan = f"/api/companies/{w.company}/owner/plans", dict(type="planned_payment", party="임대", date="2026-09-30", supply=100)
    cash = OwnerFacts(w.svc, w.owner, w.company).create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=1), 0)
    assert client.post(plans, json=plan).status_code == 401
    login(client, w.reviewer.username)
    assert client.post(plans, json=plan).status_code == 403
    login(client, w.other_owner.username)
    assert client.post(plans, json=plan).status_code == 404
    login(client, w.owner.username)
    assert client.post(f"{plans}/{cash['id']}/withdraw", json=dict(expected_revision=1)).status_code == 422
    assert client.post(plans, json=dict(plan, type="opening_balance")).status_code == 422
    for wrong in (dict(supply=0), dict(supply=1.5), dict(date="2026-13-01"), dict(party=" ")):
        assert client.post(plans, json=dict(plan, **wrong)).status_code == 422
    del client.headers["x-csrf-token"]
    assert client.post(plans, json=plan).status_code == 403


@pytest.mark.parametrize("same,revenue", [(True, 5600), (False, 10600)])
def test_an_invoice_like_a_told_sale_counts_once_until_the_owner_answers(client: TestClient, w: World, same: bool, revenue: int) -> None:
    login(client, w.owner.username)
    base = f"/api/companies/{w.company}/owner"
    earlier = page_of(client, w)["year"]["revenue"]
    client.post(base + "/plans", json=dict(type="unbilled_sale", party="창고 공사", date="2026-09-18", supply=5000, tax=500))
    w.tx(counterparty="모르는 회사", net=5600, tax=560, gross=6160, event_date="2026-09-19")
    asked, = page_of(client, w)["to_confirm"]
    assert page_of(client, w)["year"]["revenue"] == earlier + 5600 and (asked["once"], asked["net"], asked["supply"]) == (True, 5600, 5000)
    assert client.post(f"{base}/plans/{asked['fact_id']}/bill", json=dict(invoice_id=asked["invoice_id"], same=same, expected_revision=asked["revision"])).status_code == 200
    after = page_of(client, w)
    assert after["to_confirm"] == [] and after["year"]["revenue"] == earlier + revenue
    plan, = after["plans"]
    assert plan["billed"] == (5000 if same else 0)
    # Another day for the same plan keeps the answer.
    client.post(f"{base}/plans/{plan['id']}", json=dict(party=plan["party"], date="2026-09-20", supply=5000, tax=500, expected_revision=plan["revision"]))
    again = page_of(client, w)
    assert again["to_confirm"] == [] and again["year"]["revenue"] == earlier + revenue


def test_debts_without_a_day_are_told_until_they_have_one(client: TestClient, w: World) -> None:
    OwnerFacts(w.svc, w.owner, w.company).create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=1000), 0)
    bill = w.tx(direction="purchase", counterparty="공급사", net=5000, tax=500, gross=5500, event_date="2026-09-10")
    login(client, w.owner.username)
    base = f"/api/companies/{w.company}/owner"
    page = page_of(client, w)
    assert page["shortfall"] is None and (page["unplanned"]["amount"], page["unplanned"]["left_now"]) == (5500, page["balance"] - 5500)
    assert client.post(base + "/paydays", json=dict(invoice_ids=[bill["id"]], date="2026-09-19")).status_code == 422
    assert client.post(base + "/paydays", json=dict(invoice_ids=["transaction_none"], date="2026-09-25")).status_code == 409
    assert client.post(base + "/paydays", json=dict(invoice_ids=[bill["id"]], date="2026-09-25")).json() == {"saved": 1}
    page = page_of(client, w)
    assert page["unplanned"] is None and page["shortfall"]["date"] == "2026-09-25"
    client.post(base + "/paydays", json=dict(invoice_ids=[bill["id"]], date="2026-09-28"))
    page = page_of(client, w)
    assert page["shortfall"]["date"] == "2026-09-28" and [p["invoice"] for p in page["plans"]] == [bill["id"]]


def test_last_year_stays_on_the_page_until_its_tax_is_due(client: TestClient, w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    login(client, w.owner.username)
    path = f"/api/companies/{w.company}/owner/money"
    old = page_of(client, w)
    assert old["closing"] is None
    monkeypatch.setattr("price.insight_routes.today", lambda: date(2027, 1, 2))
    page = page_of(client, w)
    assert (page["closing"]["year"], page["closing"]["profit"], page["closing"]["corporate_tax"]["total"]) == (2026, old["year"]["profit"], old["corporate_tax"]["total"])
    assert page["year"]["revenue"] == 0
    assert client.get(path + "/lines/revenue?year=2026").json()["count"] == 2 and client.get(path + "/lines/revenue").json()["count"] == 0


def test_no_shortage_is_said_with_the_debts_it_leaves_out(client: TestClient, w: World) -> None:
    OwnerFacts(w.svc, w.owner, w.company).create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=1000), 0)
    w.tx(direction="purchase", counterparty="공급사", net=5000, tax=500, gross=5500, event_date="2026-09-10")
    login(client, w.owner.username)
    said = client.post(f"/api/companies/{w.company}/owner/ask", json={"question": "돈 모자라는 날 있어?"}).json()["text"]
    assert "5,500원을 넣지 않았습니다" in said and "모자랍니다" in said
    assert "모자라요" in page_of(client, w)["brief"]


def test_a_pay_day_for_a_partly_paid_invoice_moves_what_is_left(client: TestClient, w: World) -> None:
    OwnerFacts(w.svc, w.owner, w.company).create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=9000), 0)
    bill = w.tx(direction="purchase", counterparty="공급사", net=5000, tax=500, gross=5500, event_date="2026-09-10")
    paid = w.tx(kind="bank", direction="payment", counterparty="공급사", net=1500, tax=0, gross=1500, event_date="2026-09-20")
    w.svc.record_bank_nature(w.preparer, w.company, paid["id"], NatureAnswer(expected_revision=paid["revision"], value="invoice_settlement"))
    login(client, w.owner.username)
    assert page_of(client, w)["unplanned"]["amount"] == 4000
    client.post(f"/api/companies/{w.company}/owner/paydays", json=dict(invoice_ids=[bill["id"]], date="2026-09-25"))
    page = page_of(client, w)
    assert page["unplanned"] is None and [i["amount"] for i in page["known"] if i["party"] == "공급사"] == [-4000]


@pytest.mark.parametrize("cash,plan,short", [(1000, 2000, 1000), (100_000, None, None), (1000, None, None)])
def test_debts_without_a_day_are_told_beside_any_shortage(client: TestClient, w: World, cash: int, plan: int | None, short: int | None) -> None:
    facts = OwnerFacts(w.svc, w.owner, w.company)
    facts.create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=cash), 0)
    w.tx(direction="purchase", counterparty="공급사", net=5000, tax=500, gross=5500, event_date="2026-09-10")
    if plan:
        facts.create(dict(type="planned_payment", party="임대", date="2026-09-25", supply=plan), 0)
    login(client, w.owner.username)
    page = page_of(client, w)
    short = None if page["balance"] - (plan or 0) >= 0 else (plan or 0) - page["balance"]
    assert (page["shortfall"] and page["shortfall"]["amount"]) == short
    said = client.post(f"/api/companies/{w.company}/owner/ask", json={"question": "돈 모자라는 날 있어?"}).json()
    after = f"{abs(page['unplanned']['left_after']):,}원"
    for text in (said["text"], page["brief"]):
        assert "지급일을 모르는 줄 돈 5,500원" in text and after in text
    assert said["figures"][0]["amount"] == (short or 0)


@pytest.mark.parametrize("party", ["공급사", "장비 대금"])
def test_a_pay_day_takes_the_place_of_a_plan_for_the_same_invoice(client: TestClient, w: World, party: str) -> None:
    facts = OwnerFacts(w.svc, w.owner, w.company)
    facts.create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=100_000), 0)
    bill = w.tx(direction="purchase", counterparty="공급사", net=5000, tax=500, gross=5500, event_date="2026-09-10")
    facts.create(dict(type="planned_payment", party=party, date="2026-09-25", supply=5500), 0)
    facts.create(dict(type="planned_payment", party="임대", date="2026-09-26", supply=700), 0)
    login(client, w.owner.username)
    out = lambda: sorted((i["date"], i["amount"]) for i in page_of(client, w)["known"] if i["amount"] < 0)
    assert out() == [("2026-09-25", -5500), ("2026-09-26", -700)]
    client.post(f"/api/companies/{w.company}/owner/paydays", json=dict(invoice_ids=[bill["id"]], date="2026-09-28"))
    assert out() == [("2026-09-26", -700), ("2026-09-28", -5500)]


def test_a_pay_day_for_one_of_two_equal_invoices_leaves_an_unnamed_plan_alone(client: TestClient, w: World) -> None:
    facts = OwnerFacts(w.svc, w.owner, w.company)
    facts.create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=100_000), 0)
    bill, _ = (w.tx(direction="purchase", counterparty=who, net=5000, tax=500, gross=5500, event_date="2026-09-10") for who in ("공급사", "설비사"))
    facts.create(dict(type="planned_payment", party="임대", date="2026-09-26", supply=5500), 0)
    login(client, w.owner.username)
    owed = lambda page: (page["unplanned"] or {"amount": 0})["amount"] - sum(i["amount"] for i in page["known"])
    before = owed(page_of(client, w))
    client.post(f"/api/companies/{w.company}/owner/paydays", json=dict(invoice_ids=[bill["id"]], date="2026-09-28"))
    page = page_of(client, w)
    assert owed(page) == before and page["unplanned"]["amount"] == 5500


@pytest.mark.parametrize("direction,side", [("purchase", "payable"), ("sale", "receivable")])
def test_a_pay_day_for_a_cancelled_invoice_moves_no_money(client: TestClient, w: World, direction: str, side: str) -> None:
    OwnerFacts(w.svc, w.owner, w.company).create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=100_000), 0)
    bill = w.tx(direction=direction, counterparty="공급사", net=2000, tax=200, gross=2200, event_date="2026-09-11")
    login(client, w.owner.username)
    client.post(f"/api/companies/{w.company}/owner/paydays", json=dict(invoice_ids=[bill["id"]], date="2026-09-25"))
    moves = lambda page: [abs(i["amount"]) for i in page["known"] if i["party"] == "공급사"]
    assert moves(page_of(client, w)) == [2200]
    w.svc.cancel_transaction(w.owner, w.company, bill["id"], bill["revision"], "합성 취소")
    page = page_of(client, w)
    plan, = page["plans"]
    assert moves(page) == [] and plan["void"] and "공급사" not in {p["party"] for p in page[side]["parties"]}
    assert client.post(f"/api/companies/{w.company}/owner/plans/{plan['id']}/withdraw", json=dict(expected_revision=plan["revision"])).status_code == 200


def test_what_is_left_after_the_plans_is_one_figure_everywhere(client: TestClient, w: World) -> None:
    facts = OwnerFacts(w.svc, w.owner, w.company)
    facts.create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=20_000), 0)
    w.tx(direction="purchase", counterparty="공급사", net=5000, tax=500, gross=5500, event_date="2026-09-10")
    facts.create(dict(type="planned_payment", party="임대", date="2026-11-03", supply=3000), 0)
    login(client, w.owner.username)
    page = page_of(client, w)
    said = client.post(f"/api/companies/{w.company}/owner/ask", json={"question": "돈 모자라는 날 있어?"}).json()["text"]
    left = f"{abs(page['unplanned']['left_after']):,}원"
    assert left in said and left in page["brief"]


def test_a_plan_has_a_short_name(client: TestClient, w: World) -> None:
    login(client, w.owner.username)
    plan = lambda party: client.post(f"/api/companies/{w.company}/owner/plans", json=dict(type="planned_payment", party=party, date="2026-09-30", supply=100)).status_code
    assert (plan("가" * 120), plan("가" * 121)) == (201, 422)


def test_a_plan_whose_money_moved_is_done(client: TestClient, w: World) -> None:
    OwnerFacts(w.svc, w.owner, w.company).create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=100_000), 0)
    bill = w.tx(direction="purchase", counterparty="공급사", net=5000, tax=500, gross=5500, event_date="2026-09-10")
    login(client, w.owner.username)
    client.post(f"/api/companies/{w.company}/owner/paydays", json=dict(invoice_ids=[bill["id"]], date="2026-09-25"))
    assert [p["done"] for p in page_of(client, w)["plans"]] == [False]
    paid = w.tx(kind="bank", direction="payment", counterparty="공급사", net=5500, tax=0, gross=5500, event_date="2026-09-20")
    w.svc.record_bank_nature(w.preparer, w.company, paid["id"], NatureAnswer(expected_revision=paid["revision"], value="invoice_settlement"))
    page = page_of(client, w)
    assert [p["done"] for p in page["plans"]] == [True] and not [i for i in page["known"] if i["party"] == "공급사"]


@pytest.mark.parametrize("plan,payees,amounts,left", [
    ("공급사", ("공급사", "공급사"), (2000, 3500), 0), ("중고 서버", ("어떤가게", "어떤가게"), (2000, 3500), 0),
    ("중고 서버", ("어떤가게", "어떤가게"), (2000, 3000), 5500), ("중고 서버", ("어떤가게", "다른가게"), (2000, 3500), 5500),
])
def test_a_plan_paid_in_parts_is_counted_once_and_done(client: TestClient, w: World, plan: str, payees: tuple, amounts: tuple, left: int) -> None:
    facts = OwnerFacts(w.svc, w.owner, w.company)
    facts.create(dict(type="opening_balance", balance_type="cash", date="2026-01-01", party="통장", amount=100_000), 0)
    told = facts.create(dict(type="planned_payment", party=plan, date="2026-09-22", supply=5500), 0)
    with w.db.transaction() as c:  # Told before the money moved.
        w.db.replace(c, w.company, "owner_fact", told["id"], dict(told, said_at="2026-09-01T00:00:00+00:00"), told["revision"])
    for payee, amount, day in zip(payees, amounts, ("2026-09-18", "2026-09-20")):
        w.tx(kind="bank", direction="payment", counterparty=payee, net=amount, tax=0, gross=amount, event_date=day)
    login(client, w.owner.username)
    page = page_of(client, w)
    assert -sum(i["amount"] for i in page["known"] if i["party"] == plan) == left and [p["done"] for p in page["plans"]] == [not left]
