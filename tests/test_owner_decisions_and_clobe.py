from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from price.bank_entries import NatureAnswer
from price.clobe_ledger import apply_plan, cancelled_after_recording, ledger_state, pending_count, plan_bank, plan_invoices
from price.db import Database
from price.models import CompanyInput
from price.notion_finance_ingest import apply_drafts, edited_index
from price.notion_finance_map import Hold, Mapped, map_snapshot
from price.owner_decisions import OwnerDecision
from price.service import Service

AFTER = date(2026, 11, 13)


def _decision(day, gross, party, treatment):
    return OwnerDecision(event_date=date.fromisoformat(day), gross=gross, party=party, treatment=treatment, evidence="synthetic", decided_on=date(2026, 12, 19))


def _notion(page, kind, gross, title, day, tax=0, approval="") -> Mapping[str, Any]:
    return {"sourceId": page, "properties": {
        "구분": kind, "금액": gross - tax, "부가세": tax, "합계": gross, "거래명": title, "실제 처리일": day,
        "자연키": f"invoice|{approval}" if approval else f"bank-tx-{page}",
    }}


def _tx(ident, at, balance, out=0, income=0, name="거래처"):
    return {"transactionId": ident, "transactionAt": at, "afterBalance": float(balance), "outAmount": float(out), "inAmount": float(income), "transactionName": name, "transactionDescription": "적요"}


def _invoice(ident, total, day="2026-11-20", kind="PURCHASE", tax_type="NORMAL"):
    tax = 0 if tax_type == "TAX_FREE" else round(total / 11)
    return {"id": ident, "type": kind, "reportingDate": day, "supplyValue": float(total - tax), "taxAmount": float(tax), "totalAmount": float(total), "taxationType": tax_type,
            "supplierCompanyName": "공급사", "contractorCompanyName": "고객사", "supplierRegNumber": "1", "contractorRegNumber": "2", "repItems": "품목"}


@pytest.fixture
def ledger(tmp_path: Path):
    db = Database(tmp_path / "scratch.sqlite3")
    company, actor = Service(db).auth.bootstrap(CompanyInput(name="scratch-clobe"), "scratch-clobe", "scratch-secret-clobe")
    return db, company, actor


def _ingest(ledger, rows, decisions=None):
    db, company, actor = ledger
    return apply_drafts(db, actor, company, map_snapshot(rows, {}, decisions), edited_index(rows))


def _bodies(ledger):
    db, company, _actor = ledger
    with db.connect() as c:
        return db.list(c, company, "transaction")


@pytest.fixture
def correction_cli(ledger, tmp_path):
    _ingest(ledger, [
        _notion("first", "매출", 3300, "합성 고객", "2026-11-17", 300, "202611171111111111111111"),
        _notion("second", "매출", 3300, "합성 프로젝트", "2026-11-18", 300),
    ])
    for prefix, content in [
        ("tx", [_tx(9, "2026-11-21", 750, out=250)]),
        ("inv-sale", []),
        ("inv-purchase", [_invoice("202611202222222222222222", 4400)]),
    ]:
        (tmp_path / f"{prefix}-1.json").write_text(json.dumps(
            dict(content=content, totalElements=len(content), hasNext=False)))
    command = [sys.executable, "scripts/ledger_corrections.py", "--db", str(ledger[0].path),
               "--export-dir", str(tmp_path)]

    def run(decisions=None):
        args = []
        if decisions is not None:
            path = tmp_path / "decisions.json"
            path.write_text(json.dumps(decisions))
            args = ["--apply", "--decisions", str(path), "--backup-dir", str(tmp_path / "backup")]
        return json.loads(subprocess.check_output(command + args))

    return run


