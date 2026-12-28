import json
import runpy
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from price import provisional
from price.bank_questions import GroupAnswer, groups, save_group
from price.clobe_ledger import _plain, apply_plan, cancelled_after_recording, plan_invoices
from price.db import Database
from price.models import AllocationInput, CompanyInput
from price.parties import remember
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


@pytest.mark.parametrize("tax,voided", [(-100, 1), (-99, 0)])
def test_an_amendment_finds_an_original_that_another_source_recorded(w: World, tax: int, voided: int) -> None:
    args = w.db, w.owner, w.company
    old = w.tx(kind="invoice", direction="sale", net=1000, tax=100, gross=1100)
    with w.db.transaction() as c:
        c.execute("INSERT INTO external_ids VALUES(?,?,?,?,?)", (w.company, "hometax-approval", "TESTA", "0" * 64, old["id"]))
    amendment = {**_invoice("TEST-B", -1100, kind="SALES"), "note": "당초 승인번호(TESTA)", "taxAmount": tax, "supplyValue": -1100 - tax}
    for count in (voided, 0):
        plan = plan_invoices([amendment], {"TESTA"}, AFTER)
        assert apply_plan(*args, [plan])["voided"] == count
        assert bool(plan.conflicts) is not bool(voided)
    rows = provisional.load(w.svc, w.owner, w.company)["transactions"]
    assert sorted(r["gross"] for r in rows) == ([-1100, 1100] if voided else [1100])


def test_an_amendment_of_an_allocated_invoice_is_read_without_touching_it(w: World) -> None:
    original = _invoice("TEST-A", 1100, kind="SALES")
    amendment = {**_invoice("TEST-B", -1100, kind="SALES"), "note": "당초 승인번호(TESTA)"}
    args = w.db, w.owner, w.company
    apply_plan(*args, [plan_invoices([original], set(), AFTER)])
    invoice, = w.svc.list_objects(w.owner, w.company, "transaction")
    bank = w.tx(kind="bank", direction="receipt", tax=0, gross=1000)
    link = w.svc.allocate(w.owner, w.company, AllocationInput(bank_id=str(bank["id"]), invoice_id=invoice["id"], amount=1000, reason="배분"))
    invoices = lambda: sorted(t["gross"] for t in provisional.load(w.svc, w.owner, w.company)["transactions"] if t["kind"] == "invoice")
    for _ in range(2):  # The daily import repeats, but the amendment is one.
        plan = plan_invoices([original, amendment], set(), AFTER)
        assert apply_plan(*args, [plan])["voided"] == 0
        assert [item["reason"] for item in plan.conflicts] == ["ALLOCATED_TRANSACTION"]
        assert invoices() == [-1100, 1100]
    assert w.svc.get_object(w.owner, w.company, "transaction", invoice["id"]) == invoice
    with w.db.connect() as c:
        assert [a["id"] for a in w.svc.allocations(c, w.company)] == [link["id"]]
        notes = w.db.list(c, w.company, "invoice_amendment")
        assert [n["transaction_id"] for n in notes] == [invoice["id"]] and w.db.verify_audit(c, w.company)


DAYS = [str(AFTER + timedelta(n)) for n in (1, 5, 6)]


def pair(first: str = "TEST-A") -> list[dict]:
    return [{**_invoice(first, 1100, kind="SALES"), "reportingDate": DAYS[0]}, {**_invoice("TEST-B", -1100, kind="SALES"), "reportingDate": DAYS[1], "note": "당초 승인번호(TESTA)"}]


def read_invoices(w: World) -> list[tuple[str, int]]:
    return sorted((t["event_date"], t["gross"]) for t in provisional.load(w.svc, w.owner, w.company)["transactions"])


def test_an_original_and_its_cancellation_in_one_export_are_both_read(w: World) -> None:
    for voided in (1, 0):
        assert apply_plan(w.db, w.owner, w.company, [plan_invoices(pair(), set(), AFTER)])["voided"] == voided
        assert read_invoices(w) == [(DAYS[0], 1100), (DAYS[1], -1100)]
    assert w.svc.list_objects(w.owner, w.company, "transaction") == []


