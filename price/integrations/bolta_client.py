"""Bolta sandbox contract adapter with an explicitly supplied transport."""

import math
import os
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import quote

import httpx

BASE_URL = "https://xapi.bolta.io"
INVOICES = "/v1/taxInvoices"


class BoltaError(RuntimeError):
    """Safe diagnostic. Provider bodies, URLs and credentials are omitted."""

    def __init__(self, reason: str, *, status: int | None = None):
        self.reason = reason
        self.status = status
        super().__init__(reason if status is None else f"{reason} (HTTP {status})")


class Amendment(StrEnum):
    TERMINATION = "termination"
    CHANGE_SUPPLY_COST = "changeSupplyCost"
    DOUBLE_ISSUANCE = "doubleIssuance"
    RETURN = "return"
    CORRECTION = "misspell"


class ReverseStatus(StrEnum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    ISSUED = "ISSUED"
    REJECTED = "REJECTED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"


@dataclass(frozen=True, repr=False)
class Acceptance:
    issuance_key: str
    cancel_issuance_key: str | None = None
    recovered_by_reference: bool = False


def _string(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise BoltaError("invalid_response")
    return value


def _invoice_path(issuance_key: str) -> str:
    if not issuance_key.strip() or issuance_key in {".", ".."}:
        raise ValueError("Invalid Bolta issuance key")
    return f"{INVOICES}/{quote(issuance_key, safe='')}"


def _reference(value: str) -> str:
    if not 1 <= len(value) <= 255 or not value.strip() or any(
        ord(character) < 32 or ord(character) > 126 for character in value
    ):
        raise ValueError("Bolta reference must be 1–255 printable ASCII characters and nonblank")
    return value


class BoltaClient:
    """Use one instance per sandbox credential. The caller owns operation references."""

    def __init__(self, api_key: str, *, transport: httpx.BaseTransport, timeout: float = 10):
        if (
            not api_key.startswith("test_")
            or len(api_key) <= 5
            or any(not 33 <= ord(character) <= 126 or character == ":" for character in api_key)
        ):
            raise ValueError("A sandbox Bolta credential is required")
        if not isinstance(transport, httpx.BaseTransport):
            raise TypeError("An explicit Bolta transport is required")
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Bolta timeout must be positive and finite")
        self._http = httpx.Client(
            base_url=BASE_URL, auth=(api_key, ""), transport=transport,
            timeout=timeout, follow_redirects=False, trust_env=False,
        )

    @classmethod
    def from_env(cls, *, transport: httpx.BaseTransport, timeout: float = 10) -> "BoltaClient":
        return cls(os.environ.get("BOLTA_TEST_API_KEY", ""), transport=transport, timeout=timeout)

    def __enter__(self) -> "BoltaClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def _request(
        self, method: str, path: str, *, payload: dict[str, Any] | None = None,
        reference: str | None = None, params: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        try:
            response = self._http.request(
                method, path, json=payload, params=params,
                headers={"Bolta-Client-Reference-Id": _reference(reference)}
                if reference is not None else None,
            )
        except httpx.TimeoutException:
            reason = "timeout"
        except httpx.RequestError:
            reason = "transport_error"
        else:
            return self._read_response(response)
        raise BoltaError(reason)

    @staticmethod
    def _read_response(response: httpx.Response) -> dict[str, Any]:
        try:
            data = response.json()
        except ValueError:
            data = None
        if response.status_code != 200:
            reason = "http_error"
            if response.status_code == 400 and isinstance(data, dict):
                if data.get("code") == "INVALID_REQUEST":
                    reason = "invalid_request"
            raise BoltaError(reason, status=response.status_code)
        if not isinstance(data, dict):
            raise BoltaError("invalid_response")
        return data

    def lookup_reference(self, reference: str) -> dict[str, Any]:
        data = self._request(
            "GET", f"{INVOICES}/issue/status", params={"clientReferenceId": _reference(reference)}
        )
        if data.get("clientReferenceId") != reference or not isinstance(data.get("message"), str):
            raise BoltaError("invalid_response")
        _string(data, "issuanceKey")
        return data

    def _submit(
        self, path: str, payload: dict[str, Any] | None, reference: str | None,
        *, correction: bool = False,
    ) -> Acceptance:
        try:
            data = self._request("POST", path, payload=payload, reference=reference)
            return Acceptance(
                _string(data, "issuanceKey"),
                _string(data, "cancelIssuanceKey") if correction else None,
            )
        except BoltaError as error:
            ambiguous = error.reason in {"timeout", "transport_error", "invalid_response"}
            ambiguous = ambiguous or (error.status is not None and error.status >= 500)
            if reference is None or not (ambiguous or error.reason == "invalid_request"):
                raise
            original_error = error
        try:
            recovered = self.lookup_reference(reference)
        except BoltaError:
            recovered = None
        if recovered is None:
            raise original_error
        return Acceptance(_string(recovered, "issuanceKey"), recovered_by_reference=True)

    def issue(self, payload: dict[str, Any], *, reference: str | None = None) -> Acceptance:
        return self._submit(f"{INVOICES}/issue", payload, reference)

    def retrieve(self, issuance_key: str) -> dict[str, Any]:
        data = self._request("GET", _invoice_path(issuance_key))
        if data.get("issuanceKey") != issuance_key:
            raise BoltaError("invalid_response")
        _string(data, "ntsTransactionId")
        return data

    def amend(
        self, issuance_key: str, reason: Amendment, payload: dict[str, Any] | None = None,
        *, reference: str | None = None,
    ) -> Acceptance:
        reason = Amendment(reason)
        if (reason is Amendment.DOUBLE_ISSUANCE) != (payload is None):
            raise ValueError("Only double issuance uses a bodyless amendment request")
        return self._submit(
            f"{_invoice_path(issuance_key)}/amend/{reason.value}", payload, reference,
            correction=reason is Amendment.CORRECTION,
        )

    def request_reverse(
        self, payload: dict[str, Any], *, reference: str | None = None,
    ) -> Acceptance:
        return self._submit(f"{INVOICES}/issueRequest", payload, reference)

    def reverse_status(self, issuance_key: str) -> dict[str, Any]:
        data = self._request("GET", f"{_invoice_path(issuance_key)}/issueRequest")
        if (
            data.get("issuanceKey") != issuance_key
            or data.get("status") not in list(ReverseStatus)
            or "approvalDueDate" not in data
            or data["approvalDueDate"] is not None and not isinstance(data["approvalDueDate"], str)
            or "failure" not in data
        ):
            raise BoltaError("invalid_response")
        failure = data["failure"]
        if data["status"] == ReverseStatus.FAILED:
            if not isinstance(failure, dict) or failure.get("stage") not in ("SUBMISSION", "ISSUANCE"):
                raise BoltaError("invalid_response")
            _string(failure, "code")
            _string(failure, "message")
        elif failure is not None:
            raise BoltaError("invalid_response")
        return data

    def reverse_approval_url(self, issuance_key: str) -> str:
        data = self._request("GET", f"{_invoice_path(issuance_key)}/issueRequest/grant")
        return _string(data, "url")

    def cancel_reverse(self, issuance_key: str) -> Acceptance:
        data = self._request("PUT", f"{_invoice_path(issuance_key)}/issueRequest/cancel")
        if data.get("issuanceKey") != issuance_key:
            raise BoltaError("invalid_response")
        return Acceptance(issuance_key)
