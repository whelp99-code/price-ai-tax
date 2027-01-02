import json
from datetime import date

import pytest

from price.db import DomainError
from price.owner_facts import OwnerFacts, Row, settle_candidates, yearly
from tests.conftest import World

SALE: Row = {"type": "unbilled_sale", "date": "2026-09-01", "party": "테스트 고객",
             "supply": 1000, "tax": 100, "note": "납품 완료"}
DAY = date(2026, 9, 1)


@pytest.fixture
def facts(w: World) -> OwnerFacts:
    return OwnerFacts(w.svc, w.owner, w.company)


@pytest.mark.parametrize("kind", ["unbilled_sale", "unbilled_cost", "accrued_cost",
                                  "planned_receipt", "planned_payment"])
def test_effective_date_keeps_future_cash_plans(facts: OwnerFacts, kind: str) -> None:
    row = facts.create(dict(SALE, type=kind), 0)
    assert row["type"] == kind
    assert facts.list_active(DAY) == [row]
    expected = [row] if kind.startswith("planned_") else []
    assert facts.list_active(date(2026, 8, 31)) == expected


@pytest.mark.parametrize("balance", ["receivable", "payable", "cash", "loss_carryforward", "other"])
def test_opening_amount_is_not_taxable_supply(facts: OwnerFacts, balance: str) -> None:
    row = facts.create({"type": "opening_balance", "balance_type": balance, "amount": 300,
                        "party": "가상상사", "date": "2026-01-01"}, 0)
    assert (row["balance_type"], row["amount"], row["tax"]) == (balance, 300, 0)


@pytest.mark.parametrize("role", ["viewer", "reviewer", "other_owner"])
def test_unauthorized_writer_cannot_create(w: World, role: str) -> None:
    with pytest.raises(DomainError) as err:
        OwnerFacts(w.svc, getattr(w, role), w.company).create(SALE, 0)
    assert err.value.status == (404 if role == "other_owner" else 403)


@pytest.mark.parametrize("amount", [True, 10.5, -1])
def test_rejects_invalid_money(facts: OwnerFacts, amount: int | float) -> None:
    with pytest.raises(DomainError) as err:
        facts.create(json.loads(json.dumps(dict(SALE, supply=amount))), 0)
    assert err.value.code == "INVALID_MONEY"


def test_stale_replace_creates_no_successor(facts: OwnerFacts) -> None:
    row = facts.create(SALE, 0)
    with pytest.raises(DomainError) as err:
        facts.replace(str(row["id"]), dict(SALE, supply=2000), 2)
    assert err.value.code == "STALE_VERSION"
    assert facts.list_active(DAY) == [row]


def test_history_audit_and_withdrawn_statement_remain_readable(w: World, facts: OwnerFacts) -> None:
    old = str(facts.create(SALE, 0)["id"])
    preparer = OwnerFacts(w.svc, w.preparer, w.company)
    new = preparer.replace(old, dict(SALE, supply=2000), 1)
    assert (new["replaces"], new["said_by"]) == (old, w.preparer.id)
    original = facts.get(old)
    assert (original["state"], original["replaced_by"], original["supply"]) == ("REPLACED", new["id"], 1000)
    assert facts.list_active(DAY) == [new]
    ident = str(new["id"])
    facts.withdraw(ident, 1)
    assert facts.get(ident)["state"] == "WITHDRAWN"
    assert facts.list_active(DAY) == []
    with w.db.connect() as c:
        history = c.execute("SELECT * FROM object_history WHERE company_id=? AND id=?", (w.company, old))
        assert w.db.unpack(history.fetchone())["state"] == "ACTIVE"
        actions = c.execute("SELECT action FROM audit WHERE company_id=? AND entity_id IN (?,?) ORDER BY seq",
                            (w.company, old, ident))
        assert [a[0] for a in actions] == ["owner_fact.created", "owner_fact.created",
                                           "owner_fact.replaced", "owner_fact.withdrawn"]
    assert w.svc.list_objects(w.owner, w.company, "journal") == []


def test_only_matching_invoice_proposed_once_and_claimed_once(w: World, facts: OwnerFacts) -> None:
    row = facts.create(SALE, 0)
    invoice = w.tx()
    others = [dict(invoice, id="다른회사", counterparty="가상상사"),
              dict(invoice, id="매입", direction="purchase"), dict(invoice, id="차액", net=999),
              dict(invoice, id="취소", state="CANCELLED"), dict(invoice, id="통장", kind="bank")]
    assert settle_candidates([row], [invoice, *others, invoice]) == [
        {"fact_id": row["id"], "invoice_id": invoice["id"], "expected_revision": 1}]
    saved = facts.settle(str(row["id"]), str(invoice["id"]), 1)
    assert (saved["state"], saved["settled_by"]) == ("SETTLED", invoice["id"])
    assert facts.list_active(DAY) == []
    second = facts.create(SALE, 0)
    with pytest.raises(DomainError) as err:
        facts.settle(str(second["id"]), str(invoice["id"]), 1)
    assert err.value.code == "INVOICE_MISMATCH"
    assert w.svc.list_objects(w.owner, w.company, "journal") == []


@pytest.mark.parametrize("life,expected", [(4, 264), (5, 225), (6, 197), (7, 174), (8, 156)])
def test_declining_includes_partial_first_month(w: World, facts: OwnerFacts, life: int, expected: int) -> None:
    tx = w.tx(direction="purchase", event_date="2026-06-30")
    asset = facts.create(dict(SALE, type="asset_in_use", link=tx["id"], start_date="2026-07-21",
                              life=life, method="declining"), 0)
    assert yearly(asset, 2026) == {"amount": expected, "months": 6, "year": 2026,
                                  "fact_id": asset["id"], "transaction_id": tx["id"], "status": "estimated"}
    if life == 5:
        assert yearly(asset, 2027)["amount"] == 349


def test_straight_line_preserves_odd_won_and_stops_after_life() -> None:
    asset: Row = dict(SALE, id="장비", link="매입", method="straight", life=4, supply=1001,
                      start_date="2026-07-31", type="asset_in_use")
    assert [yearly(asset, y)["amount"] for y in range(2025, 2032)] == [0, 125, 250, 250, 250, 126, 0]


def test_a_plan_keeps_its_invoice_and_its_first_moment_when_changed(w: World, facts: OwnerFacts) -> None:
    told = facts.create(dict(type="unbilled_sale", date="2026-09-12", party="창고 공사", supply=1000, tax=100), 0)
    sale, cost = w.tx(), w.tx(direction="purchase", counterparty="공급사")
    with pytest.raises(DomainError, match="견줄 수 있는"):
        facts.bill(told["id"], cost["id"], True, 1)
    paired = facts.bill(told["id"], sale["id"], True, 1)
    assert paired["billed_by"] == [sale["id"]] and facts.bill(told["id"], sale["id"], False, 2)["billed_by"] == []
    facts.bill(told["id"], sale["id"], True, 3)
    changed = facts.edit(told["id"], dict(supply=1500), 4)
    assert (changed["supply"], changed["tax"], changed["billed_by"], changed["said_at"]) == (1500, 100, [sale["id"]], told["said_at"])
    w.svc.cancel_transaction(w.owner, w.company, sale["id"], sale["revision"], "잘못 끊음")
    assert facts.edit(changed["id"], dict(date="2026-09-20"), changed["revision"]).get("billed_by", []) == []
