from datetime import date
from decimal import Decimal

import pytest

from price import provisional
from price.owner_facts import OwnerFacts
from tests.conftest import World

START, END = date(2026, 1, 1), date(2026, 12, 31)


def invoice(key: str, net: int, tax: int = 0, **fields) -> provisional.Row:
    return dict(id=key, direction="sale", kind="invoice", counterparty="가상상사", event_date="2026-01-01",
                net=net, tax=tax, gross=net + tax, deductible=True, tax_category="standard" if tax else "exempt") | fields


def bank(key: str, amount: int, nature: str, **fields) -> provisional.Row:
    return dict(id=key, direction="payment", kind="bank", counterparty="가상상사", event_date="2026-01-02",
                gross=amount, bank_nature=dict(value=nature, origin="owner")) | fields


def annual(*rows, **fields) -> provisional.Row:
    books = dict(transactions=list(rows), identities={}, allocations=[], facts=[], card_uses=[]) | fields
    return provisional.statement(books, START, END)


def test_invoice_paid_once_and_fee_in_transfer() -> None:
    result = annual(invoice("매입", 10000, 1000, direction="purchase", use_type="resale"),
                    bank("이체", 11500, "invoice_settlement", counterparty="사업명"),
                    identities={"이체": {"names": ["가상상사"], "transfer": "타행송금"}})
    assert (result["cost_of_sales"], result["expenses"], result["profit"]) == (10000, 500, -10500)
    assert result["vat"]["due"] == -1000
    assert result["balance_check"]["difference"] == 0


def test_exempt_sale_and_signed_amendment() -> None:
    result = annual(invoice("면세", 7000), invoice("원본", 5000, 500),
                    invoice("수정", -5000, -500, event_date="2026-02-05"))
    assert result["revenue"] == 7000
    assert result["vat"]["due"] == 0
    assert result["lines"][0]["confirmed"] == 7000
    assert set(result["lines"][0]["ids"]) == {"면세", "원본", "수정"}


def card(key: str, status: str, day: str = "2026-05-01") -> provisional.Row:
    return dict(id=key, usedDate=day, totalAmount=11000, taxAmount=1000, cardCompany="가상카드",
                memberStoreName="가상문구", businessTypes="문구", deductionStatus=status)


def test_partial_card_bill_only_deducts_eligible_use() -> None:
    result = annual(bank("결제", 30000, "card_bill", event_date="2026-06-20", counterparty="가상카드"),
                    card_uses=[card("공제", "DEDUCTIBLE"), card("불공제", "NON_DEDUCTIBLE")])
    lines = {l["code"]: l for l in result["lines"]}
    assert lines["supplies_expense"]["estimated"] == 21000
    assert lines["unknown"]["unknown"] == 8000
    assert result["expenses"] == 29000
    assert result["vat"]["quarters"][1]["card_input"] == 1000
    assert result["balance_check"]["difference"] == 0


def test_asset_replaces_purchase_with_owner_schedule() -> None:
    fact = dict(id="자산", type="asset_in_use", date="2026-07-01", start_date="2026-07-01", state="ACTIVE",
                link="장비", life=5, method="straight", supply=1200000)
    result = annual(invoice("장비", 1200000, 120000, direction="purchase", use_type="resale"), facts=[fact])
    assert (result["cost_of_sales"], result["expenses"]) == (0, 120000)
    assert result["lines"][0]["ids"] == ["자산", "장비"]
    assert result["balance_check"]["difference"] == 0


def test_settled_fact_is_replaced_by_invoice_in_guarded_snapshot(w: World) -> None:
    facts = OwnerFacts(w.svc, w.owner, w.company)
    fact = facts.create(dict(type="unbilled_sale", party="가상상사", supply=1000, date="2026-01-01"), 0)
    sale = w.tx(counterparty="가상상사")
    facts.settle(str(fact["id"]), str(sale["id"]), 1)
    books = provisional.load(w.svc, w.viewer, w.company)
    before = provisional.statement(books, START, date(2026, 6, 30))
    after = provisional.statement(books, START, END)
    assert before["lines"][0]["estimated"] == 1000
    assert after["lines"][0]["confirmed"] == after["profit"] == 1000
    assert after["vat"]["due"] == 100