def test_bank_cli_links_original_pages_to_existing_and_new_rows_once(ledger, tmp_path):
    import hashlib
    db, company, actor = ledger
    rows = [_tx(71, '2026-11-21', 900, out=100), _tx(72, '2026-11-22', 800, out=100)]
    apply_plan(db, actor, company, [plan_bank(rows[:1], [], AFTER, [])])
    raw = json.dumps({'content': rows}, indent=2).encode()
    (tmp_path / 'tx-1.json').write_bytes(raw)
    (tmp_path / 'inv-sale-1.json').write_text('{"content":[]}')
    command = [sys.executable, 'scripts/clobe_ledger_import.py', '--db', str(db.path), '--export-dir', str(tmp_path),
               '--after', str(AFTER), '--apply', '--backup-dir', str(tmp_path / 'backup')]
    assert json.loads(subprocess.check_output(command))['bank_links'] == 2
    before = _bodies(ledger)
    second = json.loads(subprocess.check_output(command))
    assert (second['created'], second['conflicts'], second['bank_links']) == (0, [], 0)
    assert _bodies(ledger) == before
    with db.connect() as c:
        blob, = c.execute('SELECT id,content,sha256 FROM blobs')
        assert blob['content'] == raw and blob['sha256'] == hashlib.sha256(raw).hexdigest()
        assert [t['evidence_ids'] for t in before] == [[blob['id']], [blob['id']]]
        assert db.verify_audit(c, company)['valid']
    # Tomorrow's export has different bytes; rows that already carry a bank page must not move.
    (tmp_path / 'tx-1.json').write_text(json.dumps({'content': [*rows, _tx(73, '2026-11-23', 700, out=100)]}))
    third = json.loads(subprocess.check_output([*command[:-1], str(tmp_path / 'next-day')]))
    assert (third['created'], third['bank_links']) == (1, 1)
    assert [t for t in _bodies(ledger) if t['id'] in {b['id'] for b in before}] == before


def test_correction_preview_and_import_leave_unselected_duplicate(ledger, correction_cli):
    before = _bodies(ledger)
    plan = correction_cli()
    assert plan["applied"] == 0 and _bodies(ledger) == before
    selected = {x["row"]: x["token"] for x in plan["changes"] if x["action"] == "import"}
    assert correction_cli(selected)["applied"] == 2
    assert correction_cli(selected)["applied"] == 0
    assert len(_bodies(ledger)) == 4
    assert {x["external_id"] for x in _bodies(ledger) if x["source"] == "clobe"} == set(selected)


def test_correction_cancels_only_reviewed_row(ledger, correction_cli):
    candidate, = [x for x in correction_cli()["changes"] if x["action"] == "duplicate"]
    assert candidate["against"] and not candidate["source"][0]["same_day"]
    result = correction_cli({candidate["row"]: candidate["token"]})
    assert result["applied"] == 1 and Path(result["backup"]).is_file()
    assert [x["external_id"] for x in _bodies(ledger)] == ["notion-page:first"]


def test_correction_rejects_stale_decision_before_import(ledger, correction_cli):
    before = _bodies(ledger)
    selected = {x["row"]: x["token"] for x in correction_cli()["changes"]}
    selected["clobe-tx:9"] = "obsolete"
    with pytest.raises(subprocess.CalledProcessError):
        correction_cli(selected)
    assert _bodies(ledger) == before


def test_correction_refuses_everything_when_a_selected_row_is_no_longer_proposed(ledger, correction_cli):
    db, company, actor = ledger
    selected = {x["row"]: x["token"] for x in correction_cli()["changes"]}
    first, = [x for x in _bodies(ledger) if x["external_id"] == "notion-page:first"]
    Service(db).cancel_transaction(actor, company, first["id"], first["revision"], "합성 취소")
    before = _bodies(ledger)
    with pytest.raises(subprocess.CalledProcessError):
        correction_cli(selected)
    assert _bodies(ledger) == before


def test_fee_review_requires_exact_daily_multiplicity(ledger, correction_cli):
    _ingest(ledger, [
        _notion("paid", "기타출금", 250, "합성 결제", "2026-11-21"),
        _notion("fee", "기타출금", 73, "합성 수수료", "2026-11-21"),
    ])
    fee, = [x for x in correction_cli()["changes"] if x["action"] == "fee"]
    assert fee["old"]["gross"] == 73 and fee["source"] == [9]
    _ingest(ledger, [_notion("again", "기타출금", 250, "별도 결제", "2026-11-21")])
    assert not any(x["action"] == "fee" for x in correction_cli()["changes"])


