# noqa: SIZE_OK — unattended lifecycle scenarios share one synthetic CRM fixture.
from __future__ import annotations

import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient

from price.api import create_app
from price.db import Database, DomainError
from price.service import Service
from price.integrations.bolta_pipeline_client import BoltaClient
from price.integrations.bolta_models import BoltaCredentials, BoltaEnvironment, BusinessRegistrationState
from price.integrations.bolta_pipeline import BoltaPipeline, DurableBoltaWebhook
from price.integrations.bolta_pipeline_models import (
    BoltaOperation,
    ClobeObservationSource,
    CRMInvoiceIntent,
)
from price.integrations.bolta_pipeline_routes import BoltaRuntime
from price.integrations.bolta_store import BoltaStore
from price.integrations.bolta_pipeline_webhook import (
    BoltaWebhookVerifier,
    TaxInvoiceSuccessEvent,
)
from test_bolta_pipeline_client import INVOICE
from test_bolta_pipeline_webhook import SECRET, headers


WORKSPACE = UUID("11111111-2222-4333-8444-555555555555")
ACTIVE_NUMBER = "1000000028"


def client_for(handler: Callable[[httpx.Request], httpx.Response]) -> BoltaClient:
    return BoltaClient(
        BoltaCredentials(BoltaEnvironment.TEST, "test_pipeline_synthetic"),
        transport=httpx.MockTransport(handler),
    )


def bind_crm(w) -> str:
    with w.db.transaction() as connection:
        w.db.create(connection, w.company, "crm_company_binding", {
            "crm_workspace_id": str(WORKSPACE),
            "price_company_id": w.company,
            "confirmed_by_human": True,
            "source_reference": "synthetic-crm-reference",
        })
    return str(WORKSPACE)


def intent(
    workspace: str,
    evidence_id: str,
    *,
    operation: BoltaOperation = BoltaOperation.REGULAR,
    suffix: str = "001",
    **changes,
) -> CRMInvoiceIntent:
    original = None if operation in {
        BoltaOperation.REGULAR,
        BoltaOperation.REVERSE,
    } else "original-key"
    invoice = deepcopy(INVOICE)
    match operation:
        case BoltaOperation.TERMINATION:
            invoice = {"date": invoice["date"]}
        case BoltaOperation.DOUBLE_ISSUANCE:
            invoice = {}
        case BoltaOperation.CHANGE_SUPPLY_COST:
            invoice = {key: invoice[key] for key in ("date", "taxType", "items")}
            invoice["items"][0].update(supplyCost=-500, tax=-50)
        case BoltaOperation.RETURN_GOODS:
            invoice = {key: invoice[key] for key in ("date", "items")}
            invoice["items"][0].update(supplyCost=-500, tax=-50)
        case BoltaOperation.CORRECTION:
            invoice.pop("supplier")
    values = {
        "crm_workspace_id": workspace,
        "business_event_id": f"crm-event-{suffix}",
        "management_id": f"crm-management-{suffix}",
        "operation": operation,
        "invoice": invoice,
        "original_issuance_key": original,
        "business_registration_number": ACTIVE_NUMBER,
        "recipient_email": "recipient@example.test",
        "recipient_email_verified": True,
        "supply_evidence_ids": (evidence_id,),
        "supply_evidence_unambiguous": True,
        "clobe_source": ClobeObservationSource.NORMALIZED_FIXTURE,
        "clobe_snapshot_fresh": True,
        "clobe_coverage_complete": True,
        "clobe_reconciliation_complete": True,
        "issuance_eligible": True,
    }
    values.update(changes)
    return CRMInvoiceIntent.model_validate(values)


def active_status(number: str = ACTIVE_NUMBER) -> httpx.Response:
    return httpx.Response(200, json={
        "businessRegistrationNumber": number,
        "registration": {"status": "ACTIVE", "closedOn": None},
        "taxation": {"type": "GENERAL", "changedOn": "2026-01-01"},
    })


def seed_original(store, w, workspace):
    created = store.create(w.owner, w.company, intent(workspace, w.evidence, suffix="original"))
    store.complete_preflight(created["id"], BusinessRegistrationState.ACTIVE)
    work = store.claim(w.company, BoltaEnvironment.TEST, 0)
    store.bind_regular(work, "original-key")
    store.apply_poll(created["id"], "original-key", succeeded=True, nts_id="synthetic-nts")


