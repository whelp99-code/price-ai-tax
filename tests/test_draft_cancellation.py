from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from price.api import create_app
from price.db import DomainError
from price.models import AllocationInput, CalculationInput
from price.notion_finance_ingest import _link_approval
from price.notion_sync_match import compare_loaded_company
from price.worker import Queue
from tests.conftest import PASSWORD, World


def test_correct_date_preserves_origin_and_supersedes_draft(w: World) -> None:
    tx = w.tx()
    approval = "202608111234567890123456"
    _link_approval(w.db, w.company, approval, str(tx["id"]), str(tx["source_hash"]))
    w.analyze(tx)
    fixed = w.svc.correct_event_date(w.preparer, w.company, tx["id"], 1, approval)
    assert fixed["event_date"] == "2026-08-11" and fixed["revision"] == 2
    assert fixed["author"] == tx["author"] and fixed["source_hash"] == tx["source_hash"]
    with w.db.connect() as c:
        for kind in ("journal", "case"):
            assert [r["state"] for r in w.db.list(c, w.company, kind)] == ["SUPERSEDED"]
        assert c.execute("SELECT actor FROM audit WHERE entity_id=? AND action='transaction.event_date_corrected'",
                         (tx["id"],)).fetchone()[0] == w.preparer.id
        assert w.db.verify_audit(c, w.company)["valid"]


@pytest.mark.parametrize("block,code", [
    ("posted", "POSTED_TRANSACTION"), ("old", "PERIOD_LOCKED"), ("new", "PERIOD_LOCKED"),
    ("stale", "STALE_VERSION"), ("other", "APPROVAL_MISMATCH"), ("viewer", "FORBIDDEN"),
])
def test_date_correction_refuses_unsafe_change(w: World, block: str, code: str) -> None:
    tx = w.tx()
    approval = "202608111234567890123456"
    _link_approval(w.db, w.company, approval, str(tx["id"]), str(tx["source_hash"]))
    if block == "posted":
        w.post(tx)
    if block in ("old", "new"):
        day = tx["event_date"] if block == "old" else "2026-08-11"
        with w.db.transaction() as c:
            w.db.create(c, w.company, "period", {"start": day, "end": day, "closed": True})
    with pytest.raises(DomainError) as error:
        w.svc.correct_event_date(w.viewer if block == "viewer" else w.owner, w.company, tx["id"],
                                 2 if block == "stale" else 1, "other" if block == "other" else approval)
    assert error.value.code == code
    assert w.svc.get_object(w.owner, w.company, "transaction", tx["id"])["event_date"] == tx["event_date"]


def test_cancel_refusals_leave_draft_unchanged(w: World) -> None:
    tx = w.tx()
    ident = tx["id"]
    for actor, key, reason, code in [
        (w.viewer, ident, "취소", "FORBIDDEN"),
        (w.owner, "absent", "취소", "NOT_FOUND"),
        (w.owner, ident, "  ", "REASON_REQUIRED"),
    ]:
        with pytest.raises(DomainError) as error:
            w.svc.cancel_transaction(actor, w.company, key, 1, reason)
        assert error.value.code == code
    assert w.svc.get_object(w.viewer, w.company, "transaction", ident)["revision"] == 1


def test_cancel_http_retains_history_but_removes_work_and_period_amounts(w: World) -> None:
    tx = w.tx()
    w.analyze(tx)
    w.post(w.tx())
    with TestClient(create_app(w.db.path)) as client:
        login = client.post("/api/login", json={"username": w.owner.username, "password": PASSWORD})
        client.headers["x-csrf-token"] = login.json()["csrf"]
        path = f"/api/companies/{w.company}/transactions"
        url = f"{path}/{tx['id']}/cancel"
        body = {"expected_revision": 1, "reason": "합성 수정계산서"}
        assert client.post(url, json={**body, "expected_revision": 2}).status_code == 409
        result = client.post(url, json=body)
        assert result.status_code == 200
        saved = result.json()
        assert saved["cancelled_by"] == w.owner.id
        assert datetime.fromisoformat(saved["cancelled_at"]).tzinfo
        assert client.post(url, json=body).json() == saved
        assert saved in client.get(path + "?include_cancelled=true").json()
    with w.db.connect() as c:
        for kind in ("journal", "case"):
            assert [r["state"] for r in w.db.list(c, w.company, kind)
                    if r["transaction_id"] == tx["id"]] == ["SUPERSEDED"]
        assert c.execute("SELECT count(*) FROM audit WHERE entity_id=? AND action='transaction.cancelled'",
                         (tx["id"],)).fetchone()[0] == 1
    period = w.closed_period()["id"]
    assert w.svc.readiness(w.owner, w.company, period)["transactions"] == 1
    calc = w.svc.calculate(w.owner, w.company, CalculationInput(period_id=period))
    assert calc["totals"]["sales_net"] == 1000
    with pytest.raises(DomainError) as error:
        Queue(w.svc).enqueue(w.owner, w.company, tx["id"])
    assert error.value.code == "TRANSACTION_CANCELLED"


def test_cancelled_purchase_does_not_inflate_matching_totals(w: World) -> None:
    tx = w.tx(direction="purchase")
    w.svc.cancel_transaction(w.owner, w.company, tx["id"], 1, "취소")
    comparison = compare_loaded_company(w.db.path, loaded_by_class={}, loadable=0, purchase_gross=0, hold_count=0)
    assert comparison["classMatch"] and comparison["purchaseGrossMatch"]


def test_allocated_pair_cannot_be_cancelled(w: World) -> None:
    invoice = w.tx()
    bank = w.tx(kind="bank", direction="receipt", tax=0, gross=1000)
    w.svc.allocate(w.owner, w.company, AllocationInput(
        bank_id=str(bank["id"]), invoice_id=str(invoice["id"]), amount=500, reason="일부 배분"))
    for tx in w.svc.list_objects(w.owner, w.company, "transaction"):
        with pytest.raises(DomainError) as error:
            w.svc.cancel_transaction(w.owner, w.company, tx["id"], tx["revision"], "취소")
        assert error.value.code == "ALLOCATED_TRANSACTION"
        assert w.svc.get_object(w.viewer, w.company, "transaction", tx["id"]) == tx