def test_a_confirmed_row_takes_its_invoice_number_and_its_bank_payee(ledger, correction_cli):
    db, company, _actor = ledger
    _ingest(ledger, [
        _notion("named", "매입", 4400, "합성 사업", "2026-11-20", 400),
        _notion("job", "기타출금", 250, "합성 업무", "2026-11-21"),
    ])
    before = {x["external_id"]: x for x in _bodies(ledger)}
    plan = correction_cli()
    review = {x["action"]: x for x in plan["review"]}
    assert (review["link"]["old"], review["link"]["new"]) == ("합성 사업", "공급사")
    assert (review["payee"]["old"], review["payee"]["new"]) == ("합성 업무", "거래처")
    assert not {x["row"] for x in review.values()} & {x["row"] for x in plan["changes"]}
    assert correction_cli({x["row"]: x["token"] for x in review.values()})["applied"] == 2
    after = {x["external_id"]: x for x in _bodies(ledger)}
    assert after["notion-page:named"] == before["notion-page:named"]
    job, old = after["notion-page:job"], before["notion-page:job"]
    assert (job["counterparty"], job["business_purpose"]) == ("거래처", "합성 업무")
    assert (job["event_date"], job["gross"]) == (old["event_date"], old["gross"])
    with db.connect() as c:
        assert c.execute("SELECT external_id FROM external_ids WHERE namespace='hometax-approval' AND object_id=?",
                         (before["notion-page:named"]["id"],)).fetchone()[0] == "202611202222222222222222"
        assert db.verify_audit(c, company)["valid"]
    assert correction_cli()["review"] == []


def test_an_invoice_with_two_possible_rows_cannot_be_selected(ledger, correction_cli):
    _ingest(ledger, [_notion(page, "매입", 4400, "합성 사업", "2026-11-20", 400) for page in ("one", "two")])
    item, = correction_cli()["review"]
    assert len(item["same_day_rows"]) == 2 and "token" not in item


def test_owner_decisions_set_each_treatment():
    rows = [
        _notion("a", "매입", 3000500, "합성 기술료 | 2026-09-23", "2026-09-23"),
        _notion("b", "매입", 30290, "합성 관리비 | 2026-09-16", None, approval="202609161026091600000001"),
        _notion("c", "기타출금", 24000500, "합성인 | 2026-06-13", "2026-06-13"),
    ]
    report = map_snapshot(rows, {}, [
        _decision("2026-09-23", 3000500, "기술료", "not_invoice"),
        _decision("2026-09-16", 30290, "관리비", "exempt"),
        _decision("2026-06-13", 24000500, "합성인", "advance"),
    ])
    payment, exempt, advance = report.loaded
    assert report.holds == []
    assert (payment.direction, payment.kind) == ("payment", "bank")
    assert (exempt.direction, exempt.draft.tax_category) == ("purchase", "exempt")
    assert (advance.draft.use_type, advance.draft.business_purpose) == ("other", "가지급금")
    assert report.by_class == {"기타출금": 2, "매입": 1}
    assert (report.purchase_loaded_gross(), report.purchase_taxable_gross()) == (30290, 0)


@pytest.mark.parametrize("decision", [
    _decision("2026-09-23", 3000000, "기술료", "not_invoice"),
    _decision("2026-09-24", 3000500, "기술료", "not_invoice"),
    _decision("2026-09-23", 3000500, "다른곳", "not_invoice"),
    _decision("2026-09-23", 3000500, "기술료", "advance"),
])
def test_decision_that_does_not_match_the_row_keeps_it_held(decision):
    report = map_snapshot([_notion("a", "매입", 3000500, "합성 기술료 | 2026-09-23", "2026-09-23")], {}, [decision])
    assert report.loaded == [] and isinstance(report.holds[0], Hold)


def test_decision_matching_two_rows_is_held():
    rows = [_notion(page, "기타출금", 5000, "합성인 | 2026-06-13", "2026-06-13") for page in ("a", "b")]
    report = map_snapshot(rows, {}, [_decision("2026-06-13", 5000, "합성인", "advance")])
    assert report.loaded == [] and len(report.holds) == 2


def test_bank_plan_skips_recorded_rows_and_keeps_the_decided_older_row(ledger):
    _ingest(ledger, [_notion("a", "기타출금", 10500, "이미 기록 | 2026-11-14", "2026-11-14")])
    rows = [
        _tx(1, "2026-06-13T10:00:00", 90000, out=10000, name="합성인"),
        _tx(2, "2026-11-13T10:00:00", 80000, out=10000, name="범위 밖"),
        _tx(3, "2026-11-14T10:00:00", 69500, out=10500, name="이미 기록"),
        _tx(4, "2026-11-20T10:00:00", 99500, income=30000, name="새 입금"),
        _tx(4, "2026-11-20T10:00:00", 99500, income=30000, name="새 입금"),
    ]
    recorded, _approvals = ledger_state(ledger[0], ledger[1])
    plan = plan_bank(rows, recorded, AFTER, [_decision("2026-06-13", 10000, "합성인", "advance")])
    assert [(d.external_id, d.direction, d.gross, d.use_type) for d, _ in plan.drafts] == [
        ("clobe-tx:1", "payment", 10000, "other"), ("clobe-tx:4", "receipt", 30000, "expense"),
    ]


