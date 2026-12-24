"""Synthetic draft ingest. No live snapshot and no demo database."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from price.auth import Actor
from price.db import Database, DomainError, canonical, now, uid
from price.models import AllocationInput, BankFeeInput, CompanyInput, UserInput
from price.notion_finance_ingest import apply_drafts, edited_index
from price.notion_finance_map import map_snapshot
from price.service import Service


def _row(page, gross=1100, approval="202601151234567890123456", classification="매입", edited="2026-09-30T00:00:00.000Z"):
    net = gross - gross // 11
    tax = gross - net
    if classification in ("기타입금", "기타출금"):
        net, tax = gross, 0
    return {
        "sourceId": page,
        "lastEditedTime": edited,
        "properties": {
            "구분": classification,
            "금액": net,
            "부가세": tax,
            "합계": gross,
            "거래명": f"합성 | 품목 | 2026-01-15",
            "자연키": f"invoice|{approval}" if classification in ("매입", "매출") else f"bank|{page}",
            "메모": f"홈택스 승인번호: {approval}" if classification in ("매입", "매출") else "",
            "실제 처리일": "2026-01-15",
        },
    }


@pytest.fixture
def scratch(tmp_path: Path):
    db = Database(tmp_path / "scratch.sqlite3")
    svc = Service(db)
    company, actor = svc.auth.bootstrap(CompanyInput(name="scratch-s3"), "scratch-s3", "scratch-secret-s3")
    return db, svc, company, actor


def _apply(db, actor, company, rows, external=None):
    report = map_snapshot(rows, external or {})
    return apply_drafts(db, actor, company, report, edited_index(rows))


def test_insert_is_idempotent_and_draft_only(scratch):
    db, svc, company, actor = scratch
    row = _row("page-a")
    first = _apply(db, actor, company, [row])
    second = _apply(db, actor, company, [row])
    assert first["inserted"] == 1 and first["journals"] == 0
    assert second["inserted"] == 0 and second["updated"] == 0 and second["unchanged"] == 1
    assert second["quarantined"] == 0
    with db.connect() as c:
        body = json.loads(c.execute("SELECT body FROM objects WHERE kind='transaction'").fetchone()["body"])
        kinds = [r[0] for r in c.execute("SELECT DISTINCT kind FROM objects")]
    assert body["notion_provenance"] == {"page_id": "page-a", "last_edited_time": "2026-09-30T00:00:00.000Z"}
    assert "journal" not in kinds


def test_unchanged_reingestion_performs_no_write(scratch):
    db, svc, company, actor = scratch
    row = _row("page-replay")
    assert _apply(db, actor, company, [row])["inserted"] == 1
    with db.transaction() as c:
        c.execute("CREATE TABLE write_probe(n INTEGER)")
        for table in ("objects", "external_ids", "object_history", "audit"):
            c.execute(
                f"CREATE TRIGGER probe_{table}_ins AFTER INSERT ON {table} "
                "BEGIN INSERT INTO write_probe VALUES(1); END"
            )
            c.execute(
                f"CREATE TRIGGER probe_{table}_upd AFTER UPDATE ON {table} "
                "BEGIN INSERT INTO write_probe VALUES(1); END"
            )
    second = _apply(db, actor, company, [row])
    with db.connect() as c:
        writes = c.execute("SELECT count(*) FROM write_probe").fetchone()[0]
    assert second["inserted"] == 0 and second["updated"] == 0 and second["unchanged"] == 1
    assert second["provenance"] == 0 and second["quarantined"] == 0 and second["journals"] == 0
    assert writes == 0


def test_viewer_cannot_mutate_existing_draft(scratch):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("page-viewer")])
    viewer = svc.add_user(
        actor,
        company,
        UserInput(username="scratch-viewer", password="Test-Only-Price-2026!", role="viewer"),
    )
    viewer_actor = Actor(viewer["id"], viewer["username"])

    def persisted_rows():
        with db.connect() as c:
            return tuple(
                tuple(c.execute(f"SELECT * FROM {table} ORDER BY 1,2,3").fetchall())
                for table in ("objects", "external_ids", "object_history", "audit")
            )

    before = persisted_rows()
    report = map_snapshot([_row("page-viewer", gross=2200)], {})
    with pytest.raises(DomainError) as error:
        apply_drafts(db, viewer_actor, company, report, {"page-viewer": "2026-10-01T00:00:00Z"})
    assert getattr(error.value, "code", None) == "FORBIDDEN"
    assert persisted_rows() == before


def test_viewer_cannot_apply_empty_ingest_report(scratch):
    db, svc, company, actor = scratch
    viewer = svc.add_user(
        actor,
        company,
        UserInput(username="empty-viewer", password="Test-Only-Price-2026!", role="viewer"),
    )
    viewer_actor = Actor(viewer["id"], viewer["username"])
    report = map_snapshot([], {})
    with db.connect() as c:
        before = {
            table: tuple(c.execute(f"SELECT * FROM {table} ORDER BY 1,2,3").fetchall())
            for table in ("objects", "external_ids", "object_history", "audit")
        }
    with pytest.raises(DomainError) as error:
        apply_drafts(db, viewer_actor, company, report, edited_index([]))
    assert error.value.code == "FORBIDDEN"
    with db.connect() as c:
        after = {
            table: tuple(c.execute(f"SELECT * FROM {table} ORDER BY 1,2,3").fetchall())
            for table in ("objects", "external_ids", "object_history", "audit")
        }
    assert after == before


@pytest.mark.parametrize("scenario", ["replay", "same-amount-update", "amount-mismatch"])
def test_reopened_ingest_rejects_foreign_actor_for_existing_approval(scratch, scenario):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("page-foreign")])
    other_company = uid("company")
    with db.transaction() as c:
        c.execute(
            "INSERT INTO companies VALUES(?,?,?)",
            (
                other_company,
                canonical({"name": "synthetic foreign", "demo": False, "ledger_mode": "validation"}),
                now(),
            ),
        )
        foreign = svc.auth.add_user(
            c,
            other_company,
            UserInput(username="foreign-owner", password="Test-Only-Price-2026!", role="owner"),
        )

    db = Database(db.path)

    def persisted_rows():
        with db.connect() as c:
            return tuple(
                tuple(c.execute(f"SELECT * FROM {table} ORDER BY 1,2,3").fetchall())
                for table in ("objects", "external_ids", "object_history", "audit")
            )

    before = persisted_rows()
    incoming = _row("page-foreign", gross=2200 if scenario == "amount-mismatch" else 1100)
    if scenario == "same-amount-update":
        incoming["properties"]["거래처"] = "수정 합성 거래처"
        incoming["lastEditedTime"] = "2026-10-01T00:00:00Z"
    report = map_snapshot([incoming], {})
    assert len(report.loaded) == 1 and not report.holds
    with pytest.raises(DomainError) as error:
        apply_drafts(
            db,
            Actor(foreign["id"], foreign["username"]),
            company,
            report,
            edited_index([incoming]),
        )
    assert error.value.code == "NOT_FOUND"
    assert persisted_rows() == before


def test_reopened_approval_replay_retains_revision_and_quarantine(scratch):
    db, _, company, actor = scratch
    original = _row("page-durable")
    approval = "202601151234567890123456"

    def approval_state(database):
        with database.connect() as c:
            key = c.execute(
                "SELECT object_id, body_hash FROM external_ids "
                "WHERE company_id=? AND namespace='hometax-approval' AND external_id=?",
                (company, approval),
            ).fetchone()
            assert key is not None
            transactions = database.list(c, company, "transaction")
            assert len(transactions) == 1 and transactions[0]["id"] == key["object_id"]
            assert not database.list(c, company, "journal")
            history = c.execute(
                "SELECT revision, body FROM object_history "
                "WHERE company_id=? AND kind='transaction' AND id=? ORDER BY revision",
                (company, key["object_id"]),
            ).fetchall()
            return transactions[0], tuple(key), [tuple(row) for row in history]

    assert _apply(db, actor, company, [original])["inserted"] == 1
    original_tx, original_key, original_history = approval_state(db)
    db = Database(db.path)
    with db.connect() as c:
        audit = db.verify_audit(c, company)
    replay = _apply(db, actor, company, [original])
    assert replay["unchanged"] == 1
    assert all(replay[field] == 0 for field in ("inserted", "updated", "quarantined", "provenance", "journals"))
    assert approval_state(db) == (original_tx, original_key, original_history)
    with db.connect() as c:
        assert db.verify_audit(c, company) == audit and audit["valid"]

    revised = _row("page-durable", edited="2026-10-01T00:00:00Z")
    revised["properties"]["거래처"] = "수정 합성 거래처"
    assert _apply(db, actor, company, [revised])["updated"] == 1
    db = Database(db.path)
    tx, key, history = approval_state(db)
    assert tx["id"] == original_tx["id"] == key[0]
    assert tx["revision"] == original_tx["revision"] + 1
    assert tx["counterparty"] == "수정 합성 거래처"
    assert (tx["net"], tx["tax"], tx["gross"]) == (1000, 100, 1100)
    assert key[1] == tx["source_hash"] != original_key[1]
    assert history[:-1] == original_history and history[-1][0] == original_tx["revision"]
    archived = json.loads(history[-1][1])
    assert archived["source_hash"] == original_tx["source_hash"]
    assert archived["notion_provenance"] == original_tx["notion_provenance"]

    conflict = _row("page-durable", gross=2200, edited="2026-10-02T00:00:00Z")
    result = _apply(db, actor, company, [conflict])
    assert result["quarantined"] == 1 and result["updated"] == result["inserted"] == 0
    db = Database(db.path)
    with db.connect() as c:
        holds = db.list(c, company, "notion_quarantine")
    assert len(holds) == 1
    assert holds[0]["reason"] == "amount mismatch with existing hometax-approval key"
    assert holds[0]["gross"] == 2200 and holds[0]["approval_tail"] == approval[-4:]
    conflict_replay = _apply(db, actor, company, [conflict])
    assert conflict_replay["quarantined"] == 1
    assert conflict_replay["updated"] == conflict_replay["inserted"] == 0
    assert conflict_replay["quarantine"] == result["quarantine"]
    with db.connect() as c:
        assert db.list(c, company, "notion_quarantine") == holds
    assert approval_state(db) == (tx, key, history)


def test_bank_amount_change_updates_draft(scratch):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("page-b", gross=5000, classification="기타출금")])
    changed = _apply(db, actor, company, [_row("page-b", gross=7000, classification="기타출금", edited="2026-10-01T01:00:00.000Z")])
    assert changed["updated"] == 1 and changed["inserted"] == 0 and changed["journals"] == 0
    with db.connect() as c:
        gross = c.execute("SELECT json_extract(body,'$.gross') FROM objects WHERE kind='transaction'").fetchone()[0]
    assert int(gross) == 7000


def test_approval_amount_mismatch_is_quarantined(scratch):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("page-c", gross=1100)])
    conflict = _row("page-c", gross=2200, edited="2026-10-01T02:00:00.000Z")
    result = _apply(db, actor, company, [conflict])
    assert result["quarantined"] == 1 and result["updated"] == 0 and result["inserted"] == 0
    with db.connect() as c:
        gross = c.execute("SELECT json_extract(body,'$.gross') FROM objects WHERE kind='transaction'").fetchone()[0]
        q = c.execute("SELECT count(*) FROM objects WHERE kind='notion_quarantine'").fetchone()[0]
    assert int(gross) == 1100 and q == 1
    again = _apply(db, actor, company, [conflict])
    assert again["quarantined"] == 1 and again["updated"] == 0
    with db.connect() as c:
        gross = c.execute("SELECT json_extract(body,'$.gross') FROM objects WHERE kind='transaction'").fetchone()[0]
    assert int(gross) == 1100


def test_other_page_cannot_take_existing_approval(scratch):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("page-d", gross=1100)])
    stolen = _apply(db, actor, company, [_row("page-d", gross=1100), _row("page-e", gross=1100)])
    assert stolen["quarantined"] == 1 and stolen["inserted"] == 0
    with db.connect() as c:
        n = c.execute("SELECT count(*) FROM objects WHERE kind='transaction'").fetchone()[0]
    assert n == 1


@pytest.mark.parametrize("gross, outcome, fee", [(10500, "provenance", 500), (12500, "updated", 500), (500, "updated", None)])
def test_page_refresh_keeps_bank_fee_below_the_payment(scratch, gross, outcome, fee):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("page-fee", gross=10500, classification="기타출금")])
    with db.connect() as c:
        tx = db.list(c, company, "transaction")[0]
    svc.record_bank_fee(actor, company, tx["id"], BankFeeInput(expected_revision=tx["revision"], amount=500, reason="송금 수수료"))
    result = _apply(db, actor, company, [_row("page-fee", gross=gross, classification="기타출금", edited="2026-10-01T01:00:00.000Z")])
    assert result[outcome] == 1
    with db.connect() as c:
        refreshed = db.get(c, company, "transaction", tx["id"])
    assert (refreshed["gross"], refreshed.get("bank_fee")) == (gross, fee)
    assert refreshed["notion_provenance"]["last_edited_time"] == "2026-10-01T01:00:00.000Z"


def test_allocated_payment_amount_is_not_overwritten(scratch):
    db, svc, company, actor = scratch
    purchase = _row("page-purchase", gross=11000)
    _apply(db, actor, company, [purchase, _row("page-paid", gross=10500, classification="기타출금")])
    with db.connect() as c:
        rows = {tx["direction"]: tx for tx in db.list(c, company, "transaction")}
    bank = rows["payment"]
    svc.record_bank_fee(actor, company, bank["id"], BankFeeInput(expected_revision=bank["revision"], amount=500, reason="송금 수수료"))
    svc.allocate(actor, company, AllocationInput(bank_id=bank["id"], invoice_id=rows["purchase"]["id"], amount=10000, reason="대사"))
    result = _apply(db, actor, company, [purchase, _row("page-paid", gross=10200, classification="기타출금", edited="2026-10-01T01:00:00.000Z")])
    assert (result["updated"], result["quarantined"]) == (0, 1)
    with db.connect() as c:
        kept = db.get(c, company, "transaction", bank["id"])
    assert (kept["gross"], kept["bank_fee"]) == (10500, 500)


def test_posted_journal_blocks_update(scratch):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("page-f", gross=5000, classification="기타출금")])
    with db.connect() as c:
        tx = c.execute("SELECT id FROM objects WHERE kind='transaction'").fetchone()["id"]
    with db.transaction() as c:
        c.execute(
            "INSERT INTO objects VALUES(?,?,?,?,?,?,?)",
            (
                company,
                "journal",
                "journal_test",
                1,
                json.dumps({"transaction_id": tx, "state": "POSTED", "event_date": "2026-01-15"}),
                "2026-01-15T00:00:00+00:00",
                "2026-01-15T00:00:00+00:00",
            ),
        )
    result = _apply(db, actor, company, [_row("page-f", gross=9000, classification="기타출금")])
    assert result["updated"] == 0 and result["quarantined"] == 1
    with db.connect() as c:
        gross = c.execute("SELECT json_extract(body,'$.gross') FROM objects WHERE kind='transaction'").fetchone()[0]
        posted = c.execute("SELECT json_extract(body,'$.state') FROM objects WHERE kind='journal'").fetchone()[0]
    assert int(gross) == 5000 and posted == "POSTED"


def test_disappeared_page_is_reported_not_deleted(scratch):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("page-g", classification="기타입금", gross=1000)])
    result = _apply(db, actor, company, [])
    assert result["disappeared"] == ["page-g"]
    with db.connect() as c:
        n = c.execute("SELECT count(*) FROM objects WHERE kind='transaction'").fetchone()[0]
    assert n == 1


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("existing_db", [False, True])
@pytest.mark.parametrize("bad_title", ["작성일 없음", "거래 | 2026-02-31"])
def test_missing_later_issue_date_rejects_before_any_write(tmp_path: Path, explicit, existing_db, bad_title):
    import contextlib
    import importlib.util
    import io
    import sys

    spec = importlib.util.spec_from_file_location(
        "notion_finance_ingest_date_gate",
        Path(__file__).resolve().parents[1] / "scripts" / "notion_finance_ingest.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    db_path = tmp_path / "scratch.sqlite3"
    if existing_db:
        opened = Database(db_path)
        Service(opened).auth.bootstrap(CompanyInput(name="scratch-date"), "scratch-date", "scratch-secret-date")
    before = db_path.read_bytes() if existing_db else None
    dated = _row("page-dated", approval="202609011234567890123456")
    missing = _row("00000000-0000-4000-8000-000000000001", approval="202609021234567890123457")
    missing["properties"]["거래명"] = bad_title
    other = _row("00000000-0000-4000-8000-000000000002", approval="202609031234567890123458")
    other["properties"]["거래명"] = "날짜 없음"
    snapshot = tmp_path / "snap.json"
    snapshot.write_text(json.dumps({"finance": [dated, missing, other]}), encoding="utf-8")
    export = tmp_path / "exports"
    export.mkdir()
    (export / "hometax_purchase_etax_20260901_20261020.csv").write_text("승인번호,합계금액,공급가액,세액\n", encoding="utf-8")
    argv = sys.argv
    sys.argv = [
        "notion_finance_ingest",
        "--snapshot", str(snapshot),
        "--db", str(db_path),
        "--hometax-dir", str(export),
        "--backup-dir", str(tmp_path / "backups"),
        "--report", str(tmp_path / "report.json"),
    ]
    if explicit:
        sys.argv += ["--period-start", "2026-09-01", "--period-end", "2026-10-20"]
    try:
        with pytest.raises(SystemExit, match="purchase issue date missing") as caught:
            with contextlib.redirect_stdout(io.StringIO()):
                module.main()
        message = str(caught.value)
        assert "count=2" in message
        assert "00000000-0000-4000-8000-000000000001 https://app.notion.com/p/00000000000040008000000000000001" in message
        assert "00000000-0000-4000-8000-000000000002 https://app.notion.com/p/00000000000040008000000000000002" in message
        assert "page-dated" not in message
        assert bad_title not in message
        assert "날짜 없음" not in message
        assert "1100" not in message
    finally:
        sys.argv = argv
    if existing_db:
        assert db_path.read_bytes() == before
    else:
        assert not db_path.exists()
    assert not (tmp_path / "backups").exists()
    assert not (tmp_path / "report.json").exists()


@pytest.mark.parametrize("source_period", ["missing", "conflicting"])
def test_no_flag_ingest_rejects_unresolved_period_before_database(tmp_path, monkeypatch, source_period):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "notion_ingest_unresolved_period",
        Path(__file__).resolve().parents[1] / "scripts" / "notion_finance_ingest.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    snapshot = tmp_path / "snap.json"
    snapshot.write_text(json.dumps({"finance": [_row("valid")]}), encoding="utf-8")
    exports = tmp_path / "exports"
    exports.mkdir()
    names = ["BuyHomeTax.csv"] if source_period == "missing" else [
        "hometax_purchase_etax_20260901_20261020.csv",
        "hometax_purchase_etax_20260801_20260831.csv",
    ]
    for name in names:
        (exports / name).write_text("승인번호,합계금액,공급가액,세액\n", encoding="utf-8")
    db_path = tmp_path / "absent.sqlite3"
    monkeypatch.setattr("sys.argv", [
        "ingest", "--snapshot", str(snapshot), "--db", str(db_path),
        "--hometax-dir", str(exports), "--backup-dir", str(tmp_path / "backups"),
    ])
    with pytest.raises(SystemExit, match="purchase period missing"):
        module.main()
    assert not db_path.exists()
    assert not (tmp_path / "backups").exists()


def test_attachment_ref_is_stored_without_rewriting_amount(scratch):
    db, svc, company, actor = scratch
    row = _row("page-attach")
    row["properties"]["증빙"] = ["https://files.example.test/invoice.pdf?X-Amz-Signature=secret"]
    result = _apply(db, actor, company, [row])
    assert result["inserted"] == 1 and result["journals"] == 0 and result["quarantined"] == 0
    again = _apply(db, actor, company, [row])
    assert again["inserted"] == 0 and again["updated"] == 0 and again["journals"] == 0
    with db.connect() as c:
        body = json.loads(c.execute("SELECT body FROM objects WHERE kind='transaction'").fetchone()["body"])
        blobs = c.execute("SELECT count(*) FROM blobs").fetchone()[0]
    assert body["evidence_ids"] == ["notion-file:page-attach:1:invoice.pdf"]
    assert body["net"] == 1000 and body["tax"] == 100 and body["gross"] == 1100
    assert blobs == 0
    assert "secret" not in json.dumps(body["evidence_ids"])


@pytest.mark.parametrize("gross", [1100, 2200])
def test_cancelled_draft_does_not_interrupt_import(scratch, gross):
    db, svc, company, actor = scratch
    _apply(db, actor, company, [_row("old", classification="기타출금")])
    with db.connect() as c:
        tx, = db.list(c, company, "transaction")
    svc.cancel_transaction(actor, company, tx["id"], tx["revision"], "취소")
    with db.connect() as c:
        cancelled = db.get(c, company, "transaction", tx["id"])
    result = _apply(db, actor, company, [
        _row("old", gross=gross, classification="기타출금", edited="2026-10-01T00:00:00.000Z"),
        _row("new"),
    ])
    assert result["quarantined"] == result["inserted"] == 1
    with db.connect() as c:
        assert db.get(c, company, "transaction", tx["id"]) == cancelled