def test_owner_cash_is_not_profit_but_advance_has_deemed_interest() -> None:
    result = annual(bank("차입", 2000000, "owner_related", direction="receipt", counterparty="다른 사람"),
                    bank("가지급", 1000000, "owner_related", event_date="2026-01-01"))
    assert result["profit"] == 0
    assert result["corporate_tax"]["base"] == 46000
    netted = annual(bank("차입", 2000000, "owner_related", direction="receipt", event_date="2026-01-01"),
                    bank("가지급", 1000000, "owner_related", event_date="2026-01-01"))
    assert netted["corporate_tax"]["base"] == 0
    assert result["balance_check"]["difference"] == 0


def test_paid_quarter_is_closed_to_card_input() -> None:
    result = annual(invoice("매출", 100000, 10000), bank("납부", 9500, "vat", event_date="2026-04-27"),
                    card_uses=[card("사용", "DEDUCTIBLE", "2026-02-01")])
    q = result["vat"]["quarters"][0]
    # Half of the card tax explains the gap. The other half is still to be taken off in July, so all of it is no cost.
    assert (q["paid"], q["due"], q["card_input"], q["settled_less"], q["due_on"]) == (9500, 0, 1000, 0, "2026-04-27")
    assert result["vat"]["due"] == 0
    assert result["profit"] == 100000 - 10000 and result["balance_check"]["difference"] == 0
    # A gap larger than all card tax is not card tax.
    odd = annual(invoice("매출", 100000, 10000), bank("납부", 8000, "vat", event_date="2026-04-27"),
                 card_uses=[card("사용", "DEDUCTIBLE", "2026-02-01")])
    assert odd["vat"]["quarters"][0]["settled_less"] == 0


def test_loss_before_progressive_national_and_local_tax() -> None:
    loss = dict(type="opening_balance", balance_type="loss_carryforward", amount=10000000, date="2026-01-01",
                id="결손", state="ACTIVE")
    tax = annual(invoice("매출", 260000000), facts=[loss])["corporate_tax"]
    assert (tax["base"], tax["national"], tax["local"]) == (250000000, 30000000, 3000000)
    assert (tax["reduction"], tax["total"]) == (3000000, 30000000)
    assert (tax["due_on"], tax["local_due_on"]) == ("2027-03-31", "2027-04-30")


