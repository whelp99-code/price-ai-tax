# noqa: SIZE_OK — official endpoint contract matrix shares one synthetic invoice.
from __future__ import annotations

import base64
from collections.abc import Callable
import httpx
import pytest

from price.integrations.bolta_pipeline_client import (
    BoltaApiError,
    BoltaClient,
    BoltaCredentials,
    BoltaEnvironment,
    BoltaReferenceError,
    BoltaTransportError,
)


INVOICE = {
    "date": "2026-12-05",
    "purpose": "CLAIM",
    "taxType": "TAXABLE",
    "supplier": {
        "identificationNumber": "1000000014",
        "organizationName": "Synthetic Supplier",
        "representativeName": "Test Supplier",
        "manager": {"email": "supplier@example.test"},
    },
    "supplied": {
        "identificationNumber": "1000000028",
        "organizationName": "Synthetic Recipient",
        "representativeName": "Test Recipient",
        "managers": [{"email": "recipient@example.test"}],
    },
    "items": [
        {
            "date": "2026-12-05",
            "name": "Synthetic service",
            "supplyCost": 1000,
            "tax": 100,
        }
    ],
}


def client_for(handler: Callable[[httpx.Request], httpx.Response]) -> BoltaClient:
    credentials = BoltaCredentials(BoltaEnvironment.TEST, "test_synthetic_only")
    return BoltaClient(credentials, transport=httpx.MockTransport(handler))


def test_credentials_are_environment_scoped_and_redacted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOLTA_TEST_API_KEY", "test_synthetic_only")

    credentials = BoltaCredentials.from_environment(BoltaEnvironment.TEST)

    assert credentials.api_key == "test_synthetic_only"
    assert "test_synthetic_only" not in repr(credentials)


def test_credentials_reject_a_key_from_the_other_environment() -> None:
    with pytest.raises(ValueError, match="test_"):
        BoltaCredentials(BoltaEnvironment.TEST, "wrong_environment")


def test_issue_uses_basic_auth_and_client_reference() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        expected = base64.b64encode(b"test_synthetic_only:").decode()
        assert request.method == "POST"
        assert request.url.path == "/v1/taxInvoices/issue"
        assert request.headers["authorization"] == f"Basic {expected}"
        assert request.headers["bolta-client-reference-id"] == "price-invoice-001"
        return httpx.Response(200, json={"issuanceKey": "issue-key"})

    result = client_for(handle).issue_tax_invoice(INVOICE, "price-invoice-001")

    assert result.issuance_key == "issue-key"
    assert result.recovered_by_reference is False


def test_timeout_recovery_looks_up_reference_without_resending() -> None:
    methods: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("response lost", request=request)
        assert request.url.path == "/v1/taxInvoices/issue/status"
        assert request.url.params["clientReferenceId"] == "price-timeout-001"
        return httpx.Response(
            200,
            json={
                "issuanceKey": "recovered-key",
                "clientReferenceId": "price-timeout-001",
                "message": "processing",
            },
        )

    result = client_for(handle).issue_tax_invoice_with_timeout_recovery(
        INVOICE,
        "price-timeout-001",
    )

    assert methods == ["POST", "GET"]
    assert result.issuance_key == "recovered-key"
    assert result.recovered_by_reference is True
    assert result.status_message == "processing"


def test_blank_reference_is_rejected_before_network() -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"issuanceKey": "must-not-run"})

    with pytest.raises(BoltaReferenceError):
        client_for(handle).issue_tax_invoice(INVOICE, "   ")

    assert calls == 0


def test_duplicate_reference_error_is_not_treated_as_idempotent_success() -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            json={
                "code": "INVALID_REQUEST",
                "message": "duplicate or invalid request",
                "traceId": "trace-synthetic",
            },
        )

    with pytest.raises(BoltaApiError) as error:
        client_for(handle).issue_tax_invoice(INVOICE, "price-duplicate-001")

    assert error.value.status_code == 400
    assert error.value.code == "INVALID_REQUEST"
    assert calls == 1


def test_empty_authentication_error_body_is_preserved() -> None:
    client = client_for(lambda request: httpx.Response(401))

    with pytest.raises(BoltaApiError) as error:
        client.get_issue_by_reference("price-reference-001")

    assert error.value.status_code == 401
    assert error.value.code is None
    assert error.value.trace_id is None


def test_correction_returns_both_required_issuance_keys() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/v1/taxInvoices/original-key/amend/misspell"
        assert "trustee" not in request.read().decode()
        return httpx.Response(
            200,
            json={
                "issuanceKey": "corrected-key",
                "cancelIssuanceKey": "cancellation-key",
            },
        )

    result = client_for(handle).correct_entries(
        "original-key",
        {
            "date": "2026-12-05",
            "purpose": "CLAIM",
            "taxType": "TAXABLE",
            "supplied": INVOICE["supplied"],
            "items": INVOICE["items"],
        },
        "price-correction-001",
    )

    assert result.corrected_issuance_key == "corrected-key"
    assert result.cancellation_issuance_key == "cancellation-key"


