"""Typed values and errors shared by the Bolta integration."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Final, TypeAlias

import httpx
from pydantic import BaseModel, ConfigDict, Field


BOLTA_API_URL: Final = "https://xapi.bolta.io"
CLIENT_REFERENCE_HEADER: Final = "Bolta-Client-Reference-Id"
JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)
JsonObject: TypeAlias = Mapping[str, JsonValue]


class BoltaEnvironment(StrEnum):
    TEST = "test"


class BoltaCredentialError(ValueError):
    def __init__(self, environment: BoltaEnvironment) -> None:
        self.environment = environment
        super().__init__(
            f"Bolta {environment.value} keys must start with {environment.value}_"
        )


class BoltaConfigurationError(RuntimeError):
    def __init__(self, variable: str) -> None:
        self.variable = variable
        super().__init__(f"Required environment variable is not set: {variable}")


class BoltaTransportError(RuntimeError):
    def __init__(self, operation: str) -> None:
        self.operation = operation
        super().__init__(f"Bolta transport failed during {operation}")


class BoltaProtocolError(RuntimeError):
    def __init__(self, operation: str) -> None:
        self.operation = operation
        super().__init__(f"Bolta returned an invalid response during {operation}")


class BoltaReferenceError(ValueError):
    def __init__(self) -> None:
        super().__init__("Bolta client reference must contain 1 to 255 nonblank characters")


class BoltaApiError(RuntimeError):
    def __init__(
        self,
        status_code: int,
        *,
        code: str | None,
        message: str | None,
        trace_id: str | None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.trace_id = trace_id
        super().__init__(f"Bolta API returned HTTP {status_code} ({code or 'no-code'})")


@dataclass(frozen=True, slots=True, repr=False)
class BoltaCredentials:
    environment: BoltaEnvironment
    api_key: str

    def __post_init__(self) -> None:
        if self.environment is not BoltaEnvironment.TEST or not self.api_key.startswith("test_"):
            raise BoltaCredentialError(self.environment)

    def __repr__(self) -> str:
        return (
            "BoltaCredentials("
            f"environment={self.environment!r}, api_key='<redacted>')"
        )

    @classmethod
    def from_environment(cls, environment: BoltaEnvironment) -> BoltaCredentials:
        variable = "BOLTA_TEST_API_KEY"
        value = os.getenv(variable)
        if not value:
            raise BoltaConfigurationError(variable)
        return cls(environment, value)


@dataclass(frozen=True, slots=True)
class BoltaClientOptions:
    base_url: str = BOLTA_API_URL
    timeout: httpx.Timeout = field(
        default_factory=lambda: httpx.Timeout(10.0, connect=5.0)
    )


class ResponseModel(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True)


class IssuanceResponse(ResponseModel):
    issuance_key: str = Field(alias="issuanceKey", min_length=1)


class ClientReferenceStatus(IssuanceResponse):
    client_reference_id: str = Field(alias="clientReferenceId")
    message: str


class TaxInvoiceReceipt(IssuanceResponse):
    nts_transaction_id: str = Field(alias="ntsTransactionId", min_length=1)
    issued_at: str = Field(alias="issuedAt")


class BusinessRegistrationState(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    CLOSED = "CLOSED"
    NOT_REGISTERED = "NOT_REGISTERED"
    UNKNOWN = "UNKNOWN"


class BusinessRegistration(ResponseModel):
    status: BusinessRegistrationState
    closed_on: str | None = Field(alias="closedOn")


class BusinessTaxation(ResponseModel):
    type: str
    changed_on: str | None = Field(alias="changedOn")


class BusinessRegistrationStatus(ResponseModel):
    business_registration_number: str = Field(alias="businessRegistrationNumber")
    registration: BusinessRegistration
    taxation: BusinessTaxation | None


class BulkBusinessRegistrationItem(ResponseModel):
    business_registration_number: str = Field(alias="businessRegistrationNumber")
    status: BusinessRegistrationStatus | None


class BulkBusinessRegistrationStatus(ResponseModel):
    results: tuple[BulkBusinessRegistrationItem, ...]


class CorrectionResponse(ResponseModel):
    issuance_key: str = Field(alias="issuanceKey", min_length=1)
    cancel_issuance_key: str = Field(alias="cancelIssuanceKey", min_length=1)


class ErrorResponse(ResponseModel):
    code: str
    message: str
    trace_id: str = Field(alias="traceId")


class ReverseFailureStage(StrEnum):
    SUBMISSION = "SUBMISSION"
    ISSUANCE = "ISSUANCE"


class ReverseFailure(ResponseModel):
    stage: ReverseFailureStage
    code: str
    message: str


class ReverseStatus(StrEnum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    ISSUED = "ISSUED"
    REJECTED = "REJECTED"
    CANCELED = "CANCELED"
    EXPIRED = "EXPIRED"
    FAILED = "FAILED"


class ReverseIssueStatus(ResponseModel):
    issuance_key: str = Field(alias="issuanceKey", min_length=1)
    status: ReverseStatus
    approval_due_date: str | None = Field(alias="approvalDueDate")
    failure: ReverseFailure | None


class ReverseApprovalUrl(ResponseModel):
    url: str


@dataclass(frozen=True, slots=True)
class IssuanceResult:
    issuance_key: str
    recovered_by_reference: bool = False
    status_message: str | None = None


@dataclass(frozen=True, slots=True)
class CorrectionIssuanceKeys:
    corrected_issuance_key: str
    cancellation_issuance_key: str
