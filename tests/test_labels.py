import json
import subprocess
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from price.bank_entries import NatureAnswer, choices
from price.bank_questions import GroupAnswer, groups, save_group
from price.db import Database
from price.labels import Row, enrich, evaluate, propose
from price.merchant_kinds import kind_of
from tests.conftest import World


def bank(ident: str = "new", party: str = "가상물산") -> Row:
    return Row(id=ident, counterparty=party, event_date="2026-02-01", direction="payment", gross=12500)


@pytest.mark.parametrize(("memo", "value"), [
    ("카드 대금", "card_bill"), ("국민건강보험", "social_insurance"),
    ("서쪽세무서", "other_tax"), ("예금이자", "interest_income"), ("1월 급여", "wage"),
])
def test_memo_wins_over_history(memo: str, value: str) -> None:
    row = bank()
    row["memo"] = memo
    if value == "interest_income":
        row["direction"] = "receipt"
    past = row.copy()
    past.update(id="past", bank_nature={"origin": "owner", "value": "own_transfer"})
    p, = propose([past], [row], [])
    assert p["decision"] == "decided" and p["value"] == value
    assert p["value"] in choices(row["direction"]) and p["basis"] == ["new"]


@pytest.mark.parametrize(("party", "kind"), [
    ("가상주유소", "vehicle_expense"), ("가상주차장", "vehicle_expense"),
    ("가상식당", "welfare_expense"), ("가상택시", "travel_expense"),
    ("가상철도", "travel_expense"), ("가상소프트웨어", "commission_expense"),
    ("가상페이먼츠", None), ("간편결제", None), ("가상병원식당", None), ("유흥주점", None),
])
def test_card_nature_survives_unclear_kind(party: str, kind: str | None) -> None:
    row = bank(party=party)
    row["bank_type"] = "체크카드"
    p, = propose([], [row], [])
    assert (p["value"], p["kind"]) == ("debit_card", kind)
    assert p["decision"] == ("decided" if kind else "ask")


def test_ambiguous_memo_does_not_pick_first_signal() -> None:
    row = bank()
    row.update(memo="월급", bank_type="카드대금")
    p, = propose([], [row], [])
    assert p["decision"] == "ask" and set(p["candidates"]) == {"wage", "card_bill"}


def test_industry_and_allocation_precedence() -> None:
    row = bank()
    row.update(memo="체크카드", industry="일반음식점")
    allocated = row.copy()
    allocated.update(id="linked", allocations=[{"id": "link", "invoice_id": "bill"}])
    card, linked = propose([], [row, allocated], [])
    assert card["kind"] == "welfare_expense"
    assert linked["value"] == "invoice_settlement" and linked["decision"] == "decided"
    assert linked["basis"] == ["linked", "link", "bill"]


@pytest.mark.parametrize("party", ["대표이사", "김가람", "현금인출", "가상병원", "가상유흥주점"])
def test_sensitive_even_with_history(party: str) -> None:
    prior = bank("old", party)
    prior["bank_nature"] = {"value": "insurance", "origin": "owner"}
    p, = propose([prior], [bank(party=party)], [])
    assert p["decision"] == "ask" and p["kind"] is None


def test_history_requires_consensus_and_identical_key() -> None:
    prior = bank("old")
    prior["bank_nature"] = {"value": "insurance", "origin": "preparer"}
    other = bank("other")
    other["bank_nature"] = {"value": "wage", "origin": "automatic"}
    different = bank("memo")
    different["memo"] = "별도 건"
    receipt = bank("in")
    receipt["direction"] = "receipt"
    p, unknown, changed, incoming = propose([prior, other], [bank(), bank("u", "미상업체"), different, receipt], [])
    assert (p["value"], p["decision"], p["basis"]) == ("insurance", "decided", ["new", "old"])
    assert [item["decision"] for item in (unknown, changed, incoming)] == ["ask"] * 3
    other["bank_nature"] = {"value": "wage", "origin": "owner"}
    conflict, = propose([prior, other], [bank()], [])
    assert conflict["decision"] == "ask" and conflict["candidates"] == ["insurance", "wage"]


def test_only_unique_open_invoice_after_fee() -> None:
    bill = bank("a", "(주)가상물산")
    bill.update(direction="purchase", gross=20000, open_amount=12000)
    other = bank("b")
    other.update(direction="purchase", open_amount=0)
    unique, = propose([], [bank()], [bill, other])
    assert unique["value"] == "invoice_settlement" and unique["basis"] == ["new", "a"]
    other["open_amount"] = 12000
    mixed, = propose([], [bank()], [bill, other])
    assert mixed["decision"] == "ask" and mixed["candidates"] == ["a", "b"]
    row = bank()
    row["bank_fee"] = 300
    assert propose([], [row], [bill])[0]["decision"] == "ask"


def test_holdout_never_learns_late_or_test_answers() -> None:
    rows = [bank("old"), bank("late", "가상상사"), bank("right"), bank("wrong"),
            bank("first", "가상상사"), bank("repeat", "가상상사")]
    for t in rows:
        t["bank_nature"] = {"origin": "owner", "value": "insurance"}
    rows[0]["event_date"] = rows[1]["event_date"] = "2026-01-01"
    rows[1]["bank_nature"] = {"origin": "owner", "value": "insurance", "answered_at": "2026-02-01"}
    rows[3]["bank_nature"] = {"origin": "owner", "value": "wage"}
    result = evaluate(rows, date(2026, 2, 1))
    assert result["coverage"] == result["precision"] == Decimal("0.5")
    assert result["decided"] == ["right", "wrong"] and result["correct"] == ["right"]
    assert evaluate([], date(2026, 2, 1))["precision"] is None


