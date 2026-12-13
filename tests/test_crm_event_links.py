"""Tests for G-04 event-level CRM links and G-06 isolated registration override."""
import json

import pytest
from fastapi.testclient import TestClient

from price.api import create_app
from price.extractions import Extractions, ReprocessInput
from tests.conftest import PASSWORD
from tests.test_payable_coverage import INVOICE, PO, cash_sources, coverage


@pytest.mark.parametrize("source_change", ["reprocessed", "superseded"])
def test_event_crm_link_lifecycle_and_owner_report_projection(w, tmp_path, monkeypatch, source_change):
    work, _ = coverage(w, [PO, INVOICE, cash_sources()])
    po_event = next(e for e in work.list(w.owner, w.company) if e["kind"] == "purchase_order")

    ws_id = "11111111-2222-4333-8444-555555555555"
    reg_file = tmp_path / "synth-rt-reg.json"
    reg_file.write_text(json.dumps({
        "crm_workspace_id": ws_id,
        "price_company_id": w.company,
        "source_reference": "BLRO-SYNTH-2026-S1",
        "confirmation_ref": "SYNTH-OWNER-DECISION-001",
    }), encoding="utf-8")
    monkeypatch.setenv("PRICE_RT_REGISTRATION_PATH", str(reg_file))

    with TestClient(create_app(w.db.path)) as client:
        login = client.post("/api/login", json={"username": w.owner.username, "password": PASSWORD})
        assert login.status_code == 200
        hdrs = {"x-csrf-token": login.json()["csrf"]}

        # Register event-level CRM link (starts UNAPPROVED)
        link_url = f"/api/companies/{w.company}/events/{po_event['id']}/crm-links"
        r1 = client.post(link_url, headers=hdrs, json={
            "workspace_id": ws_id,
            "engagement_id": "eng-blro-synth-s1",
            "plan_id": "plan-synth-s1",
            "plan_version": 1,
        })
        assert r1.status_code == 201
        link = r1.json()
        assert link["state"] == "UNAPPROVED"
        assert link["confirmed_by"] is None
        assert link["native_reference_id"] == f"normalized-{link['source_digest']}"

        # Replay is idempotent (same link id)
        r_dup = client.post(link_url, headers=hdrs, json={
            "workspace_id": ws_id,
            "engagement_id": "eng-blro-synth-s1",
            "plan_id": "plan-synth-s1",
            "plan_version": 1,
        })
        assert r_dup.status_code == 201 and r_dup.json()["id"] == link["id"]

        # Confirming before company binding is confirmed fails closed (409)
        r_fail = client.post(f"{link_url}/{link['id']}/confirm", headers=hdrs, json={})
        assert r_fail.status_code == 409 and r_fail.json()["code"] == "CRM_BINDING_UNCONFIRMED"

        # Register confirmed company binding using isolated PRICE_RT_REGISTRATION_PATH
        r_bind = client.post(f"/api/companies/{w.company}/crm-company-binding", headers=hdrs, json={
            "crm_workspace_id": ws_id,
            "price_company_id": w.company,
            "source_reference": "BLRO-SYNTH-2026-S1",
            "confirmed_by_human": True,
            "confirmed_by": "owner",
            "confirmation_ref": "SYNTH-OWNER-DECISION-001",
        })
        assert r_bind.status_code == 201 and r_bind.json()["confirmed_by_human"] is True

        # Now confirm event link -> CONFIRMED, still financial_confirmation=False and 0 journals
        r_conf = client.post(f"{link_url}/{link['id']}/confirm", headers=hdrs, json={})
        assert r_conf.status_code == 200
        assert r_conf.json()["state"] == "CONFIRMED"
        assert r_conf.json()["confirmed_by"] == w.owner.id
        assert r_conf.json()["financial_confirmation"] is False

        # Owner report projects crm_links & purchase_obligations[0].crm_link_state == 'CONFIRMED'
        rep = client.get(f"/api/companies/{w.company}/owner/reports", params={"start": "2026-09-01", "end": "2026-09-30"})
        assert rep.status_code == 200
        body = rep.json()
        assert len(body["payable_coverage"]["crm_links"]) == 1
        assert body["payable_coverage"]["crm_links"][0]["state"] == "CONFIRMED"
        assert body["payable_coverage"]["purchase_obligations"][0]["crm_link_state"] == "CONFIRMED"
        assert body["journal_ids"] == []

        earlier = client.get(
            f"/api/companies/{w.company}/owner/reports",
            params={"start": "2026-08-01", "end": "2026-08-31"},
        )
        assert earlier.status_code == 200
        assert earlier.json()["payable_coverage"]["crm_links"] == []

        if source_change == "reprocessed":
            extracts = Extractions(w.svc)
            doc = extracts.uploads.document(w.owner, w.company, po_event["document_ids"][0])
            extracts.reprocess(w.owner, w.company, doc["id"], ReprocessInput(
                expected_revision=doc["revision"],
                idempotency_key="reparse-crm-source",
                reason="source parser revalidation",
            ))
        else:
            with w.db.transaction() as connection:
                event = w.db.get(connection, w.company, "economic_event", po_event["id"])
                w.db.replace(connection, w.company, "economic_event", event["id"],
                             {**event, "lifecycle": "SUPERSEDED"}, event["revision"])

        stale_registration = client.post(link_url, headers=hdrs, json={
            "workspace_id": ws_id,
            "engagement_id": "eng-blro-synth-s1",
            "plan_id": "plan-synth-s1",
            "plan_version": 2,
        })
        assert stale_registration.status_code == 409
        assert stale_registration.json()["code"] == "SOURCE_CHANGED"

        for _ in range(2):
            stale_confirmation = client.post(f"{link_url}/{link['id']}/confirm", headers=hdrs, json={})
            assert stale_confirmation.status_code == 409
            assert stale_confirmation.json()["code"] == "CRM_LINK_SOURCE_CHANGED"
            listing = client.get(link_url)
            assert listing.status_code == 200
            stored = listing.json()["links"][0]
            assert stored["state"] == "SOURCE_CHANGED"
            assert stored["confirmed_by"] is None
            assert stored["confirmed_at"] is None
            assert stored["revision"] == r_conf.json()["revision"] + 1
