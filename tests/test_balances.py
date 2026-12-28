from datetime import date

import pytest

from price.balances import open_balances
from price.db import DomainError
from price import provisional
from price.parties import identify


DAY = date(2026, 12, 31)


def row(ident, amount, direction="sale", party="한빛상사", day="2026-01-01", **extra):
    kind = "bank" if direction in ("receipt", "payment") else "invoice"
    return dict(id=ident, event_date=day, gross=amount, direction=direction, kind=kind,
                counterparty=party, **({"bank_nature": {"value": "invoice_settlement"}} | extra))


def report(*rows, links=(), opening=(), who=None, start=None):
    result = open_balances(list(rows), list(links), DAY, list(opening), who, start)
    for side in ("receivable", "payable"):
        section = result[side]
        assert section["total"] == sum(p["total"] for p in section["parties"])
        for party in section["parties"]:
            assert party["total"] == sum(i["open"] for i in party["invoices"])
            for line in party["invoices"]:
                assert line["total"] - line["open"] - line.get("short", 0) == line["settled"] == sum(
                    p["amount"] for p in line["payments"])
    return result


def lines(result, side="receivable"):
    return result[side]["parties"][0]["invoices"]


def test_partial_and_corporate_variants():
    r = report(row("i", 1001, party="주식회사 한빛상사"),
               row("a", 300, "receipt", "한빛 상사㈜"), row("b", 200, "receipt", "(주)한빛상사"))
    assert r["receivable"]["total"] == 501
    assert [p["id"] for p in lines(r)[0]["payments"]] == ["a", "b"]


def test_combined():
    r = report(row("a", 31), row("b", 50), row("c", 99), row("d", 81, "receipt"))
    assert [i["open"] for i in lines(r)] == [0, 0, 99]
    assert [i["payments"][0]["id"] for i in lines(r)[:2]] == ["d", "d"]


def test_split_without_consuming_other_invoice():
    r = report(row("a", 101), row("b", 140), row("c", 37, "receipt"), row("d", 64, "receipt"))
    assert [i["open"] for i in lines(r)] == [0, 140]
    assert [p["how"] for p in lines(r)[0]["payments"]] == ["oldest", "oldest"]


def test_fee_and_supplier_refund():
    r = report(row("i", 10000, "purchase"), row("p", 10500, "payment", bank_fee=500),
               row("r", 701, "receipt", day="2026-02-01"))
    assert r["payable"]["total"] == 701
    assert [(p["id"], p["amount"], p["fee"]) for p in lines(r, "payable")[0]["payments"]] == [("p", 10000, 500)]
    assert [(i["id"], i["open"]) for i in lines(r, "payable")] == [("i", 0), ("r", 701)]


@pytest.mark.parametrize("paid,expected", [("2026-01-10", ["paid", "credit"]), ("2026-02-10", ["credit", "paid"])])
def test_money_stays_with_the_invoice_that_stood_when_it_moved(paid, expected):
    r = report(row("old", 100), row("credit", -100, day="2026-02-01"),
               row("new", 100, day="2026-02-01"), row("paid", 100, "receipt", day=paid))
    assert [i["payments"][0]["id"] for i in lines(r)] == expected
    assert r["receivable"]["total"] == 0
    assert not r["unclear"]


def test_opening_after_current():
    r = report(row("i", 100), row("a", 100, "receipt"), row("b", 200, "receipt"),
               opening=[dict(party="한빛상사", direction="receivable", amount=301)])
    assert [(i["id"], i["open"]) for i in lines(r)] == [("opening:0", 101), ("i", 0)]


@pytest.mark.parametrize("amounts", [(100, 100), (10, 90, 40, 60)])
def test_an_unclear_pairing_still_lowers_the_party_total_and_says_it_is_estimated(amounts):
    r = report(*(row(str(n), amount) for n, amount in enumerate(amounts)), row("b", 100, "receipt"))
    assert r["receivable"]["total"] == sum(amounts) - 100
    assert "estimated" in {i["status"] for i in lines(r)} and not r["unclear"]


def test_many_invoices_are_paid_oldest_first_without_a_search():
    r = report(*(row(f"{n:02}", 10, day=f"2026-01-{n + 1:02}") for n in range(20)), row("b", 155, "receipt", day="2026-02-01"))
    assert [i["open"] for i in lines(r)] == [0] * 15 + [5] + [10] * 4


def test_the_original_documents_name_the_party_when_titles_do_not():
    issued = lambda number, name, person: dict(party_id=number, party=name, person=person)
    bank = lambda *names, transfer="타행송금": dict(names=list(names), guess="", transfer=transfer)
    r = report(row("a", 90000, "purchase", "9월 구매 건"), row("b", 50000, "purchase", "소나무설비"), row("c", 70000, "purchase", "소나무상사"),
               row("p", 90500, "payment", "선급금 이체"), row("q", 50500, "payment", "김하늘"),
               who=dict(a=issued("1", "(주)푸른바다유통", "이바람"), b=issued("2", "소나무설비", "김하늘"), c=issued("3", "소나무상사", "김하늘"),
                        p=bank("(주)푸른바다유"), q=bank("김하늘")))
    assert {p["party"]: p["total"] for p in r["payable"]["parties"]} == {"(주)푸른바다유통": 0, "소나무설비": 0, "소나무상사": 70000}


