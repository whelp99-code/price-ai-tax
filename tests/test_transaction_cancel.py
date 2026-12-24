import pytest
from fastapi.testclient import TestClient
from price.api import create_app
from price.db import DomainError
from price.discrepancies import Discrepancies
from price.models import CalculationInput
from tests.conftest import PASSWORD
from tests.test_notion_finance_ingest import _apply, _row


def test_cancel_draft(w):
    tx = w.tx()
    w.analyze(tx)
    args = w.owner, w.company, tx["id"]
    for revision, reason in [(1, " "), (2, "오래된 요청")]:
        with pytest.raises(DomainError):
            w.svc.cancel_transaction(*args, revision, reason)
    result = w.svc.cancel_transaction(*args, 1, "수정계산서")
    assert w.svc.cancel_transaction(*args, 1, "수정계산서") == result
    assert result["revision"] == 2
    history = w.svc.object_history(w.owner, w.company, "transaction", tx["id"])
    assert history["revisions"][0]["gross"] == 1100
    with pytest.raises(DomainError):
        w.analyze(tx)
    with w.db.connect() as c:
        assert c.execute("SELECT count(*) FROM audit WHERE action='transaction.cancelled' AND entity_id=?", (tx["id"],)).fetchone()[0] == 1
    period = w.closed_period()
    assert w.svc.readiness(w.owner, w.company, period["id"])["transactions"] == 0
    w.svc.calculate(w.owner, w.company, CalculationInput(period_id=period["id"]))
    assert w.svc.cancel_transaction(*args, 1, "수정계산서") == result
    with pytest.raises(DomainError) as error:
        w.svc.cancel_transaction(*args, 1, "다른 사유")
    assert error.value.code == "TRANSACTION_CANCELLED"


def test_closed_period_blocks_a_first_cancel(w):
    tx = w.tx()
    w.post(tx)
    w.closed_period()
    with pytest.raises(DomainError) as error:
        w.svc.cancel_transaction(w.owner, w.company, tx["id"], 1, "취소")
    assert error.value.code == "PERIOD_LOCKED"


def test_cancelled_original_is_exported_but_never_accepted_as_a_new_import(w):
    tx = w.tx(external_id="same-source")
    w.svc.cancel_transaction(w.owner, w.company, tx["id"], 1, "취소")
    with pytest.raises(DomainError) as error:
        w.tx(external_id="same-source")
    assert error.value.code == "TRANSACTION_CANCELLED"
    client = TestClient(create_app(w.db.path))
    assert client.post("/api/login", json={"username": w.owner.username, "password": PASSWORD}).status_code == 200
    base = f"/api/companies/{w.company}"
    assert client.get(base + "/transactions").json() == []
    exported = client.get(base + "/export").json()["objects"]["transaction"]
    assert [(row["id"], row["state"]) for row in exported] == [(tx["id"], "CANCELLED")]


def test_cancelled_page_is_not_shown_as_the_saved_amount(w):
    _apply(w.db, w.owner, w.company, [_row("page", classification="기타출금")])
    with w.db.connect() as c:
        tx, = w.db.list(c, w.company, "transaction")
    w.svc.cancel_transaction(w.owner, w.company, tx["id"], tx["revision"], "취소")
    _apply(w.db, w.owner, w.company, [_row("page", gross=2200, classification="기타출금", edited="2026-10-01T00:00:00.000Z")])
    item, = Discrepancies(w.svc).list(w.viewer, w.company)["items"]
    assert item["differences"] is None
    assert "saved_source_missing" in item["limitations"]


def test_posted_cannot_cancel(w):
    tx = w.tx()
    w.post(tx)
    with pytest.raises(DomainError) as error:
        w.svc.cancel_transaction(w.owner, w.company, tx["id"], 1, "취소")
    assert error.value.code == "POSTED_TRANSACTION"
