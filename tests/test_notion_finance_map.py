"""Synthetic fixtures only. Do not embed a real Notion snapshot."""
from datetime import date

import pytest

from pathlib import Path

from price.notion_finance_map import Hold, apply_external_amount_conflict, map_row, map_snapshot, purchase_match_verdict


def _row(**props):
    base = {
        "구분": "매입",
        "금액": 1000,
        "부가세": 100,
        "합계": 1100,
        "거래명": "합성 거래처 | 품목 | 2026-01-15",
        "자연키": "invoice|202601151234567890123456",
        "메모": "홈택스 승인번호: 202601151234567890123456",
        "실제 처리일": "2026-01-15",
    }
    base.update(props)
    return {"sourceId": props.pop("page", "page-synth-0001"), "properties": base}


def test_classification_and_keys():
    purchase = map_row(_row())
    assert purchase.kind == "invoice" and purchase.direction == "purchase"
    assert purchase.draft.tax_category == "standard"
    assert purchase.draft.deductible is None
    assert purchase.keys["notion-page"] == "page-synth-0001"
    assert purchase.keys["hometax-approval"] == "202601151234567890123456"
    assert purchase.draft.external_id == "notion-page:page-synth-0001"
    sale = map_row(_row(구분="매출", 자연키="userapproved|2026-02-01|sale", 메모="건별 파일 없음", page="page-sale"))
    assert sale.direction == "sale" and "hometax-approval" not in sale.keys
    receipt = map_row(_row(구분="기타입금", 금액=5000, 부가세=0, 합계=5000, 자연키="bank|x", 메모="", page="page-in"))
    payment = map_row(_row(구분="기타출금", 금액=5000, 부가세=0, 합계=5000, 자연키="bank|y", 메모="", page="page-out"))
    assert (receipt.kind, receipt.direction) == ("bank", "receipt")
    assert (payment.kind, payment.direction) == ("bank", "payment")
    assert receipt.draft.tax == 0 and receipt.draft.tax_category == "unknown"


def test_net_tax_gross_and_bank_tax_held_not_fixed():
    broken = map_row(_row(금액=3630000, 부가세=330000, 합계=3630000, page="page-inclusive"))
    assert broken.held
    assert broken.net == 3630000 and broken.gross == 3630000
    assert "not fixed" in broken.reason
    bank = map_row(_row(구분="기타출금", 금액=1000, 부가세=100, 합계=1100, page="page-bank-tax"))
    assert bank.held and "bank-only" in bank.reason
    assert bank.tax == 100


def test_nexias_style_external_conflict_is_hold_not_rewrite():
    """금액 equals the external gross (VAT-inclusive) and must not be rewritten."""
    page = "3bb33ddb-7425-8114-8769-d2a1e0c9bac2"
    approval = "202605221026052245410855"
    row = _row(
        page=page,
        금액=3300000,
        부가세=330000,
        합계=3630000,
        자연키=f"invoice|{approval}",
        메모=f"홈택스 승인번호: {approval}",
        거래명="합성 넥시아스 | license | 2026-05-22",
    )
    mapped = map_row(row)
    assert not mapped.held
    assert mapped.net == 3300000 and mapped.gross == 3630000
    external = {approval: (3000000, 300000, 3300000)}
    held = apply_external_amount_conflict(mapped, external)
    assert held.held
    assert held.net == 3300000 and held.tax == 330000 and held.gross == 3630000
    assert "not fixed" in held.reason
    report = map_snapshot([row], external)
    assert report.purchase_loaded_gross() == 0
    assert report.purchase_notion_gross() == 3630000
    assert report.holds[0].page_id == page


def test_matching_external_amounts_load():
    approval = "202601151234567890123456"
    row = _row()
    report = map_snapshot([row], {approval: (1000, 100, 1100)})
    assert len(report.loaded) == 1 and not report.holds


def test_approval_disagreement_and_missing_date():
    clash = map_row(_row(자연키="invoice|111111111111111111111111", 메모="홈택스 승인번호: 222222222222222222222222"))
    assert clash.held and "disagree" in clash.reason
    undated = map_row(_row(**{"실제 처리일": None, "거래명": "날짜 없음", "자연키": "", "메모": ""}))
    assert undated.held and "date" in undated.reason


def test_zero_tax_invoice_not_guessed():
    held = map_row(_row(금액=1000, 부가세=0, 합계=1000))
    assert held.held and "not fixed" in held.reason


def test_invoice_tax_allows_one_won_and_holds_two() -> None:
    within = map_row(_row(금액=1000, 부가세=99, 합계=1099, page="page-tax-minus-one"))
    above = map_row(_row(금액=1000, 부가세=101, 합계=1101, page="page-tax-plus-one"))
    rounded = map_row(_row(금액=276836, 부가세=27684, 합계=304520, page="page-tax-rounded"))
    low = map_row(_row(금액=1000, 부가세=98, 합계=1098, page="page-tax-minus-two"))
    high = map_row(_row(금액=1000, 부가세=102, 합계=1102, page="page-tax-plus-two"))
    assert not within.held and not above.held and not rounded.held
    assert low.held and high.held
    assert "10 percent" in low.reason and "10 percent" in high.reason

def test_event_date_from_processed_field():
    mapped = map_row(_row(**{"실제 처리일": "2026-08-13T18:58:00.000+09:00", "자연키": "", "메모": ""}))
    assert mapped.draft.event_date == date(2026, 8, 13)


@pytest.mark.parametrize("classification", ["매입", "매출"])
@pytest.mark.parametrize("processed", [None, "2026-08-13"])
def test_approval_supplies_invoice_date(classification, processed):
    mapped = map_row(_row(**{"구분": classification, "실제 처리일": processed, "거래명": "합성"}))
    assert mapped.draft.event_date == date(2026, 1, 15)