def test_unattended_policy_is_disabled_by_default(w):
    workspace = bind_crm(w)
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return active_status()

    store = BoltaStore(w.svc)
    created = store.create(w.owner, w.company, intent(workspace, w.evidence))
    result = BoltaPipeline(store, client_for(handle)).run_unattended_once(w.company)

    assert result.action == "unattended_disabled"
    assert calls == 0
    assert created["state"] == "HOLD"
    assert created["hold_code"] == "PROVIDER_PREFLIGHT_REQUIRED"


def test_unattended_crm_to_signed_webhook_without_approval_endpoint(
    w,
):
    workspace = bind_crm(w)
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith(":check"):
            return active_status()
        return httpx.Response(200, json={"issuanceKey": "unattended-key"})

    runtime = BoltaRuntime(
        client_for(handle),
        BoltaWebhookVerifier(SECRET, clock=lambda: 1_800_000_000),
        unattended_enabled=True,
    )
    with TestClient(create_app(w.db.path, bolta_runtime=runtime)) as http:
        login = http.post(
            "/api/login",
            json={"username": w.owner.username, "password": "Test-Only-Price-2026!"},
        )
        http.headers["x-csrf-token"] = login.json()["csrf"]
        prefix = f"/api/companies/{w.company}/bolta"
        created = http.post(
            prefix + "/intents",
            json=intent(workspace, w.evidence, suffix="app").model_dump(mode="json"),
        )
        assert created.status_code == 201, created.text
        body = (
            b'{"eventType":"TAX_INVOICE_ISSUANCE_SUCCESS",'
            b'"data":{"issuanceKey":"unattended-key",'
            b'"taxInvoiceUrl":"https://example.test/unattended"}}'
        )
        webhook = http.post(
            "/webhooks/bolta/test",
            content=body,
            headers=headers(body),
        )
        with w.db.connect() as connection:
            assert connection.execute("SELECT state FROM bolta_webhook_inbox").fetchone()[0] == "RECEIVED"
        dispatched = http.post(prefix + "/unattended/run", json={})
        assert http.post("/webhooks/bolta/test", content=body, headers=headers(body)).status_code == 204
        with w.db.connect() as connection:
            assert connection.execute("SELECT state FROM bolta_webhook_inbox").fetchone()[0] == "APPLIED"
            assert connection.execute(
                "SELECT count(*) FROM objects WHERE kind IN ('journal','approval','automation_effect')"
            ).fetchone()[0] == 0
        current = http.get(prefix + "/intents").json()["intents"][0]

    assert dispatched.json()["state"] == "SUCCEEDED"
    assert webhook.status_code == 204
    assert current["state"] == "SUCCEEDED"
    assert current["business_status"] == "ACTIVE"
    assert current["business_status_checked_at"]
    assert paths == [
        "/v1/businessRegistrationStatuses:check",
        "/v1/taxInvoices/issue",
    ]


def test_unattended_status_polling_completes_without_webhook(w):
    workspace = bind_crm(w)
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith(":check"):
            return active_status()
        if request.method == "POST":
            return httpx.Response(200, json={"issuanceKey": "poll-key"})
        return httpx.Response(200, json={
            "issuanceKey": "poll-key",
            "ntsTransactionId": "nts-poll",
            "issuedAt": "2026-12-05T00:00:00Z",
        })

    store = BoltaStore(w.svc)
    store.create(w.owner, w.company, intent(workspace, w.evidence))
    pipeline = BoltaPipeline(
        store,
        client_for(handle),
        unattended_enabled=True,
    )

    dispatched = pipeline.run_unattended_once(w.company)
    completed = pipeline.poll_once(w.company)

    assert dispatched.state == "ACCEPTED"
    assert completed.state == "SUCCEEDED"
    assert paths == [
        "/v1/businessRegistrationStatuses:check",
        "/v1/taxInvoices/issue",
        "/v1/taxInvoices/poll-key",
    ]


