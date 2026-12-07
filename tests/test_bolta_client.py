import base64

import httpx
import pytest

from price.integrations.bolta_client import Amendment, BoltaClient, BoltaError, ReverseStatus


def client(handler):
    return BoltaClient("test_synthetic_fixture", transport=httpx.MockTransport(handler), timeout=2)


@pytest.mark.parametrize("outcome", ["timeout", "duplicate", "server"])
def test_reference_recovery_never_reposts(outcome):
    calls = []
    reference = "fixture + &"
    def handle(request):
        calls.append((request.method, request.url.path))
        assert request.url.host == "xapi.bolta.io"
        assert request.headers["Authorization"] == (
            "Basic " + base64.b64encode(b"test_synthetic_fixture:").decode()
        )
        assert request.extensions["timeout"]["read"] == 2
        if request.method == "GET":
            assert request.url.params["clientReferenceId"] == reference
            return httpx.Response(200, json={
                "issuanceKey": "invoice-fixture", "clientReferenceId": reference,
                "message": "opaque provider text",
            })
        assert request.headers["Bolta-Client-Reference-Id"] == reference
        if outcome == "timeout":
            raise httpx.ReadTimeout("sensitive diagnostic", request=request)
        if outcome == "server":
            return httpx.Response(503)
        return httpx.Response(400, json={"code": "INVALID_REQUEST"})

    with client(handle) as bolta:
        result = bolta.issue({}, reference=reference)
    assert result.issuance_key == "invoice-fixture"
    assert result.recovered_by_reference
    assert calls == [
        ("POST", "/v1/taxInvoices/issue"),
        ("GET", "/v1/taxInvoices/issue/status"),
    ]


@pytest.mark.parametrize("status", [301, 401, 403, 404, 429, 503])
def test_status_and_safe_diagnostics(status):
    def handle(request):
        return httpx.Response(status, text="sensitive provider payload")
    with client(handle) as bolta, pytest.raises(BoltaError) as caught:
        bolta.issue({})
    assert caught.value.status == status
    assert "sensitive" not in str(caught.value)


def test_unresolved_timeout_does_not_retry_write():
    calls = []
    def handle(request):
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("private", request=request)
        return httpx.Response(400, json={"code": "INVALID_REQUEST"})

    with client(handle) as bolta, pytest.raises(BoltaError, match="timeout") as caught:
        bolta.issue({}, reference="fixture")
    assert caught.value.__context__ is None
    assert calls == ["POST", "GET"]


@pytest.mark.parametrize("reason", list(Amendment))
def test_amendment_paths_and_correction_pair(reason):
    payload = None if reason is Amendment.DOUBLE_ISSUANCE else {"date": "2026-01-01"}
    def handle(request):
        assert request.method == "POST"
        assert request.url.raw_path == f"/v1/taxInvoices/synthetic%2Fkey/amend/{reason}".encode()
        if payload is None:
            assert request.content == b""
        data = {"issuanceKey": "new"}
        if reason is Amendment.CORRECTION:
            data["cancelIssuanceKey"] = "offset"
        return httpx.Response(200, json=data)
    with client(handle) as bolta:
        result = bolta.amend("synthetic/key", reason, payload)
    assert result.issuance_key == "new"
    assert result.cancel_issuance_key == ("offset" if reason is Amendment.CORRECTION else None)


def test_correction_reference_cannot_recover_offset_key():
    def handle(request):
        if request.method == "POST":
            return httpx.Response(400, json={"code": "INVALID_REQUEST"})
        return httpx.Response(200, json={
            "issuanceKey": "corrected", "clientReferenceId": "fixture", "message": "",
        })
    with client(handle) as bolta:
        result = bolta.amend("original", Amendment.CORRECTION, {}, reference="fixture")
    assert result.recovered_by_reference
    assert result.issuance_key == "corrected"
    assert result.cancel_issuance_key is None


@pytest.mark.parametrize("status", list(ReverseStatus))
def test_reverse_status(status):
    def handle(request):
        assert request.method == "GET"
        assert request.url.path == "/v1/taxInvoices/fixture/issueRequest"
        return httpx.Response(200, json={
            "issuanceKey": "fixture", "status": status, "approvalDueDate": None,
            "failure": {"stage": "ISSUANCE", "code": "opaque-nts-code", "message": "fixture"}
            if status is ReverseStatus.FAILED else None,
        })
    with client(handle) as bolta:
        assert bolta.reverse_status("fixture")["status"] == status


def test_reverse_request_approval_link_cancellation_and_completed_retrieval():
    responses = {
        ("POST", "/v1/taxInvoices/issueRequest"): {"issuanceKey": "fixture"},
        ("GET", "/v1/taxInvoices/fixture/issueRequest/grant"): {"url": "https://example.invalid/fixture"},
        ("PUT", "/v1/taxInvoices/fixture/issueRequest/cancel"): {"issuanceKey": "fixture"},
        ("GET", "/v1/taxInvoices/fixture"): {"issuanceKey": "fixture", "ntsTransactionId": "simulated"},
    }
    def handle(request):
        if request.method == "PUT":
            assert request.content == b""
        return httpx.Response(200, json=responses.pop((request.method, request.url.path)))
    with client(handle) as bolta:
        assert bolta.request_reverse({}).issuance_key == "fixture"
        assert bolta.reverse_approval_url("fixture") == "https://example.invalid/fixture"
        assert bolta.cancel_reverse("fixture").issuance_key == "fixture"
        assert bolta.retrieve("fixture")["ntsTransactionId"] == "simulated"
    assert not responses


def test_environment_config_requires_sandbox(monkeypatch):
    monkeypatch.delenv("BOLTA_TEST_API_KEY", raising=False)
    transport = httpx.MockTransport(lambda _: pytest.fail("unexpected outbound request"))
    with pytest.raises(ValueError, match="sandbox"):
        BoltaClient.from_env(transport=transport)
    monkeypatch.setenv("BOLTA_TEST_API_KEY", "wrong-environment-fixture")
    with pytest.raises(ValueError, match="sandbox"):
        BoltaClient.from_env(transport=transport)
