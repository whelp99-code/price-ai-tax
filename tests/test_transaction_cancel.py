import pytest
from price.db import DomainError
from price.models import CalculationInput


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
    with pytest.raises(DomainError) as error:
        w.svc.cancel_transaction(*args, 1, "수정계산서")
    assert error.value.code == "PERIOD_LOCKED"


def test_posted_cannot_cancel(w):
    tx = w.tx()
    w.post(tx)
    with pytest.raises(DomainError) as error:
        w.svc.cancel_transaction(w.owner, w.company, tx["id"], 1, "취소")
    assert error.value.code == "POSTED_TRANSACTION"
