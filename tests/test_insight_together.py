from datetime import date

from price.balances import open_balances
from price.card_uses import Bank, debit_links, expense_rows, import_card_uses, load_card_uses, summary
from price.labels import Row, propose
from price.owner_facts import OwnerFacts, settle_candidates
from tests.conftest import World
from tests.test_card_uses import ITEM


def test_one_company_counts_each_invoice_and_card_purchase_once(w: World) -> None:
    day = date(2026, 9, 30)
    store = OwnerFacts(w.svc, w.owner, w.company)
    fact = store.create(dict(type="unbilled_sale", date="2026-09-01", party="가상물산",
                             supply=1000, tax=100), expected_revision=0)
    sale = w.tx(counterparty="가상물산")
    first = w.tx(direction="purchase", counterparty="(주)푸른.상사")
    second = w.tx(direction="purchase", counterparty="푸른상사", net=2000, tax=200, gross=2200)
    invoices = [sale, first, second]
    candidate, = settle_candidates(store.list_active(day), invoices)
    assert candidate["fact_id"] == fact["id"] and candidate["invoice_id"] == sale["id"]
    assert isinstance(fact["id"], str) and candidate["expected_revision"] == 1
    assert isinstance(candidate["invoice_id"], str)
    settled = store.settle(fact["id"], candidate["invoice_id"], expected_revision=1)
    assert settled["settled_by"] == sale["id"] and store.list_active(day) == []

    def bank(party: str, amount: int, memo: str, direction: str = "payment") -> Row:
        return Row(id=memo + party, kind="bank", direction=direction, counterparty=party,
                   memo=memo, event_date="2026-09-06", gross=amount)

    partial = bank("유한회사 가상물산", 400, "용역", "receipt")
    combined = bank("푸른 상사", 3300, "납품")
    bill = bank("테스트카드", 2200, "카드대금")
    debit = bank("가상호텔", 1100, "체크카드")
    other = bank("가상문구점", 1100, "체크카드")
    banks = [partial, combined, bill, debit, other]
    history = [Row(id=ident, event_date="2026-08-01", counterparty=party, gross=550,
                   direction=row["direction"], memo=row.get("memo", ""),
                   bank_nature={"origin": "owner", "value": "invoice_settlement"})
               for row, ident, party in [(partial, "과거입금", "가상물산"), (combined, "과거출금", "㈜푸른.상사")]]
    bills = [Row(id=str(t["id"]), direction=str(t["direction"]), event_date=str(t["event_date"]),
                 counterparty=str(t["counterparty"]), gross=t["gross"]) for t in invoices]
    labels = propose(history, banks, bills)
    cash: list[Bank] = []
    assert [(p["value"], p["kind"]) for p in labels] == [
        ("invoice_settlement", None), ("invoice_settlement", None), ("card_bill", None),
        ("debit_card", "travel_expense"), ("debit_card", "supplies_expense")]
    for row, label in zip(banks, labels, strict=True):
        assert label["decision"] == "decided" and label["id"] == row["id"]
        nature = {"value": label["value"]}
        if label["kind"]:
            nature["kind"] = label["kind"]
        cash.append(Bank(id=row["id"], kind="bank", direction=row["direction"], gross=row["gross"],
                         event_date=row["event_date"], counterparty=row["counterparty"],
                         memo=row.get("memo", ""), state="DRAFT", bank_nature=nature))
    transactions = invoices + [dict(t) for t in cash]
    balances = open_balances(transactions, [], day, [])
    assert balances["unclear"] == balances["advances"] == []
    assert balances["receivable"]["total"] == 700 and balances["payable"]["total"] == 0
    customer, = balances["receivable"]["parties"]
    line, = customer["invoices"]
    assert (line["id"], line["settled"], line["open"]) == (sale["id"], 400, 700)
    assert [(p["id"], p["how"]) for p in line["payments"]] == [(partial["id"], "oldest")]
    supplier, = balances["payable"]["parties"]
    assert sorted((p["id"], p["how"], p["amount"]) for i in supplier["invoices"]
                  for p in i["payments"]) == [(combined["id"], "combined", 1100),
                                              (combined["id"], "combined", 2200)]

    credit = ("가상소프트웨어", "가상택시")
    items = [dict(ITEM, memberStoreName=name, businessItems=None, **(
                 dict(usedDate="2026-08-10", cardNumber="****9999") if name in credit else {}))
             for name in ("가상소프트웨어", "가상택시", "가상유한회사호텔", "가상 문구점")]
    import_card_uses(w.svc, w.owner, w.company, items)
    uses = load_card_uses(w.svc, w.owner, w.company)
    ids = {u["memberStoreName"]: u["id"] for u in uses}
    assert debit_links(uses, cash, day) == {
        debit["id"]: ids["가상유한회사호텔"], other["id"]: ids["가상 문구점"]}
    expenses = expense_rows(uses, cash, day)
    assert len(expenses) == 4
    assert {e["id"]: (e["amount"], e["kind"]) for e in expenses} == {
        debit["id"]: (1100, "travel_expense"), other["id"]: (1100, "supplies_expense"),
        ids["가상소프트웨어"]: (1100, "commission_expense"), ids["가상택시"]: (1100, "travel_expense")}
    issuer = summary(uses, cash, day)["테스트카드"]
    assert issuer["bill_ids"] == [bill["id"]]
    assert (issuer["uses"], issuer["billed"], issuer["unbilled"], issuer["unexplained"]) == (2200, 2200, 0, 0)
