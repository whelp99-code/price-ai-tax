import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from price.card_uses import (Bank, Input, Purchase, debit_links, expense_rows, import_card_uses,
                             load_card_uses, purchases, summary)
from price.db import Database, DomainError
from price.merchant_kinds import kind_of
from price.models import CompanyInput
from price.service import Service
from tests.conftest import PASSWORD, World

DAY = date(2026, 9, 10)
ITEM: Input = dict(usedDate="2026-09-05", cardCompany="테스트카드", cardNumber="****1234",
                   memberStoreName="가상 문구점", memberStoreRegNumber="시험", businessTypes="소매",
                   businessItems="사무용품", supplyAmount=1000, taxAmount=100, serviceAmount=0,
                   totalAmount=1100, deductionStatus="DEDUCTIBLE", note="")


def bank(ident: str, nature: str = "debit_card") -> Bank:
    return Bank(id=ident, kind="bank", direction="payment", gross=1100, event_date="2026-09-08",
                counterparty="체크-가상문구점" if nature == "debit_card" else "테스트카드 결제",
                memo="", state="DRAFT", bank_nature={"value": nature})


def test_cli_preview_backup_and_multiset_replay(tmp_path: Path) -> None:
    path = tmp_path / "test.sqlite3"
    svc = Service(Database(path))
    company, actor = svc.auth.bootstrap(CompanyInput(name="시험 회사"), "test-owner", PASSWORD)
    source = tmp_path / "rows.json"
    source.write_text(json.dumps([ITEM, ITEM, dict(ITEM, totalAmount=-550, deductionStatus="NOT_DEDUCTIBLE")]))
    cmd = [sys.executable, "scripts/import_card_uses.py", "--db", str(path), "--file", str(source),
           "--backup-dir", str(tmp_path / "backups")]
    assert json.loads(subprocess.check_output(cmd))["pending"] == 3
    assert load_card_uses(svc, actor, company) == []
    applied = json.loads(subprocess.check_output([*cmd, "--apply"]))
    assert applied["created"] == 3
    assert load_card_uses(Service(Database(applied["backup"])), actor, company) == []
    assert json.loads(subprocess.check_output([*cmd, "--apply"]))["created"] == 0
    rows = load_card_uses(svc, actor, company)
    assert len({r["id"] for r in rows}) == 3
    assert sorted((r["totalAmount"], r["deductionStatus"]) for r in rows) == [
        (-550, "NOT_DEDUCTIBLE"), (1100, "DEDUCTIBLE"), (1100, "DEDUCTIBLE")]
    with svc.db.connect() as c:
        assert c.execute("SELECT count(*) FROM audit WHERE action='card_use.created'").fetchone()[0] == 3


def test_guard_and_invalid_money_leave_no_partial_import(w: World) -> None:
    with pytest.raises(DomainError, match="권한"):
        import_card_uses(w.svc, w.viewer, w.company, [ITEM])
    with pytest.raises(DomainError, match="금액"):
        import_card_uses(w.svc, w.owner, w.company, [ITEM, dict(ITEM, totalAmount=True)])
    assert load_card_uses(w.svc, w.owner, w.company) == []


@pytest.fixture
def uses(w: World) -> list[Purchase]:
    import_card_uses(w.svc, w.owner, w.company, [ITEM])
    return load_card_uses(w.svc, w.owner, w.company)


def test_net_credit_refund_and_bill_is_not_spend(uses: list[Purchase]) -> None:
    uses = [Purchase(**{**u, "usedDate": "2026-08-10"}) for u in uses]
    refund = uses[0].copy()
    refund.update(id="취소", totalAmount=-330, deductionStatus="미정")
    cards = [*uses, refund]
    bills = [bank("결제", "card_bill")]
    rows = expense_rows(cards, bills, DAY)
    assert [(r["amount"], r["deductionStatus"]) for r in rows] == [(1100, "DEDUCTIBLE"), (-330, "미정")]
    totals = summary(cards, bills, DAY)["테스트카드"]
    assert [totals[k] for k in ("uses", "billed", "unbilled", "unexplained")] == [770, 1100, 0, 330]
    assert totals["bill_ids"] == ["결제"]
    assert summary(cards, bills, date(2026, 9, 6))["테스트카드"]["unbilled"] == 770


