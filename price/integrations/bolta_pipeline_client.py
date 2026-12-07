# noqa: SIZE_OK — one official endpoint client preserves a single auth/error contract.
"""Synchronous Bolta API client with explicit reference recovery semantics."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError

from .bolta_models import (
    CLIENT_REFERENCE_HEADER,
    BoltaApiError,
    BoltaClientOptions,
    BoltaConfigurationError,
    BoltaCredentialError,
    BoltaCredentials,
    BoltaEnvironment,
    BoltaProtocolError,
    BoltaReferenceError,
    BoltaTransportError,
    BulkBusinessRegistrationStatus,
    BusinessRegistrationStatus,
    ClientReferenceStatus,
    CorrectionIssuanceKeys,
    CorrectionResponse,
    ErrorResponse,
    IssuanceResponse,
    IssuanceResult,
    JsonObject,
    ReverseApprovalUrl,
    ReverseIssueStatus,
    TaxInvoiceReceipt,
)


Model = TypeVar("Model", bound=BaseModel)


@dataclass(frozen=True, slots=True)
class _Request:
    method: str
    path: str
    operation: str
    payload: JsonObject | None = None
    reference: str | None = None
    params: Mapping[str, str] | None = None


class BoltaClient:
    def __init__(
        self,
        credentials: BoltaCredentials,
        options: BoltaClientOptions | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._credentials = credentials
        self._options = options or BoltaClientOptions()
        self._transport = transport

    @property
    def environment(self) -> BoltaEnvironment:
        return self._credentials.environment

    def issue_tax_invoice(
        self,
        invoice: JsonObject,
        client_reference_id: str,
    ) -> IssuanceResult:
        response = self._request(
            _Request(
                "POST",
                "/v1/taxInvoices/issue",
                "issue_tax_invoice",
                invoice,
                self._reference(client_reference_id),
            )
        )
        parsed = self._parse(response, IssuanceResponse, "issue_tax_invoice")
        return IssuanceResult(parsed.issuance_key)

    def issue_tax_invoice_with_timeout_recovery(
        self,
        invoice: JsonObject,
        client_reference_id: str,
    ) -> IssuanceResult:
        try:
            return self.issue_tax_invoice(invoice, client_reference_id)
        except BoltaTransportError:
            status = self.get_issue_by_reference(client_reference_id)
            return IssuanceResult(
                status.issuance_key,
                recovered_by_reference=True,
                status_message=status.message,
            )

    def get_issue_by_reference(
        self,
        client_reference_id: str,
    ) -> ClientReferenceStatus:
        response = self._request(
            _Request(
                "GET",
                "/v1/taxInvoices/issue/status",
                "get_issue_by_reference",
                params={"clientReferenceId": self._reference(client_reference_id)},
            )
        )
        parsed = self._parse(response, ClientReferenceStatus, "get_issue_by_reference")
        if parsed.client_reference_id != client_reference_id or not parsed.issuance_key.strip():
            raise BoltaProtocolError("get_issue_by_reference")
        return parsed

    def get_tax_invoice(self, issuance_key: str) -> TaxInvoiceReceipt:
        response = self._request(
            _Request(
                "GET",
                f'/v1/taxInvoices/{quote(issuance_key, safe="")}',
                "get_tax_invoice",
            )
        )
        parsed = self._parse(response, TaxInvoiceReceipt, "get_tax_invoice")
        if parsed.issuance_key != issuance_key or not parsed.nts_transaction_id.strip():
            raise BoltaProtocolError("get_tax_invoice")
        return parsed

    def get_business_registration_status(
        self,
        business_registration_number: str,
    ) -> BusinessRegistrationStatus:
        response = self._request(
            _Request(
                "POST",
                "/v1/businessRegistrationStatuses:check",
                "get_business_registration_status",
                {"businessRegistrationNumber": business_registration_number},
            )
        )
        parsed = self._parse(response, BusinessRegistrationStatus, "get_business_registration_status")
        if parsed.business_registration_number != business_registration_number:
            raise BoltaProtocolError("get_business_registration_status")
        return parsed

    def get_business_registration_statuses(
        self,
        business_registration_numbers: tuple[str, ...],
    ) -> BulkBusinessRegistrationStatus:
        response = self._request(
            _Request(
                "POST",
                "/v1/businessRegistrationStatuses:checkBulk",
                "get_business_registration_statuses",
                {"businessRegistrationNumbers": list(business_registration_numbers)},
            )
        )
        return self._parse(
            response,
            BulkBusinessRegistrationStatus,
            "get_business_registration_statuses",
        )

    def terminate_contract(
        self,
        original_issuance_key: str,
        termination: JsonObject,
        client_reference_id: str,
    ) -> IssuanceResult:
        return self._single_key_amendment(
            original_issuance_key,
            "termination",
            "terminate_contract",
            termination,
            client_reference_id,
        )

    def change_supply_cost(
        self,
        original_issuance_key: str,
        change: JsonObject,
        client_reference_id: str,
    ) -> IssuanceResult:
        return self._single_key_amendment(
            original_issuance_key,
            "changeSupplyCost",
            "change_supply_cost",
            change,
            client_reference_id,
        )

    def cancel_double_issuance(
        self,
        original_issuance_key: str,
        client_reference_id: str,
    ) -> IssuanceResult:
        return self._single_key_amendment(
            original_issuance_key,
            "doubleIssuance",
            "cancel_double_issuance",
            None,
            client_reference_id,
        )

    def return_goods(
        self,
        original_issuance_key: str,
        returned: JsonObject,
        client_reference_id: str,
    ) -> IssuanceResult:
        return self._single_key_amendment(
            original_issuance_key,
            "return",
            "return_goods",
            returned,
            client_reference_id,
        )

    def correct_entries(
        self,
        original_issuance_key: str,
        correction: JsonObject,
        client_reference_id: str,
    ) -> CorrectionIssuanceKeys:
        response = self._request(
            _Request(
                "POST",
                f'/v1/taxInvoices/{quote(original_issuance_key, safe="")}/amend/misspell',
                "correct_entries",
                correction,
                self._reference(client_reference_id),
            )
        )
        parsed = self._parse(response, CorrectionResponse, "correct_entries")
        return CorrectionIssuanceKeys(
            parsed.issuance_key,
            parsed.cancel_issuance_key,
        )

    def _single_key_amendment(
        self,
        original_issuance_key: str,
        reason_path: str,
        operation: str,
        amendment: JsonObject | None,
        client_reference_id: str,
    ) -> IssuanceResult:
        response = self._request(
            _Request(
                "POST",
                f'/v1/taxInvoices/{quote(original_issuance_key, safe="")}/amend/{reason_path}',
                operation,
                amendment,
                self._reference(client_reference_id),
            )
        )
        parsed = self._parse(response, IssuanceResponse, operation)
        return IssuanceResult(parsed.issuance_key)

    def request_reverse_issue(
        self,
        invoice: JsonObject,
        client_reference_id: str,
    ) -> IssuanceResult:
        response = self._request(
            _Request(
                "POST",
                "/v1/taxInvoices/issueRequest",
                "request_reverse_issue",
                invoice,
                self._reference(client_reference_id),
            )
        )
        parsed = self._parse(response, IssuanceResponse, "request_reverse_issue")
        return IssuanceResult(parsed.issuance_key)

    def get_reverse_issue_status(self, issuance_key: str) -> ReverseIssueStatus:
        response = self._request(
            _Request(
                "GET",
                f'/v1/taxInvoices/{quote(issuance_key, safe="")}/issueRequest',
                "get_reverse_issue_status",
            )
        )
        parsed = self._parse(response, ReverseIssueStatus, "get_reverse_issue_status")
        if parsed.issuance_key != issuance_key:
            raise BoltaProtocolError("get_reverse_issue_status")
        return parsed

    def get_reverse_approval_url(self, issuance_key: str) -> ReverseApprovalUrl:
        response = self._request(
            _Request(
                "GET",
                f'/v1/taxInvoices/{quote(issuance_key, safe="")}/issueRequest/grant',
                "get_reverse_approval_url",
            )
        )
        return self._parse(response, ReverseApprovalUrl, "get_reverse_approval_url")

    def cancel_reverse_issue(self, issuance_key: str) -> IssuanceResult:
        response = self._request(
            _Request(
                "PUT",
                f'/v1/taxInvoices/{quote(issuance_key, safe="")}/issueRequest/cancel',
                "cancel_reverse_issue",
            )
        )
        parsed = self._parse(response, IssuanceResponse, "cancel_reverse_issue")
        return IssuanceResult(parsed.issuance_key)

    @staticmethod
    def _reference(value: str) -> str:
        if not value.strip() or len(value) > 255:
            raise BoltaReferenceError
        return value

    def _request(self, request: _Request) -> httpx.Response:
        headers = {"Accept": "application/json"}
        if request.reference is not None:
            headers[CLIENT_REFERENCE_HEADER] = request.reference
        try:
            with httpx.Client(
                base_url=self._options.base_url,
                auth=(self._credentials.api_key, ""),
                timeout=self._options.timeout,
                follow_redirects=False,
                trust_env=False,
                transport=self._transport,
            ) as client:
                response = client.request(
                    request.method,
                    request.path,
                    json=request.payload,
                    params=request.params,
                    headers=headers,
                )
        except httpx.TransportError:
            raise BoltaTransportError(request.operation) from None
        if response.status_code != 200:
            self._raise_api_error(response)
        return response

    @staticmethod
    def _raise_api_error(response: httpx.Response) -> None:
        try:
            payload = ErrorResponse.model_validate_json(response.content)
        except ValidationError:
            payload = None
        raise BoltaApiError(
            response.status_code,
            code=payload.code if payload else None,
            message=payload.message if payload else None,
            trace_id=payload.trace_id if payload else None,
        )

    @staticmethod
    def _parse(
        response: httpx.Response,
        model: type[Model],
        operation: str,
    ) -> Model:
        try:
            return model.model_validate_json(response.content)
        except ValidationError:
            raise BoltaProtocolError(operation) from None
