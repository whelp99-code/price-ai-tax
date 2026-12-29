from collections.abc import Iterator
from datetime import date

import pytest
from fastapi.testclient import TestClient

from price.api import create_app
from price.bank_entries import NatureAnswer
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