def test_dashes_do_not_make_another_invoice(w: World) -> None:
    apply_plan(w.db, w.owner, w.company, [plan_invoices(pair("TESTA")[:1], set(), AFTER)])
    assert apply_plan(w.db, w.owner, w.company, [plan_invoices(pair(), set(), AFTER)]) == dict(created=0, unchanged=1, voided=1)
    assert read_invoices(w) == [(DAYS[0], 1100), (DAYS[1], -1100)]


def test_an_old_cancellation_gets_the_day_of_its_amendment(w: World) -> None:
    apply_plan(w.db, w.owner, w.company, [plan_invoices(pair()[:1], set(), AFTER)])
    row, = w.svc.list_objects(w.owner, w.company, "transaction")
    w.svc.cancel_transaction(w.owner, w.company, row["id"], row["revision"], "클로브 수정계산서 · 당초 승인번호 TEST-A")
    for _ in range(2):
        apply_plan(w.db, w.owner, w.company, [plan_invoices(pair(), set(), AFTER)])
        assert read_invoices(w) == [(DAYS[0], 1100), (DAYS[1], -1100)]


def test_a_cancelled_invoice_still_gets_its_company(w: World) -> None:
    rows = [dict(r, contractorCompanyName="가상고객", contractorRegNumber="7") for r in pair()]
    apply_plan(w.db, w.owner, w.company, [plan_invoices(rows, set(), AFTER)])
    assert remember(w.svc, w.owner, w.company, rows, [])[0] == 1
    assert [i["party_id"] for i in provisional.load(w.svc, w.owner, w.company)["identities"].values()] == ["7", "7"]


def test_an_invoice_number_that_may_be_a_card_number_is_refused() -> None:
    with pytest.raises(ValueError, match="card number"):
        plan_invoices([_invoice("4000001234567890", 1100)], set(), AFTER)


def test_a_named_partial_amendment_makes_the_invoice_smaller_once(w: World) -> None:
    whole = {**_invoice("TEST-A", 11_000, kind="SALES"), "reportingDate": DAYS[0]}
    less = {**_invoice("TEST-B", -4400, kind="SALES"), "reportingDate": DAYS[1], "note": "당초 승인번호(TESTA)"}
    more = {**less, "id": "TEST-C", "totalAmount": -8800, "supplyValue": -8000, "taxAmount": -800}
    for _ in range(2):
        plan = plan_invoices([whole, less], set(), AFTER)
        assert apply_plan(w.db, w.owner, w.company, [plan])["voided"] == 0 and [x["to_note"] for x in plan.conflicts]  # The reports count it, and a person hears of it.
        assert read_invoices(w) == [(DAYS[0], 11_000), (DAYS[1], -4400)]
    plan = plan_invoices([whole, less, more], set(), AFTER)  # Together more than the invoice: a person must look.
    apply_plan(w.db, w.owner, w.company, [plan])
    assert len(plan.conflicts) == 2 and len(read_invoices(w)) == 2


def test_an_old_cancellation_outside_the_window_gets_its_day_too(w: World) -> None:
    apply_plan(w.db, w.owner, w.company, [plan_invoices(pair()[:1], set(), AFTER)])
    row, = w.svc.list_objects(w.owner, w.company, "transaction")
    w.svc.cancel_transaction(w.owner, w.company, row["id"], row["revision"], "클로브 수정계산서 · 당초 승인번호 TEST-A")
    apply_plan(w.db, w.owner, w.company, [plan_invoices(pair(), set(), AFTER + timedelta(2))])
    assert read_invoices(w) == [(DAYS[0], 1100), (DAYS[1], -1100)]


def test_two_spellings_of_one_number_in_one_export_are_one_invoice(w: World) -> None:
    rows = [_invoice("TESTA", 1100, kind="SALES"), _invoice("TEST-A", 1100, kind="SALES")]
    assert apply_plan(w.db, w.owner, w.company, [plan_invoices(rows, set(), AFTER)])["created"] == 1
    with pytest.raises(ValueError, match="two contents"):
        plan_invoices([rows[0], _invoice("TEST-A", 2200, kind="SALES")], set(), AFTER)