@pytest.mark.parametrize(
    ("changes", "hold_code"),
    [
        ({"recipient_email_verified": False}, "RECIPIENT_EMAIL_UNVERIFIED"),
        ({"recipient_email": "different@example.test"}, "RECIPIENT_EMAIL_MISMATCH"),
        ({"business_registration_number": "1000000014"}, "RECIPIENT_BUSINESS_MISMATCH"),
        ({"supply_evidence_unambiguous": False}, "SUPPLY_EVIDENCE_AMBIGUOUS"),
        ({"clobe_snapshot_fresh": False}, "CLOBE_SNAPSHOT_STALE"),
        ({"clobe_coverage_complete": False}, "CLOBE_COVERAGE_INCOMPLETE"),
        (
            {"clobe_reconciliation_complete": False},
            "CLOBE_RECONCILIATION_INCOMPLETE",
        ),
        ({"issuance_eligible": False}, "ISSUANCE_NOT_ELIGIBLE"),
    ],
)
def test_local_negative_gates_hold_without_provider_call(
    w,
    changes,
    hold_code,
):
    workspace = bind_crm(w)
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return active_status()

    store = BoltaStore(w.svc)
    created = store.create(
        w.owner,
        w.company,
        intent(workspace, w.evidence, **changes),
    )
    result = BoltaPipeline(
        store,
        client_for(handle),
        unattended_enabled=True,
    ).run_unattended_once(w.company)

    assert result.action == "idle"
    assert calls == 0
    assert created["hold_code"] == hold_code


@pytest.mark.parametrize(
    ("provider_response", "hold_code"),
    [
        (
            httpx.Response(200, json={
                "businessRegistrationNumber": ACTIVE_NUMBER,
                "registration": {"status": "SUSPENDED", "closedOn": None},
                "taxation": {"type": "GENERAL", "changedOn": "2026-01-01"},
            }),
            "BUSINESS_STATUS_NOT_ACTIVE",
        ),
        *[
            (httpx.Response(200, json={
                "businessRegistrationNumber": ACTIVE_NUMBER,
                "registration": {"status": state, "closedOn": None},
                "taxation": None,
            }), "BUSINESS_STATUS_NOT_ACTIVE")
            for state in ("UNKNOWN", "NOT_REGISTERED")
        ],
        (active_status(number="1000000014"), "BUSINESS_STATUS_LOOKUP_FAILED"),
        (
            httpx.Response(
                503,
                json={
                    "code": "LOOKUP_UNAVAILABLE",
                    "message": "synthetic",
                    "traceId": "synthetic",
                },
            ),
            "BUSINESS_STATUS_LOOKUP_FAILED",
        ),
    ],
)
def test_provider_preflight_negative_results_hold_without_create(
    w,
    provider_response,
    hold_code,
):
    workspace = bind_crm(w)
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return provider_response

    store = BoltaStore(w.svc)
    store.create(w.owner, w.company, intent(workspace, w.evidence))
    result = BoltaPipeline(
        store,
        client_for(handle),
        unattended_enabled=True,
    ).run_unattended_once(w.company)
    current = store.list(w.owner, w.company)[0]

    assert result.state == "HOLD"
    assert current["hold_code"] == hold_code
    assert paths == ["/v1/businessRegistrationStatuses:check"]


def test_reverse_request_and_poll_never_request_supplier_approval(
    w,
):
    workspace = bind_crm(w)
    paths: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append((request.method, request.url.path))
        if request.url.path.endswith(":check"):
            return active_status()
        if request.method == "POST":
            return httpx.Response(200, json={"issuanceKey": "reverse-key"})
        return httpx.Response(200, json={
            "issuanceKey": "reverse-key",
            "status": "ISSUED",
            "approvalDueDate": None,
            "failure": None,
        })

    store = BoltaStore(w.svc)
    store.create(
        w.owner,
        w.company,
        intent(
            workspace,
            w.evidence,
            operation=BoltaOperation.REVERSE,
            suffix="reverse",
        ),
    )
    pipeline = BoltaPipeline(
        store,
        client_for(handle),
        unattended_enabled=True,
    )

    dispatched = pipeline.run_unattended_once(w.company)
    completed = pipeline.poll_once(w.company)

    assert dispatched.state == "ACCEPTED"
    assert completed.state == "SUCCEEDED"
    assert paths == [
        ("POST", "/v1/businessRegistrationStatuses:check"),
        ("POST", "/v1/taxInvoices/issueRequest"),
        ("GET", "/v1/taxInvoices/reverse-key/issueRequest"),
    ]
    assert all(not path.endswith("/grant") for _, path in paths)