def test_floor_caps_an_otherwise_excessive_relief(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 10% reduction alone cannot hit the minimum; stress the same calculation at 50%.
    monkeypatch.setitem(provisional.LAW, 2026, {**provisional.LAW[2026], "조세특례제한법 §7": (Decimal(".50"), 100000000)})
    tax = annual(invoice("매출", 1000000))["corporate_tax"]
    assert (tax["minimum"], tax["reduction"], tax["total"]) == (70000, 30000, 80000)


def test_private_and_entertainment_excess_are_added_back() -> None:
    tax = annual(invoice("매출", 100000000), bank("개인", 1000000, "private"),
                 invoice("접대", 40000000, direction="purchase", expense_kind="entertainment_expense"))["corporate_tax"]
    assert tax["entertainment_limit"] == 36300000
    assert tax["base"] == 63700000


def test_unknown_supplier_excess_widens_tax_range() -> None:
    result = annual(invoice("매출", 1000000), invoice("매입", 100000, direction="purchase", use_type="resale"),
                    bank("이체", 140000, "invoice_settlement"))
    assert result["profit"] == 860000
    assert result["corporate_tax"]["range"] == {"low": 86000, "high": 90000}
    assert result["open_questions"][0]["amount"] == 40000


def test_missing_receipt_side_of_internal_transfer_is_not_balanced_away() -> None:
    rows = [invoice("매출", 100000, 10000), bank("입금", 110000, "invoice_settlement", direction="receipt"),
            bank("송금", 30000, "own_transfer"), bank("수취", 30000, "own_transfer", direction="receipt")]
    assert annual(*rows)["balance_check"]["difference"] == 0
    assert annual(*rows[:-1])["balance_check"]["difference"] == -30000


def test_unmarked_vat_is_estimated_once_with_explicit_exclusions() -> None:
    def purchase(key: str, **fields) -> provisional.Row:
        return invoice(key, 10000, 1000, direction="purchase", **({"deductible": None} | fields))

    result = annual(purchase("일반"), purchase("명시", deductible=True), purchase("제외", deductible=False),
                    purchase("면세", tax_category="exempt"), purchase("접대", invoice_kind="entertainment_expense"),
                    purchase("차량", passenger_car=True, vehicle_direct_business_exception=False))
    q = result["vat"]["quarters"][0]
    assert q["input"] == 2000
    assert (q["input_status"], q["estimated_input"]) == ("estimated", 1000)
    assert len(result["vat"]["assumptions"]) == 1
    assert result["profit"] == -64000
    assert result["open_questions"] == []


def test_july_payment_covers_unpaid_first_quarter_without_doubling_cash() -> None:
    result = annual(invoice("봄", 10000, 1000), invoice("여름", 20000, 2000, event_date="2026-06-30"),
                    bank("반기납부", 3000, "vat", event_date="2026-07-01"),
                    card_uses=[card("봄카드", "DEDUCTIBLE", "2026-02-01")])
    q1, q2, q3, q4 = result["vat"]["quarters"]
    assert [q["due"] for q in (q1, q2)] == [0, 0]
    assert [q["status"] for q in (q1, q2, q3, q4)] == ["confirmed", "confirmed", "estimated", "estimated"]
    assert (q1["card_input"], q1["paid"], q2["paid"]) == (0, 0, 3000)
    assert "반기납부" in q1["ids"]


def test_documented_unknowns_use_supplier_or_item_then_resale() -> None:
    result = annual(invoice("매출", 100000), invoice("장비", 10000, direction="purchase"),
                    invoice("용지", 2000, direction="purchase", counterparty="납품명"),
                    invoice("우편", 3000, direction="purchase", item="택배"),
                    identities={"용지": {"party": "가상문구"}})
    assert result["cost_of_sales"] == 10000
    assert {r["code"]: r["estimated"] for r in result["lines"] if r["code"] != "revenue"} == {
        "cost_of_sales": 10000, "supplies_expense": 2000, "communication_expense": 3000}
    assert result["corporate_tax"]["range"] == {"low": 8500, "high": 8500}
    assert result["open_questions"] == []


def test_owner_account_note_routes_costs() -> None:
    common = dict(date="2026-01-01", state="ACTIVE", party="가상상사")
    result = annual(facts=[dict(common, id="월급", type="accrued_cost", note="payroll_expense", supply=30000),
                           dict(common, id="납품", type="unbilled_cost", note="cost_of_sales", supply=5000)])
    assert {r["code"]: r["estimated"] for r in result["lines"]} == {"payroll_expense": 30000, "cost_of_sales": 5000}


def test_difference_is_explained_after_refunds_fees_and_overpayment() -> None:
    opening = dict(id="환급예정", type="opening_balance", balance_type="other", note="tax_receivable",
                   amount=8000, date="2026-01-01", state="ACTIVE")
    result = annual(invoice("매입", 10000, direction="purchase"), bank("이체", 12500, "invoice_settlement", bank_fee=500),
                    bank("반환", 1000, "", direction="receipt", bank_nature=None, event_date="2026-01-03"),
                    bank("환급", 8000, "tax_refund", direction="receipt"), bank("수수료", 300, "bank_fee", bank_fee=300),
                    bank("편도", 900, "own_transfer"), facts=[opening])
    check = result["balance_check"]
    assert check["difference"] == -900
    assert [(r["id"], r["amount"]) for r in check["difference_items"]] == [("편도", -900)]
    assert (check["assets"], check["liabilities"], result["expenses"]) == (-4700, 0, 1800)
    assert [q["id"] for q in result["open_questions"]] == ["이체"]


def test_only_largest_purpose_question_per_printed_payee_in_order() -> None:
    result = annual(bank("소액", 2000, "unknown"), bank("대액", 9000, "unknown", counterparty="다른제목"),
                    bank("중간", 5000, "unknown", counterparty="가상산업"),
                    identities={"소액": {"names": ["가상상회"]}, "대액": {"names": ["가상상회"]}})
    assert [(q["party"], q["amount"]) for q in result["open_questions"]] == [("가상상회", 9000), ("가상산업", 5000)]


def test_line_order_is_not_ledger_order() -> None:
    result = annual(invoice("원가", 2000, direction="purchase", use_type="resale"), invoice("매출", 9000),
                    bank("미정", 6000, "unknown"), bank("수수료", 300, "bank_fee"), bank("급여", 1000, "wage"))
    assert [r["code"] for r in result["lines"]] == [
        "revenue", "cost_of_sales", "payroll_expense", "commission_expense", "unknown"]


def test_withheld_tax_is_part_of_wages_and_a_named_purchase_leaves_the_owner_account() -> None:
    fact = dict(id="사실", type="accrued_cost", date="2026-03-02", party="가상몰", supply=70000, tax=0, state="ACTIVE",
                note="supplies_expense", link="입금")
    result = annual(bank("원천", 3000, "withholding_tax"), bank("입금", 70000, "owner_related", event_date="2026-03-02"), facts=[fact])
    lines = {l["code"]: l["amount"] for l in result["lines"]}
    assert lines == {"payroll_expense": 3000, "supplies_expense": 70000}
    assert result["corporate_tax"]["add_backs"]["법인세법 §52 인정이자"] == 0
    assert result["balance_check"]["difference"] == 0


def test_spending_without_purpose_or_record_is_not_a_tax_cost_but_stays_in_the_range() -> None:
    sale = invoice("매출", 1000000)
    seen = dict(card("승인", "NON_DEDUCTIBLE", "2026-03-02"), memberStoreName="가상상회", businessTypes="소매", totalAmount=40000)
    result = annual(sale, bank("송금", 30000, "unknown"), bank("체크", 20000, "debit_card", counterparty="하늘페이먼츠"),
                    bank("기록", 40000, "debit_card", counterparty="가상상회", event_date="2026-03-02"), card_uses=[seen])
    tax = result["corporate_tax"]
    assert result["profit"] == 910000
    assert tax["add_backs"]["법인세법 §19·§116 용도와 증빙이 없는 지출"] == 50000
    assert tax["base"] == 960000
    assert (tax["range"]["low"], tax["range"]["high"]) == (91000, 100000)


def test_private_shops_are_added_back_and_nights_out_are_entertainment_to_be_named() -> None:
    uses = [dict(card("밤", "NON_DEDUCTIBLE"), memberStoreName="하늘", businessTypes="음식 유흥주점"),
            dict(card("병원", "NON_DEDUCTIBLE"), memberStoreName="하늘의원", businessTypes="보건업")]
    result = annual(bank("결제", 22000, "card_bill", event_date="2026-06-20", counterparty="가상카드"), card_uses=uses)
    lines = {l["code"]: l["amount"] for l in result["lines"]}
    assert (lines["entertainment_expense"], lines["private"]) == (11000, 11000)
    assert {q["party"] for q in result["open_questions"]} == {"하늘", "하늘의원"}


def test_cash_receipt_only_lowers_the_open_quarter_tax() -> None:
    receipt = dict(card("현금", "DEDUCTIBLE", "2026-11-02"), cardCompany="현금영수증", source="cash")
    result = annual(invoice("매출", 100000, 10000, event_date="2026-11-01"), card_uses=[receipt])
    assert (result["vat"]["due"], result["profit"], result["balance_check"]["difference"]) == (9000, 101000, 0)


def test_the_known_next_card_bill_replaces_the_estimate() -> None:
    plan = dict(id="예정", type="planned_payment", date="2027-01-15", party="가상카드", supply=9000, tax=0, state="ACTIVE", note="card_bill")
    rows = [bank("결제", 11000, "card_bill", event_date="2026-12-15", counterparty="가상카드")]
    uses = [card("사용", "NON_DEDUCTIBLE", "2026-11-05")]
    assert annual(*rows, card_uses=uses)["expenses"] == 11000
    known = annual(*rows, card_uses=uses, facts=[plan])
    assert known["expenses"] == 20000 and known["balance_check"]["difference"] == 0