def test_a_payee_that_fits_two_suppliers_equally_is_asked():
    who = dict(a=dict(party_id="2", party="소나무설비", person="김하늘"), b=dict(party_id="3", party="소나무상사", person="김하늘"))
    r = report(row("a", 50000, "purchase", "소나무설비"), row("b", 70000, "purchase", "소나무상사"), row("q", 30000, "payment", "김하늘"), who=who)
    assert r["payable"]["total"] == 120000
    assert [(u["id"], sorted(u["candidates"])) for u in r["unclear"]] == [("q", ["소나무상사", "소나무설비"])]


def test_transfer_fee_is_learned_from_the_party_and_not_charged_inside_one_bank():
    rows = [row("a", 90000, "purchase"), row("b", 80000, "purchase"), row("p", 90500, "payment"), row("q", 30500, "payment")]
    outside = report(*rows, who={k: dict(names=[], guess="", transfer="타행송금") for k in "pq"})
    inside = report(*rows, who={k: dict(names=[], guess="", transfer="당행송금") for k in "pq"})
    assert (outside["payable"]["total"], inside["payable"]["total"]) == (50000, 49000)


def test_money_before_the_invoice_and_a_short_customer_payment():
    early = report(row("b", 100000, "receipt", day="2026-01-05"), row("i", 110000, day="2026-01-09"))
    assert early["receivable"]["total"] == 10000
    short = report(row("i", 100000), row("b", 99600, "receipt"))
    assert (short["receivable"]["total"], lines(short)[0]["short"], lines(short)[0]["status"]) == (0, 400, "estimated")


def test_our_extra_payment_is_shown_and_does_not_lower_a_later_bill():
    r = report(row("a", 70000, "purchase", day="2026-01-05"), row("p", 75000, "payment", day="2026-01-10"), row("b", 20000, "purchase", day="2026-01-20"))
    assert r["payable"]["total"] == 20000
    assert [(a["id"], a["amount"]) for a in r["advances"]] == [("p", 5000)]


def test_a_refund_first_returns_what_was_overpaid():
    r = report(row("i", 100000, "purchase"), row("p", 130000, "payment", day="2026-01-10"), row("r", 30000, "receipt", day="2026-01-20"))
    assert r["payable"]["total"] == 0 and not r["advances"]


def test_rows_before_the_opening_are_already_in_it():
    r = report(row("old", 5000, day="2025-12-01"), row("new", 7000), opening=[dict(party="한빛상사", direction="receivable", amount=5000)], start=date(2026, 1, 1))
    assert r["receivable"]["total"] == 12000


def test_cutoff_and_unmatched():
    r = report(row("f", 100, day="2027-01-01"), row("b", 100, "receipt"),
               row("p", 91, "purchase"), row("later", 91, "payment", day="2027-01-02"))
    assert r["as_of"] == "2026-12-31"
    assert r["payable"]["total"] == 91
    assert [(u["id"], u["candidates"]) for u in r["unclear"]] == [("b", [])]


def test_active_link_overrides_name_and_nature_only_for_allocated_amount():
    bank = row("b", 100, "receipt", bank_nature={"value": "owner_related"})
    r = report(row("a", 100), row("c", 60, party="푸른상회"), bank,
               links=[dict(bank_id="b", invoice_id="c", amount=60),
                      dict(bank_id="b", invoice_id="a", amount=40, released_by="undo")])
    assert [p["total"] for p in r["receivable"]["parties"]] == [100, 0]
    assert not r["unclear"]


def test_reserved_advance_cannot_pay_another_invoice():
    r = report(row("f", 60, day="2027-01-01"), row("i", 100), row("b", 100, "receipt"),
               links=[dict(bank_id="b", invoice_id="f", amount=60)])
    assert r["advances"][0]["amount"] == 60
    assert r["receivable"]["total"] == 60


def test_loader_company_guard(w):
    invoice = w.tx()
    assert [t["id"] for t in provisional.load(w.svc, w.viewer, w.company)["transactions"]] == [invoice["id"]]
    with pytest.raises(DomainError):
        provisional.load(w.svc, w.other_owner, w.company)


def test_a_sister_company_pays_only_the_one_bill_that_fits_exactly():
    who = {i: dict(party_id=n, party=p, person="") for i, n, p in (("a", "1", "한빛상사"), ("b", "2", "한빛상사소프트"), ("c", "1", "한빛상사"))}
    paid = report(row("a", 70000, party="한빛상사"), row("b", 50000, party="한빛상사소프트", day="2026-03-01"),
                  row("p", 70000, "receipt", "한빛상사소프트", day="2026-01-20"), who=who)
    assert {p["party"]: p["total"] for p in paid["receivable"]["parties"]} == {"한빛상사": 0, "한빛상사소프트": 50000}
    twice = report(row("a", 70000, party="한빛상사"), row("c", 70000, party="한빛상사"), row("b", 50000, party="한빛상사소프트", day="2026-03-01"),
                   row("p", 70000, "receipt", "한빛상사소프트", day="2026-01-20"), who=who)
    assert twice["receivable"]["total"] == 190000 and twice["advances"][0]["amount"] == 70000


def test_bank_identity_keeps_the_printed_balance_and_time():
    item = dict(transactionId=1, transactionAt="2026-03-02T10:20:30", transactionName="하늘상사", inAmount=0, outAmount=500.0, afterBalance=1500.0)
    tx = dict(row("b", 500, "payment", "하늘상사", day="2026-03-02"))
    who = identify([tx], {}, {}, [], [item])["b"]
    assert (who["balance"], who["at"], who["names"]) == (1500, "2026-03-02T10:20:30", ["하늘상사"])
    assert identify([tx], {}, {}, [], [dict(item, afterBalance=None)])["b"]["balance"] is None
