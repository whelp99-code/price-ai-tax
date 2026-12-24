import json
import runpy
import sys
from pathlib import Path

import pytest

from price.clobe_ledger import apply_plan, cancelled_after_recording, plan_invoices
from price.db import Database
from price.models import AllocationInput, CompanyInput
from price.service import Service
from tests.conftest import World
from tests.test_owner_decisions_and_clobe import AFTER, _invoice


def test_named_amendment_retires_recorded_draft_once(w: World) -> None:
    original = _invoice("TEST-A", 1100, kind="SALES")
    amendment = {**_invoice("TEST-B", -1100, kind="SALES"), "note": "당초 승인번호(TESTA)"}
    args = w.db, w.owner, w.company
    first = plan_invoices([original], set(), AFTER)
    apply_plan(*args, [first])
    later = plan_invoices([original, amendment], set(), AFTER)
    assert apply_plan(*args, [later])["voided"] == 1
    assert cancelled_after_recording(w.db, w.company, later) == []
    assert w.svc.list_objects(w.owner, w.company, "transaction") == []
    assert apply_plan(*args, [later])["voided"] == 0
    assert apply_plan(*args, [first])["created"] == 0


def test_named_amendment_leaves_allocated_original_for_review(w: World) -> None:
    original = _invoice("TEST-A", 1100, kind="SALES")
    amendment = {**_invoice("TEST-B", -1100, kind="SALES"), "note": "당초 승인번호(TESTA)"}
    args = w.db, w.owner, w.company
    apply_plan(*args, [plan_invoices([original], set(), AFTER)])
    invoice, = w.svc.list_objects(w.owner, w.company, "transaction")
    bank = w.tx(kind="bank", direction="receipt", tax=0, gross=1000)
    w.svc.allocate(w.owner, w.company, AllocationInput(
        bank_id=str(bank["id"]), invoice_id=invoice["id"], amount=500, reason="일부 배분"))
    later = plan_invoices([original, amendment], set(), AFTER)
    assert apply_plan(*args, [later])["voided"] == 0
    assert [item["reason"] for item in later.conflicts] == ["ALLOCATED_TRANSACTION"]
    assert w.svc.get_object(w.owner, w.company, "transaction", invoice["id"]) == invoice


@pytest.mark.parametrize("note,tax,eligible", [
    ("당초 승인번호(TEST-A)", -100, True),
    ("", -100, False),
    ("당초 승인번호(TEST-B)", -100, False),
    ("당초 승인번호(TEST-A)", -99, False),
])
def test_cli_previews_only_exact_voids_and_replays_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    note: str, tax: int, eligible: bool,
) -> None:
    db = Database(tmp_path / "scratch.sqlite3")
    svc = Service(db)
    company, actor = svc.auth.bootstrap(CompanyInput(name="synthetic"), "test-clobe", "synthetic-only-123")
    original = _invoice("TEST-A", 1100)
    apply_plan(db, actor, company, [plan_invoices([original], set(), AFTER)])
    amendment = {**_invoice("TEST-C", -1100), "note": note, "taxAmount": tax, "supplyValue": -1100-tax}
    (tmp_path / "tx-1.json").write_text('{"content":[]}')
    (tmp_path / "inv-1.json").write_text(json.dumps({"content": [original, amendment]}))
    script = Path(__file__).parents[1] / "scripts/clobe_ledger_import.py"
    argv = [str(script), "--db", str(db.path), "--export-dir", str(tmp_path), "--after", str(AFTER)]
    monkeypatch.setattr(sys, "argv", argv)
    runpy.run_path(str(script), run_name="__main__")
    preview = json.loads(capsys.readouterr().out)
    assert [r["id"] for r in preview["planned_voids"]] == (["TEST-A"] if eligible else [])
    assert len(svc.list_objects(actor, company, "transaction")) == 1
    argv.extend(["--apply", "--backup-dir", str(tmp_path / "backups")])
    for count in (int(eligible), 0):
        runpy.run_path(str(script), run_name="__main__")
        result = json.loads(capsys.readouterr().out)
        assert result["voided"] == count
        assert bool(result["conflicts"]) is not eligible
    tx, = svc.list_objects(actor, company, "transaction", include_cancelled=True)
    assert tx["revision"] == 1 + int(eligible)