@pytest.mark.parametrize(
    ("operation", "expected_path"),
    [
        (BoltaOperation.TERMINATION, "/v1/taxInvoices/original-key/amend/termination"),
        (
            BoltaOperation.CHANGE_SUPPLY_COST,
            "/v1/taxInvoices/original-key/amend/changeSupplyCost",
        ),
        (
            BoltaOperation.DOUBLE_ISSUANCE,
            "/v1/taxInvoices/original-key/amend/doubleIssuance",
        ),
        (BoltaOperation.RETURN_GOODS, "/v1/taxInvoices/original-key/amend/return"),
        (BoltaOperation.CORRECTION, "/v1/taxInvoices/original-key/amend/misspell"),
    ],
)
def test_all_amendments_dispatch_with_persisted_reference(
    w,
    operation,
    expected_path,
):
    workspace = bind_crm(w)
    seen: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(":check"):
            return active_status()
        seen.append((
            request.url.path,
            request.headers["bolta-client-reference-id"],
        ))
        if operation is BoltaOperation.CORRECTION:
            return httpx.Response(200, json={
                "issuanceKey": "corrected-key",
                "cancelIssuanceKey": "cancellation-key",
            })
        return httpx.Response(200, json={"issuanceKey": "amendment-key"})

    store = BoltaStore(w.svc)
    seed_original(store, w, workspace)
    created = store.create(
        w.owner,
        w.company,
        intent(
            workspace,
            w.evidence,
            operation=operation,
            suffix=operation.value,
        ),
    )
    result = BoltaPipeline(
        store,
        client_for(handle),
        unattended_enabled=True,
    ).run_unattended_once(w.company)

    assert result.state == "ACCEPTED"
    assert seen == [(expected_path, created["client_reference_id"])]
    if operation is BoltaOperation.CORRECTION:
        current = store.list(w.owner, w.company)[1]
        assert {leg["role"]: leg["issuance_key"] for leg in current["legs"]} == {
            "corrected": "corrected-key",
            "cancellation": "cancellation-key",
        }
        assert store.apply_poll(created["id"], "corrected-key", succeeded=True) == "ACCEPTED"
        assert store.apply_poll(created["id"], "cancellation-key", succeeded=True) == "SUCCEEDED"


def test_uncertain_create_restarts_with_reference_lookup_only(w):
    workspace = bind_crm(w)
    paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith(":check"):
            return active_status()
        if request.method == "POST":
            raise httpx.ReadTimeout("synthetic lost response", request=request)
        return httpx.Response(200, json={
            "issuanceKey": "recovered-key",
            "clientReferenceId": request.url.params["clientReferenceId"],
            "message": "processing",
        })

    store = BoltaStore(w.svc)
    store.create(w.owner, w.company, intent(workspace, w.evidence))
    pipeline = BoltaPipeline(
        store,
        client_for(handle),
        unattended_enabled=True,
        clock=lambda: 100,
    )

    first = pipeline.run_unattended_once(w.company)
    second = pipeline.run_unattended_once(w.company)

    assert first.state == "RECOVERING"
    assert second.state == "ACCEPTED"
    assert paths == [
        "/v1/businessRegistrationStatuses:check",
        "/v1/taxInvoices/issue",
        "/v1/taxInvoices/issue/status",
    ]


def test_correction_uncertainty_keeps_paired_leg_hold(w):
    workspace = bind_crm(w)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(":check"):
            return active_status()
        if request.method == "POST":
            raise httpx.ReadTimeout("synthetic correction uncertainty", request=request)
        return httpx.Response(200, json={
            "issuanceKey": "recovered-corrected-key",
            "clientReferenceId": request.url.params["clientReferenceId"],
            "message": "processing",
        })

    store = BoltaStore(w.svc)
    seed_original(store, w, workspace)
    store.create(
        w.owner,
        w.company,
        intent(
            workspace,
            w.evidence,
            operation=BoltaOperation.CORRECTION,
            suffix="correction-uncertain",
        ),
    )
    pipeline = BoltaPipeline(
        store,
        client_for(handle),
        unattended_enabled=True,
        clock=lambda: 100,
    )

    pipeline.run_unattended_once(w.company)
    result = pipeline.run_unattended_once(w.company)
    current = store.list(w.owner, w.company)[1]

    assert result.state == "HOLD"
    assert current["hold_code"] == "PAIRED_CANCELLATION_KEY_UNKNOWN"
    assert current["legs"][0]["role"] == "corrected"