def test_cli_backup_repeat_and_owner_correction(w: World, tmp_path: Path) -> None:
    with w.db.transaction() as c:
        c.execute("UPDATE memberships SET role='viewer' WHERE user_id=?", (w.other_owner.id,))
    auto, human, unknown = [w.tx(kind="bank", direction="payment", tax=0, net=1100, counterparty=m)
                            for m in ("급여이체", "카드대금", "미확인")]
    saved = w.svc.record_bank_nature(w.preparer, w.company, human["id"],
                                     NatureAnswer(expected_revision=1, value="insurance"))
    target = tmp_path / "backups"
    cmd = [sys.executable, "scripts/label_new_rows.py", "--db", str(w.db.path), "--backup-dir", str(target)]

    def run(*flags: str):
        return json.loads(subprocess.check_output([*cmd, *flags], timeout=20))

    assert run()["applied"] == 0 and not target.exists()
    first = run("--apply")
    assert first["applied"] == 1
    backup = Database(Path(first["backup"]))
    with backup.connect() as c:
        assert "bank_nature" not in backup.active_transaction(c, w.company, auto["id"])
    assert run("--apply")["backup"] is None
    with w.db.connect() as c:
        current = w.db.active_transaction(c, w.company, auto["id"])
        assert current["revision"] == 2 and current["bank_nature"]["origin"] == "automatic"
        assert w.db.active_transaction(c, w.company, human["id"]) == saved
        assert w.db.active_transaction(c, w.company, unknown["id"])["revision"] == 1
        group, = [g for g in groups(w.svc, c, w.company) if g["automatic"]]
        assert group["suggestion"] == "직원 월급"
    save_group(w.svc, w.owner, w.company, GroupAnswer.model_validate({
        "rows": [{"id": auto["id"], "expected_revision": 2}], "answer": "카드값 결제"}))
    assert run("--apply")["applied"] == 0
    with w.db.connect() as c:
        final = w.db.active_transaction(c, w.company, auto["id"])
        assert final["revision"] == 3 and final["bank_nature"]["origin"] == "owner"
        assert final["bank_nature"]["value"] == "card_bill"


@pytest.mark.parametrize("purpose", ["물품대금 (부가세 포함)", "이체수수료 포함 송금"])
def test_a_typed_purpose_never_turns_a_large_transfer_into_a_tax_or_a_fee(purpose: str) -> None:
    row = bank()
    row.update(gross=8_000_500, business_purpose=purpose)
    assert propose([], [row], [])[0]["decision"] == "ask"
    row.update(memo="이체수수료")
    assert propose([], [row], [])[0]["decision"] == "ask"
    row.update(gross=500)
    assert propose([], [row], [])[0]["value"] == "bank_fee"


def test_original_documents_settle_what_the_ledger_title_leaves_open() -> None:
    bill = dict(bank("bill", "6월 납품 건"), kind="invoice", direction="purchase", gross=90000)
    rows = [bank("partner", "선급금 이체"), bank("person", "김하늘"), bank("stranger", "김바다"), bank("lunch", "가맹점")]
    rows[1]["gross"] = rows[2]["gross"] = 90500
    who = dict(bill=dict(party_id="1", party="(주)푸른유통", person="김하늘"),
               partner=dict(names=["(주)푸른유통"], guess="", transfer="타행송금"),
               person=dict(names=["김하늘"], guess="", transfer="타행송금"), stranger=dict(names=["김바다"], guess="", transfer="타행송금"),
               lunch=dict(names=["하늘상사"], guess="", transfer="체크카드"))
    use = dict(id="use", usedDate="2026-01-10", memberStoreName="하늘상사", businessTypes="음식점업", businessItems="한식", totalAmount=9000)
    got = {p["id"]: p for p in propose([], enrich(rows, [bill], who, [use]), [bill])}
    assert [got[i]["value"] for i in ("partner", "person")] == ["invoice_settlement"] * 2
    assert got["partner"]["decision"] == got["person"]["decision"] == "decided"
    assert got["stranger"]["decision"] == "ask"
    assert (got["lunch"]["value"], got["lunch"]["kind"]) == ("debit_card", "welfare_expense")


@pytest.mark.parametrize(("name", "industry", "kind"), [
    ("이마트24 하늘점", "소매업 편의점", "welfare_expense"), ("이마트 하늘점", "도소매 대형할인점", "supplies_expense"),
    ("하늘페이먼츠", "금융 기타 금융 지원 서비스업", None), ("하늘식당", "음식 유흥주점", None), ("하늘의원", "보건업 피부과", None),
    ("하늘상사", "숙박 및 음식점업 커피 전문점", "welfare_expense"),
])
def test_shop_kind_uses_the_registered_industry_and_leaves_private_places_open(name: str, industry: str, kind: str | None) -> None:
    assert kind_of(name, industry) == kind


def test_card_company_debit_and_a_wage_memo_need_no_earlier_answer() -> None:
    bill, wage, plain = bank("bill", "신한카드"), bank("wage", "김하늘"), bank("plain", "김하늘")
    wage["memo"] = "4월급여 김하늘"
    got = {p["id"]: (p["decision"], p["value"]) for p in propose([], [bill, wage, plain], [])}
    assert got == {"bill": ("decided", "card_bill"), "wage": ("decided", "wage"), "plain": ("ask", "unknown")}


def test_the_collectors_label_only_fills_in_the_question() -> None:
    row = bank("a", "김하늘")
    row["collected"] = "주주/임원/직원 차입금 상환"
    p, = propose([], [row], [])
    assert (p["decision"], p["value"]) == ("ask", "owner_related")
    row.update(counterparty="국민건강보험", collected="급여")
    assert propose([], [row], [])[0]["value"] == "social_insurance"