def test_bank_plan_rejects_an_export_with_a_missing_row():
    with pytest.raises(ValueError, match="balance does not continue"):
        plan_bank([_tx(1, "2026-11-20T10:00:00", 100), _tx(2, "2026-11-21T10:00:00", 500, income=100)], [], AFTER, [])


def test_invoice_plan_drops_a_cancelled_pair_and_sets_an_orphan_amendment_aside():
    pair = [_invoice("A-1", 1100), _invoice("A-2", -1100), _invoice("A-3", 2200, tax_type="TAX_FREE"), _invoice("A-4", 3300)]
    plan = plan_invoices(pair, {"A4"}, AFTER)
    assert [(d.gross, d.tax_category, approval) for d, approval in plan.drafts] == [(2200, "exempt", "A3")]
    assert {item["id"] for item in plan.skipped} == {"A-1", "A-2"}
    orphan = plan_invoices([_invoice("B-1", -1100), _invoice("B-2", 5500)], set(), AFTER)
    assert [(item["id"], item["gross"]) for item in orphan.conflicts] == [("B-1", -1100)]
    assert [d.gross for d, _ in orphan.drafts] == [5500]


@pytest.mark.parametrize("note", [
    "당초 승인번호(20261219-10000002-bbbb0002)",
    "[당초 세금계산서 승인번호 : 2026121910000002bbbb0002]",
])
def test_amendment_cancels_the_original_it_names_not_a_reissue_of_the_same_amount(note):
    reissue = _invoice("20261222-10000001-aaaa0001", 1100, day="2026-12-22", kind="SALES")
    original = _invoice("20261219-10000002-bbbb0002", 1100, day="2026-12-19", kind="SALES")
    amendment = {**_invoice("20261219-10000002-cccc0003", -1100, day="2026-12-19", kind="SALES"),
                 "note": note}
    plan = plan_invoices([reissue, amendment, original], set(), AFTER)
    assert [draft.external_id for draft, _ in plan.drafts] == ["clobe-invoice:20261222-10000001-aaaa0001"]
    assert {item["id"] for item in plan.skipped} == {original["id"], amendment["id"]}

    missing = plan_invoices([reissue, amendment], set(), AFTER)
    assert [draft.external_id for draft, _ in missing.drafts] == ["clobe-invoice:20261222-10000001-aaaa0001"]
    assert [item["id"] for item in missing.conflicts] == [amendment["id"]]


def test_invoice_cancelled_after_recording_is_reported(ledger):
    db, company, actor = ledger
    first = plan_invoices([_invoice("A-1", 1100)], set(), AFTER)
    assert cancelled_after_recording(db, company, first) == []
    assert pending_count(db, company, (first,)) == 1
    apply_plan(db, actor, company, (first,))
    assert pending_count(db, company, (first,)) == 0
    later = plan_invoices([_invoice("A-1", 1100), _invoice("A-2", -1100)], set(), AFTER)
    assert later.drafts == []
    assert [(item["id"], item["gross"]) for item in cancelled_after_recording(db, company, later)] == [("A-1", 1100)]
    svc = Service(db)
    tx, = svc.list_objects(actor, company, "transaction")
    svc.cancel_transaction(actor, company, tx["id"], tx["revision"], "수정계산서")
    assert apply_plan(db, actor, company, (first,)) == {"created": 0, "unchanged": 1}
    assert cancelled_after_recording(db, company, later) == []


def test_cancelled_bank_row_does_not_come_back_from_clobe(ledger):
    db, company, actor = ledger
    _ingest(ledger, [_notion("a", "기타출금", 10500, "거래처 | 2026-11-14", "2026-11-14")])
    tx, = _bodies(ledger)
    Service(db).cancel_transaction(actor, company, tx["id"], tx["revision"], "취소")
    recorded, _approvals = ledger_state(db, company)
    assert plan_bank([_tx(1, "2026-11-14T10:00:00", 69500, out=10500)], recorded, AFTER, []).drafts == []