def test_invalid_approval_date_cannot_fall_back_to_processing_date():
    assert map_row(_row(자연키="invoice|202602311234567890123456", 메모="")).held


def test_unknown_classification():
    held = map_row(_row(구분="내부이체"))
    assert held.held


def test_verdict_fails_on_hardcoded_pass_string():
    hold = Hold(
        "3bb33ddb-7425-8114-8769-d2a1e0c9bac2",
        "매입",
        "amounts conflict",
        3300000,
        330000,
        3630000,
        approval_tail="0855",
        counterparty="주식회사 넥시아스",
        external_gross=3300000,
    )
    result = purchase_match_verdict(191_611_200, 194_911_200, [hold])
    blob = f"{result['status']} {result['hold_explains']}"
    assert result["status"] == "FAIL"
    assert result["gap"] == 3_300_000
    assert "PASS after hold resolved" not in blob
    assert "HOLD_EXPLAINS: 주식회사 넥시아스 …0855 held 3,630,000 vs Hometax 3,300,000 → gap closes if resolved" == result["hold_explains"]
    assert purchase_match_verdict(194_911_200, 194_911_200, [])["status"] == "PASS"
    script = Path(__file__).resolve().parents[1].joinpath("scripts/notion_finance_s2.py").read_text()
    assert "PASS after hold resolved" not in script
def test_labeled_approval_keeps_label_and_tail_is_not_merged():
    memo = "홈택스 승인번호: 20261015-41000021-b0009795"
    held = map_row(_row(자연키="bank|page-label", 메모=memo, page="page-label-tail"))
    assert held.held
    assert "not a complete 24-digit number" in held.reason
    assert held.approval_tail == "9795"
    assert "20261015-41000021-b0009795" not in held.reason


def test_missing_bank_tax_is_zero_not_invented_invoice_tax():
    bank = map_row(_row(구분="기타출금", 금액=100, 부가세=None, 합계=100, page="page-bank-empty-tax"))
    assert not bank.held and bank.tax == 0
    invoice = map_row(_row(부가세=None))
    assert invoice.held and "not fixed" in invoice.reason

def test_attachment_property_becomes_evidence_ref_without_amount_or_url():
    page = "page-attach"
    bare = map_row(_row(page=page))
    signed = "https://files.example.test/workspace/page/invoice.pdf?X-Amz-Signature=secret"
    attached = map_row(_row(page=page, 증빙=[{"name": "invoice.pdf", "type": "file", "file": {"url": signed, "expiry_time": "2026-10-31T00:00:00.000Z"}}]))
    assert not attached.held
    assert attached.draft.evidence_ids == [f"notion-file:{page}:1:invoice.pdf"]
    assert attached.net == bare.net and attached.tax == bare.tax and attached.gross == bare.gross
    assert "X-Amz" not in attached.draft.evidence_ids[0]
    assert "secret" not in attached.draft.evidence_ids[0]
    flattened = map_row(_row(page=page, 증빙=[signed, "receipt.json"]))
    assert flattened.draft.evidence_ids == [f"notion-file:{page}:1:invoice.pdf", f"notion-file:{page}:2:receipt.json"]
    empty = map_row(_row(page=page, 증빙={"type": "files", "files": [], "has_more": False}))
    assert empty.draft.evidence_ids == []
    incomplete = map_row(_row(page=page, 증빙={"type": "files", "files": [{"name": "partial.pdf"}], "has_more": True}))
    assert incomplete.held and "not fixed" in incomplete.reason
    assert incomplete.gross == bare.gross


def test_same_name_attachments_keep_distinct_refs():
    page = "page-dup"
    signed = "https://files.example.test/a.pdf?X-Amz-Signature=secret"
    other = "https://files.example.test/b.pdf?X-Amz-Signature=othersecret"
    same = map_row(_row(page=page, 증빙=[
        {"name": "invoice.pdf", "type": "file", "file": {"url": signed}},
        {"name": "invoice.pdf", "type": "file", "file": {"url": other}},
    ]))
    assert not same.held
    assert same.draft.evidence_ids == [
        f"notion-file:{page}:1:invoice.pdf",
        f"notion-file:{page}:2:invoice.pdf",
    ]
    assert same.net == 1000 and same.tax == 100 and same.gross == 1100
    assert "secret" not in "".join(same.draft.evidence_ids)
    identified = map_row(_row(page=page, 증빙=[
        {"id": "file-aaa", "name": "invoice.pdf", "type": "file", "file": {"url": signed}},
        {"name": "invoice.pdf", "type": "file_upload", "file_upload": {"id": "file-bbb"}, "file": {"url": other}},
    ]))
    assert identified.draft.evidence_ids == [
        f"notion-file:{page}:file-aaa:invoice.pdf",
        f"notion-file:{page}:file-bbb:invoice.pdf",
    ]
    repeated = map_row(_row(page=page, 증빙=[
        {"id": "file-aaa", "name": "invoice.pdf", "type": "file", "file": {"url": signed}},
        {"id": "file-aaa", "name": "invoice.pdf", "type": "file", "file": {"url": other}},
    ]))
    assert repeated.draft.evidence_ids == [
        f"notion-file:{page}:file-aaa:invoice.pdf",
        f"notion-file:{page}:2:file-aaa:invoice.pdf",
    ]
    poisoned = map_row(_row(page=page, 증빙=[
        {"id": signed, "name": "invoice.pdf", "type": "file", "file": {"url": signed}},
        {"id": other, "name": "invoice.pdf", "type": "file", "file": {"url": other}},
    ]))
    assert poisoned.draft.evidence_ids == [
        f"notion-file:{page}:1:invoice.pdf",
        f"notion-file:{page}:2:invoice.pdf",
    ]