def test_all_five_amendment_reasons_use_exact_routes_and_references() -> None:
    seen: list[tuple[str, str, str, bytes]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append((
            request.method,
            request.url.path,
            request.headers["bolta-client-reference-id"],
            request.read(),
        ))
        if request.url.path.endswith("/misspell"):
            return httpx.Response(
                200,
                json={"issuanceKey": "corrected", "cancelIssuanceKey": "canceled"},
            )
        return httpx.Response(200, json={"issuanceKey": "amended"})

    client = client_for(handle)
    client.terminate_contract("original", {"date": "2026-12-05"}, "ref-termination")
    client.change_supply_cost("original", {"date": "2026-12-05", "taxType": "TAXABLE", "items": INVOICE["items"]}, "ref-change")
    client.cancel_double_issuance("original", "ref-double")
    client.return_goods("original", {"date": "2026-12-05", "items": INVOICE["items"]}, "ref-return")
    client.correct_entries(
        "original",
        {
            "date": "2026-12-05",
            "purpose": "CLAIM",
            "taxType": "TAXABLE",
            "supplied": INVOICE["supplied"],
            "items": INVOICE["items"],
        },
        "ref-misspell",
    )

    assert [(method, path, reference) for method, path, reference, _ in seen] == [
        ("POST", "/v1/taxInvoices/original/amend/termination", "ref-termination"),
        ("POST", "/v1/taxInvoices/original/amend/changeSupplyCost", "ref-change"),
        ("POST", "/v1/taxInvoices/original/amend/doubleIssuance", "ref-double"),
        ("POST", "/v1/taxInvoices/original/amend/return", "ref-return"),
        ("POST", "/v1/taxInvoices/original/amend/misspell", "ref-misspell"),
    ]
    assert seen[2][3] in (b"", b"null")


def test_completed_invoice_and_business_registration_lookups_parse() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/taxInvoices/issued-key":
            return httpx.Response(200, json={
                "issuanceKey": "issued-key",
                "ntsTransactionId": "nts-synthetic",
                "issuedAt": "2026-12-05T00:00:00Z",
            })
        if request.url.path.endswith(":checkBulk"):
            return httpx.Response(200, json={"results": [{
                "businessRegistrationNumber": "1000000014",
                "status": {
                    "businessRegistrationNumber": "1000000014",
                    "registration": {"status": "ACTIVE", "closedOn": None},
                    "taxation": {"type": "GENERAL", "changedOn": "2026-01-01"},
                },
            }]})
        return httpx.Response(200, json={
            "businessRegistrationNumber": "1000000014",
            "registration": {"status": "ACTIVE", "closedOn": None},
            "taxation": {"type": "GENERAL", "changedOn": "2026-01-01"},
        })

    client = client_for(handle)
    receipt = client.get_tax_invoice("issued-key")
    single = client.get_business_registration_status("1000000014")
    bulk = client.get_business_registration_statuses(("1000000014",))

    assert receipt.nts_transaction_id == "nts-synthetic"
    assert single.registration.status.value == "ACTIVE"
    assert bulk.results[0].status is not None
    assert bulk.results[0].status.registration.status.value == "ACTIVE"


@pytest.mark.parametrize(
    ("status", "failure"),
    [
        ("REQUESTED", None),
        ("APPROVED", None),
        ("ISSUED", None),
        ("REJECTED", None),
        ("CANCELED", None),
        ("EXPIRED", None),
        (
            "FAILED",
            {
                "stage": "SUBMISSION",
                "code": "SUBMISSION_FAILED",
                "message": "synthetic failure",
            },
        ),
    ],
)
def test_reverse_request_status_parses_the_official_lifecycle(
    status: str,
    failure: dict[str, str] | None,
) -> None:
    client = client_for(
        lambda request: httpx.Response(
            200,
            json={
                "issuanceKey": "reverse-key",
                "status": status,
                "approvalDueDate": None,
                "failure": failure,
            },
        )
    )

    result = client.get_reverse_issue_status("reverse-key")

    assert result.status.value == status
    assert (result.failure.code if result.failure else None) == (
        failure["code"] if failure else None
    )


def test_reverse_request_approval_and_cancel_use_exact_routes() -> None:
    seen: list[tuple[str, str, bytes]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        content = request.read()
        seen.append((request.method, request.url.path, content))
        if request.method == "POST":
            return httpx.Response(200, json={"issuanceKey": "reverse-key"})
        if request.method == "GET":
            return httpx.Response(200, json={"url": "https://approval.example.test/"})
        return httpx.Response(200, json={"issuanceKey": "reverse-key"})

    client = client_for(handle)
    requested = client.request_reverse_issue(INVOICE, "price-reverse-001")
    approval = client.get_reverse_approval_url("reverse-key")
    canceled = client.cancel_reverse_issue("reverse-key")

    assert requested.issuance_key == "reverse-key"
    assert approval.url == "https://approval.example.test/"
    assert canceled.issuance_key == "reverse-key"
    assert seen[0][0:2] == ("POST", "/v1/taxInvoices/issueRequest")
    assert seen[0][2]
    assert seen[1:] == [
        ("GET", "/v1/taxInvoices/reverse-key/issueRequest/grant", b""),
        ("PUT", "/v1/taxInvoices/reverse-key/issueRequest/cancel", b""),
    ]