@pytest.mark.parametrize("number", ["4000.0012.3456.7890", "4000 0012 3456 7890"])
def test_no_punctuation_hides_a_card_number(number: str) -> None:
    with pytest.raises(ValueError, match="card number"):
        plan_invoices([_invoice(number, 1100)], set(), AFTER)


def test_a_dash_tells_bank_rows_apart() -> None:
    assert _plain("clobe-tx:AB-12") != _plain("clobe-tx:AB12") and _plain("clobe-invoice:AB-12") == _plain("clobe-invoice:AB12")


def test_a_full_amendment_after_a_partial_one_waits_for_a_person(w: World) -> None:
    whole, less = {**_invoice("TEST-A", 11_000, kind="SALES"), "reportingDate": DAYS[0]}, {**_invoice("TEST-B", -4400, kind="SALES"), "reportingDate": DAYS[1], "note": "당초 승인번호(TESTA)"}
    full = {**_invoice("TEST-C", -11_000, kind="SALES"), "reportingDate": DAYS[2], "note": "당초 승인번호(TESTA)"}
    apply_plan(w.db, w.owner, w.company, [plan_invoices([whole, less], set(), AFTER)])
    for _ in range(2):
        plan = plan_invoices([whole, less, full], set(), AFTER)
        assert apply_plan(w.db, w.owner, w.company, [plan])["voided"] == 0 and plan.conflicts
        assert read_invoices(w) == [(DAYS[0], 11_000), (DAYS[1], -4400)]


def test_one_number_with_two_customers_stops_the_import() -> None:
    rows = [{**_invoice("TESTA", 1100, kind="SALES"), "contractorRegNumber": "1"}, {**_invoice("TEST-A", 1100, kind="SALES"), "contractorRegNumber": "2"}]
    with pytest.raises(ValueError, match="two contents"):
        plan_invoices(rows, set(), AFTER)


@pytest.mark.parametrize("number,refused", [("CARD:4000.0012.3456.7890", True), ("x4000001234567890", True), ("20260227-41000096-a0000000", False), ("202602274100009625847551", False)])
def test_a_card_number_inside_an_invoice_number_is_refused(number: str, refused: bool) -> None:
    if refused:
        with pytest.raises(ValueError, match="card number"):
            plan_invoices([_invoice(number, 1100)], set(), AFTER)
    else:
        assert plan_invoices([_invoice(number, 1100)], set(), AFTER).drafts


def test_the_snapshot_counts_uploaded_rows_that_still_stand(w: World) -> None:
    with w.db.transaction() as c:
        for n, state in enumerate(("CURRENT", "CURRENT", "SUPERSEDED")):
            w.db.create(c, w.company, "source_record", {"kind": "card_transactions", "row": n, "lifecycle": state})
    assert provisional.load(w.svc, w.owner, w.company)["uploaded"] == {"card_transactions": 2}


def test_the_owner_can_confirm_a_tax_the_books_found_by_themselves(w: World) -> None:
    made = [w.tx(kind="bank", direction="payment", tax=0, gross=1000) for _ in range(2)]
    with w.db.transaction() as c:
        for tx in made:
            now_ = w.db.get(c, w.company, "transaction", tx["id"])
            w.db.replace(c, w.company, "transaction", tx["id"], dict(now_, bank_nature=dict(value="vat", origin="automatic")), now_["revision"])
    with w.db.connect() as c:
        found = [g for g in groups(w.svc, c, w.company) if {r["id"] for r in g["rows"]} & {tx["id"] for tx in made}]
    assert found and all(g["automatic"] and g["suggestion"] in g["choices"] for g in found)
    for g in found:
        save_group(w.svc, w.owner, w.company, GroupAnswer(rows=[{k: r[k] for k in ("id", "expected_revision")} for r in g["rows"]], answer=g["suggestion"]))
    kept = [w.svc.get_object(w.owner, w.company, "transaction", tx["id"])["bank_nature"] for tx in made]
    assert {(k["value"], k["origin"]) for k in kept} == {("vat", "owner")}