def test_reimport_changes_nothing_and_notion_adopts_the_clobe_rows(ledger):
    db, company, actor = ledger
    exports = [_tx(1, "2026-11-20T10:00:00", 90000, out=10000)], [_invoice("20261120-11026112-04100a1b", 1100)]

    def run():
        recorded, approvals = ledger_state(db, company)
        return apply_plan(db, actor, company, (plan_bank(exports[0], recorded, AFTER, []), plan_invoices(exports[1], approvals, AFTER)))

    assert run() == {"created": 2, "unchanged": 0}
    assert run() == {"created": 0, "unchanged": 2}
    before = {item["id"] for item in _bodies(ledger)}

    notion = [_notion("bank", "기타출금", 10000, "거래처 | 2026-11-21", "2026-11-21")]
    result = _ingest(ledger, notion)
    assert (result["inserted"], result["adopted"]) == (0, 1)
    assert {item["id"] for item in _bodies(ledger)} == before
    assert _ingest(ledger, notion)["unchanged"] == 1
    assert run() == {"created": 0, "unchanged": 2}


def test_two_equal_clobe_rows_are_not_guessed(ledger):
    db, company, actor = ledger
    rows = [_tx(1, "2026-11-20T10:00:00", 90000, out=10000), _tx(2, "2026-11-20T11:00:00", 80000, out=10000)]
    apply_plan(db, actor, company, (plan_bank(rows, [], AFTER, []),))
    result = _ingest(ledger, [_notion("bank", "기타출금", 10000, "거래처 | 2026-11-20", "2026-11-20")])
    assert (result["adopted"], result["inserted"], result["quarantined"]) == (0, 0, 1)
    assert json.dumps(result["quarantine"]).count("more than one clobe draft") == 1


@pytest.mark.parametrize("has_active", [True, False])
def test_cancelled_clobe_match_does_not_hide_active_draft_or_get_recreated(ledger, has_active):
    db, company, actor = ledger
    rows = [_tx(1, "2026-11-20T10:00:00", 90000, out=10000)]
    if has_active:
        rows.append(_tx(2, "2026-11-20T11:00:00", 80000, out=10000))
    apply_plan(db, actor, company, (plan_bank(rows, [], AFTER, []),))
    tx = _bodies(ledger)[0]
    Service(db).cancel_transaction(actor, company, tx["id"], tx["revision"], "취소")
    result = _ingest(ledger, [
        _notion("bank", "기타출금", 10000, "거래처 | 2026-11-20", "2026-11-20"),
        _notion("other", "기타출금", 5000, "다른곳 | 2026-11-21", "2026-11-21"),
    ])
    assert result["inserted"] == 1
    assert (result["adopted"], result["quarantined"]) == ((1, 0) if has_active else (0, 1))
    with db.connect() as c:
        assert db.get(c, company, "transaction", tx["id"])["state"] == "CANCELLED"
    assert sorted(item["gross"] for item in _bodies(ledger)) == ([5000, 10000] if has_active else [5000])


def test_no_decisions_keeps_the_previous_mapping():
    row = _notion("a", "기타출금", 5000, "거래처 | 2026-06-13", "2026-06-13")
    mapped = map_snapshot([row]).loaded[0]
    assert isinstance(mapped, Mapped)
    assert (mapped.draft.use_type, mapped.draft.business_purpose) == ("expense", "")


def test_reading_an_unchanged_page_again_keeps_the_corrected_payee_and_the_answer(ledger):
    db, company, actor = ledger
    pages = [_notion("a", "기타출금", 10500, "합성 사업 대금", "2026-11-14")]
    _ingest(ledger, pages)
    row, = _bodies(ledger)
    svc = Service(db)
    svc.correct_payee(actor, company, row["id"], row["revision"], "실제 받은 사람")
    svc.record_bank_nature(actor, company, row["id"], NatureAnswer(expected_revision=row["revision"] + 1, value="wage"))
    before, = _bodies(ledger)
    _ingest(ledger, pages)
    after, = _bodies(ledger)
    assert (after["counterparty"], after["bank_nature"], after["revision"]) == ("실제 받은 사람", before["bank_nature"], before["revision"])
    _ingest(ledger, [_notion("a", "기타출금", 11500, "합성 사업 대금", "2026-11-14")])
    changed, = _bodies(ledger)
    assert (changed["gross"], changed["counterparty"]) == (11500, "실제 받은 사람")