def test_webhook_processing_failure_rolls_back_for_redelivery(w):
    workspace = bind_crm(w)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(":check"):
            return active_status()
        return httpx.Response(200, json={"issuanceKey": "retry-key"})

    store = BoltaStore(w.svc)
    store.create(w.owner, w.company, intent(workspace, w.evidence))
    BoltaPipeline(
        store,
        client_for(handle),
        unattended_enabled=True,
    ).run_unattended_once(w.company)
    event = TaxInvoiceSuccessEvent.model_validate({
        "eventType": "TAX_INVOICE_ISSUANCE_SUCCESS",
        "data": {
            "issuanceKey": "retry-key",
            "taxInvoiceUrl": "https://example.test/retry",
        },
    })
    receiver = DurableBoltaWebhook(store, BoltaEnvironment.TEST)
    with w.db.connect() as connection:
        connection.execute(
            "CREATE TRIGGER fail_bolta_leg_update BEFORE UPDATE ON bolta_legs "
            "BEGIN SELECT RAISE(ABORT,'synthetic consumer failure'); END"
        )

    with pytest.raises(sqlite3.IntegrityError):
        receiver.receive_event("retry-event", event)

    with w.db.connect() as connection:
        assert connection.execute(
            "SELECT count(*) FROM bolta_webhook_inbox "
            "WHERE environment='test' AND event_id='retry-event'"
        ).fetchone()[0] == 0
        connection.execute("DROP TRIGGER fail_bolta_leg_update")

    receiver.receive_event("retry-event", event)
    assert store.list(w.owner, w.company)[0]["state"] == "SUCCEEDED"


def test_work_can_be_reclaimed_after_a_crash_in_both_lease_states(w):
    store = BoltaStore(w.svc)
    workspace = bind_crm(w)
    created = store.create(w.owner, w.company, intent(workspace, w.evidence))
    assert store.complete_preflight(created["id"], BusinessRegistrationState.ACTIVE)
    restarted = BoltaStore(Service(Database(w.db.path)))
    barrier = Barrier(2)

    def concurrent_claim(worker):
        barrier.wait(timeout=5)
        return worker.claim(w.company, BoltaEnvironment.TEST, 100, lease_seconds=10)

    with ThreadPoolExecutor(max_workers=2) as executor:
        claims = list(executor.map(concurrent_claim, (store, restarted)))
    assert claims.count(None) == 1
    first = next(claim for claim in claims if claim is not None)
    assert not first.recover_only

    assert restarted.claim(w.company, BoltaEnvironment.TEST, 109) is None
    second = restarted.claim(w.company, BoltaEnvironment.TEST, 110, lease_seconds=10)
    assert second is not None and second.recover_only
    assert restarted.claim(w.company, BoltaEnvironment.TEST, 119) is None
    third = store.claim(w.company, BoltaEnvironment.TEST, 120)
    assert third is not None and third.recover_only
    assert first.client_reference_id == second.client_reference_id == third.client_reference_id
    for expired in (first, second):
        with pytest.raises(DomainError) as lost:
            store.bind_regular(expired, "stale-key")
        assert lost.value.code == "BOLTA_LEASE_LOST"
    assert store.bind_regular(third, "recovered-key") == "ACCEPTED"