def test_check_card_counts_bank_once_and_carries_industry(uses: list[Purchase]) -> None:
    banks = [bank("출금")]
    assert debit_links(uses, banks, DAY) == {"출금": uses[0]["id"]}
    row, = expense_rows(uses, banks, DAY)
    assert row["source_ids"] == ["출금", uses[0]["id"]]
    assert (row["kind"], row["amount"], row["deductionStatus"]) == ("supplies_expense", 1100, "DEDUCTIBLE")
    assert summary(uses, banks, DAY)["테스트카드"]["uses"] == 0
    assert kind_of("시험 문구", "주유소") == "vehicle_expense"
    assert kind_of("시험 상점", "소매") is None


def test_reject_mismatch_and_ambiguity_on_either_side(uses: list[Purchase]) -> None:
    late, other, different = bank("지연"), bank("다른 곳"), bank("금액")
    late["event_date"], other["counterparty"], different["gross"] = "2026-09-09", "별도상점", 1101
    assert debit_links(uses, [late, other, different], DAY) == {}
    assert debit_links(uses, [bank("가"), bank("나")], DAY) == {}
    second = uses[0].copy()
    second["id"] = "두번째"
    cards = [*uses, second]
    assert debit_links(cards, [bank("가")], DAY) == {}
    assert [r["amount"] for r in expense_rows(cards, [bank("가")], DAY)] == [1100, None, None]
    kept = summary(cards, [bank("가")], DAY)["테스트카드"]
    assert (kept["uses"], kept["status"]) == (0, "unknown")


def test_the_collected_hometax_list_is_read_without_its_full_card_number():
    row, = purchases([dict(usedDate="2026-03-02", cardCompany="가상카드", cardNo="4000001234567890", cardNoDisplay="400000●●●●●●7890",
                           memberStoreName="하늘식당", memberStoreCorpNo="1", businessTypes="음식점업", businessItems="한식", supplyValue=10000,
                           taxAmount=1000, tip=0, totalAmount=11000, deductionStatus="DEDUCTIBLE", note=None)])
    assert row["cardNumber"] == "400000●●●●●●7890" and row["totalAmount"] == 11000
    assert "4000001234567890" not in str(row)


def test_an_approval_counts_until_the_hometax_record_arrives(uses: list[Purchase]) -> None:
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=None, cancelType="NONE",
                    usedAt="2026-03-01T21:00:00", memberStoreName="하늘식당", memberStoreCorpNo="1", memberStoreType="한식")
    seen, abroad, undone = purchases([approval, dict(approval, approvalNo="78", memberStoreCorpNo="", memberStoreName="OPENAI", usedKrwAmount=5000),
                              dict(approval, approvalNo="79", cancelType="FULL_CANCEL")])
    assert undone["totalAmount"] == 0
    filed = dict(uses[0], id="filed", usedDate="2026-03-02", memberStoreRegNumber="1", totalAmount=11000, cardNumber="400000******7890", cardCompany="가상카드")
    assert sorted(r["amount"] for r in expense_rows([seen, abroad], [], DAY)) == [5000, 11000]
    rows = expense_rows([seen, abroad, Purchase(**filed)], [], DAY)
    assert sorted((r["id"], r["amount"]) for r in rows) == sorted([("filed", 11000), (abroad["id"], 5000)])
    assert set(summary([abroad, Purchase(**filed)], [], DAY)) == {"가상카드"}


def test_other_purchases_of_a_check_card_are_not_added_again(uses: list[Purchase]) -> None:
    other = Purchase(**{**uses[0], "id": "다른 이름", "memberStoreName": "결제대행", "totalAmount": 2200})
    late = Purchase(**{**uses[0], "id": "짝 없음", "memberStoreName": "먼 상점", "totalAmount": 3300})
    paid = Bank(**{**bank("둘째"), "gross": 2200, "counterparty": "모르는 이름"})
    rows = {str(r["id"]): r["amount"] for r in expense_rows([*uses, other, late], [bank("출금"), paid], DAY)}
    assert rows == {"출금": 1100, "둘째": 2200, "짝 없음": None}
