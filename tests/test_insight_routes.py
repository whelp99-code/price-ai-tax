from collections.abc import Iterator
from datetime import date

import pytest
from fastapi.testclient import TestClient

from price.api import create_app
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