@pytest.mark.parametrize("lookup_status", [400, 404, 200])
def test_missing_or_unmatched_reference_holds_without_create_replay(w, lookup_status):
    workspace = bind_crm(w)
    calls = []

    def handle(request):
        if request.url.path.endswith(":check"):
            return active_status()
        calls.append(request)
        if request.method == "POST":
            raise httpx.ReadTimeout("synthetic timeout")
        return httpx.Response(lookup_status, json={
            "issuanceKey": "other-key",
            "clientReferenceId": "other-reference",
            "message": "processing",
        })

    store = BoltaStore(w.svc)
    created = store.create(w.owner, w.company, intent(workspace, w.evidence))
    pipeline = BoltaPipeline(store, client_for(handle), unattended_enabled=True)
    assert pipeline.run_unattended_once(w.company).state == "RECOVERING"
    assert pipeline.run_unattended_once(w.company).state == "HOLD"
    assert pipeline.run_unattended_once(w.company).state == "IDLE"
    assert [request.method for request in calls] == ["POST", "GET"]
    assert calls[1].url.params["clientReferenceId"] == created["client_reference_id"]
    current = store.list(w.owner, w.company)[0]
    assert current["legs"] == []
    expected = "REFERENCE_LOOKUP_UNCERTAIN" if lookup_status == 200 else "REFERENCE_NOT_FOUND"
    assert current["hold_code"] == expected


def test_poll_unknown_can_recover_and_a_late_error_cannot_reverse_success(w):
    store = BoltaStore(w.svc)
    workspace = bind_crm(w)
    created = store.create(w.owner, w.company, intent(workspace, w.evidence))
    store.complete_preflight(created["id"], BusinessRegistrationState.ACTIVE)
    work = store.claim(w.company, BoltaEnvironment.TEST, 100)
    store.bind_regular(work, "poll-key")
    responses = iter([
        httpx.Response(404),
        httpx.Response(200, json={
            "issuanceKey": "poll-key",
            "ntsTransactionId": "synthetic-nts",
            "issuedAt": "2026-12-05T00:00:00Z",
        }),
    ])
    pipeline = BoltaPipeline(store, client_for(lambda request: next(responses)))
    assert pipeline.poll_once(w.company).state == "HOLD"
    assert store.list(w.owner, w.company)[0]["hold_code"] == "POLL_REFERENCE_UNKNOWN"
    assert pipeline.poll_once(w.company).state == "SUCCEEDED"
    assert store.apply_poll(created["id"], "poll-key", hold_code="POLL_REFERENCE_UNKNOWN") == "SUCCEEDED"


def test_crm_binding_and_reference_scope(w):
    store = BoltaStore(w.svc)
    data = intent(str(WORKSPACE), w.evidence)
    with pytest.raises(DomainError) as unbound:
        store.create(w.owner, w.company, data)
    assert unbound.value.code == "CRM_BINDING_REQUIRED"
    bind_crm(w)
    with pytest.raises(DomainError) as mismatch:
        store.create(w.owner, w.company, data.model_copy(update={"crm_workspace_id": "other"}))
    assert mismatch.value.code == "CRM_WORKSPACE_MISMATCH"
    created = store.create(w.owner, w.company, data)
    assert store.create(w.owner, w.company, data) == created
    with pytest.raises(DomainError) as collision:
        store.create(w.owner, w.company, data.model_copy(update={"management_id": "other"}))
    assert collision.value.code == "BOLTA_REFERENCE_CONFLICT"
    with w.db.connect() as connection:
        assert connection.execute("SELECT count(*) FROM bolta_intents").fetchone()[0] == 1
        assert connection.execute("SELECT state FROM bolta_outbox").fetchone()[0] == "BLOCKED"


def test_version_one_database_gains_bolta_tables(tmp_path):
    db_path = tmp_path / "before.sqlite"
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE schema_version(version INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO schema_version VALUES(1)")
    with Database(db_path).connect() as connection:
        assert connection.execute("SELECT max(version) FROM schema_version").fetchone()[0] == 1
        assert {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'bolta_*'"
        )} == {"bolta_intents", "bolta_outbox", "bolta_legs", "bolta_webhook_inbox", "bolta_notices"}


def test_outbox_insert_failure_rolls_back_intent_and_can_retry(w):
    store = BoltaStore(w.svc)
    data = intent(bind_crm(w), w.evidence)
    with w.db.connect() as connection:
        connection.execute(
            "CREATE TRIGGER fail_outbox BEFORE INSERT ON bolta_outbox "
            "BEGIN SELECT RAISE(ABORT,'synthetic outbox failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="synthetic outbox failure"):
        store.create(w.owner, w.company, data)
    assert store.list(w.owner, w.company) == []
    with w.db.connect() as connection:
        connection.execute("DROP TRIGGER fail_outbox")
    assert store.create(w.owner, w.company, data)["state"] == "HOLD"


def test_changed_content_replay_is_rejected_for_existing_crm_identifiers(w):
    store = BoltaStore(w.svc)
    data = intent(bind_crm(w), w.evidence)
    created = store.create(w.owner, w.company, data)
    assert store.create(w.owner, w.company, data) == created

    changed_invoice = deepcopy(data.invoice)
    changed_invoice["items"][0]["supplyCost"] = 2000
    changed_invoice["items"][0]["tax"] = 200
    for variant in (
        data.model_copy(update={"invoice": changed_invoice}),
        data.model_copy(update={"recipient_email": "other@example.test"}),
        data.model_copy(update={"issuance_eligible": False}),
    ):
        with pytest.raises(DomainError) as conflict:
            store.create(w.owner, w.company, variant)
        assert conflict.value.code == "BOLTA_INTENT_CONFLICT"
        assert conflict.value.status == 409


@pytest.mark.parametrize(
    "bad_tax",
    [100.5, True, False, "100", None],
)
def test_non_integer_or_boolean_tax_amounts_are_rejected_at_boundary(bad_tax):
    bad_invoice = deepcopy(INVOICE)
    bad_invoice["items"][0]["tax"] = bad_tax
    with pytest.raises(ValueError, match="MONETARY_AMOUNT_INVALID"):
        intent(str(WORKSPACE), "ev-1", invoice=bad_invoice)


@pytest.mark.parametrize("bad_supply", [1000.5, True, False, "1000"])
def test_non_integer_or_boolean_supply_cost_is_rejected_at_boundary(bad_supply):
    bad_invoice = deepcopy(INVOICE)
    bad_invoice["items"][0]["supplyCost"] = bad_supply
    with pytest.raises(ValueError, match="MONETARY_AMOUNT_INVALID"):
        intent(str(WORKSPACE), "ev-1", invoice=bad_invoice)


def test_authoritative_poll_success_supersedes_failure_webhook(w):
    from price.integrations.bolta_pipeline_webhook import TaxInvoiceFailureEvent

    store = BoltaStore(w.svc)
    workspace = bind_crm(w)
    created = store.create(w.owner, w.company, intent(workspace, w.evidence))
    store.complete_preflight(created["id"], BusinessRegistrationState.ACTIVE)
    work = store.claim(w.company, BoltaEnvironment.TEST, 100)
    store.bind_regular(work, "fail-then-poll-key")

    failure_event = TaxInvoiceFailureEvent.model_validate({
        "eventType": "TAX_INVOICE_ISSUANCE_FAILURE",
        "data": {
            "issuanceKey": "fail-then-poll-key",
            "cause": {"code": "TEMP_ERROR", "message": "temporary provider error"},
        },
    })
    store.receive_webhook(BoltaEnvironment.TEST, "evt-fail-1", failure_event)
    after_fail = store.list(w.owner, w.company)[0]
    assert after_fail["state"] == "HOLD"
    assert after_fail["hold_code"] == "PROVIDER_ISSUANCE_FAILED"
    assert after_fail["legs"][0]["state"] == "FAILED"

    pipeline = BoltaPipeline(
        store,
        client_for(lambda _req: httpx.Response(200, json={
            "issuanceKey": "fail-then-poll-key",
            "ntsTransactionId": "synthetic-nts-recovered",
            "issuedAt": "2026-12-05T00:00:00Z",
        })),
    )
    assert pipeline.poll_once(w.company).state == "SUCCEEDED"
    recovered = store.list(w.owner, w.company)[0]
    assert recovered["state"] == "SUCCEEDED"
    assert recovered["hold_code"] is None
    assert recovered["legs"][0]["state"] == "SUCCEEDED"
    assert recovered["legs"][0]["nts_transaction_id"] == "synthetic-nts-recovered"
    assert recovered["legs"][0]["provider_code"] is None
    assert store.apply_poll(created["id"], "fail-then-poll-key", hold_code="POLL_REFERENCE_UNKNOWN") == "SUCCEEDED"
