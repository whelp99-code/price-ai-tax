"""Typed request and state values for the durable Bolta pipeline."""

from __future__ import annotations

from enum import StrEnum
from typing import ClassVar, Literal, assert_never

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class BoltaOperation(StrEnum):
    REGULAR = "regular"
    TERMINATION = "termination"
    CHANGE_SUPPLY_COST = "change_supply_cost"
    DOUBLE_ISSUANCE = "double_issuance"
    RETURN_GOODS = "return_goods"
    CORRECTION = "correction"
    REVERSE = "reverse"


class BusinessStatus(StrEnum):
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    CLOSED = "CLOSED"
    NONEXISTENT = "NONEXISTENT"
    UNKNOWN = "UNKNOWN"


class ClobeObservationSource(StrEnum):
    NORMALIZED_FIXTURE = "normalized_fixture"
    AUTHORIZED_MCP = "authorized_mcp"


class BoltaIntentState(StrEnum):
    HOLD = "HOLD"
    READY = "READY"
    SENDING = "SENDING"
    RECOVERING = "RECOVERING"
    ACCEPTED = "ACCEPTED"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class BoltaLegRole(StrEnum):
    PRIMARY = "primary"
    CORRECTED = "corrected"
    CANCELLATION = "cancellation"


class CRMInvoiceIntentError(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


_MONETARY_KEYS = frozenset({
    "supplyCost",
    "tax",
    "unitPrice",
    "supplyCostTotal",
    "taxTotal",
    "totalAmount",
    "cash",
    "check",
    "credit",
    "note",
})
_ITEM_REQUIRED_OPERATIONS = frozenset({
    BoltaOperation.REGULAR,
    BoltaOperation.REVERSE,
    BoltaOperation.CORRECTION,
    BoltaOperation.CHANGE_SUPPLY_COST,
    BoltaOperation.RETURN_GOODS,
})


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class CRMInvoiceIntent(BaseModel):
    """A CRM-originated request whose identifiers are persisted before I/O."""

    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True, extra="forbid")

    environment: Literal["test"] = "test"
    crm_workspace_id: str = Field(min_length=1, max_length=200)
    business_event_id: str = Field(min_length=1, max_length=200)
    management_id: str = Field(min_length=1, max_length=200)
    operation: BoltaOperation
    invoice: dict[str, JsonValue]
    original_issuance_key: str | None = Field(default=None, min_length=1)
    business_registration_number: str = Field(min_length=10, max_length=13)
    recipient_email: str = Field(min_length=3, max_length=100)
    recipient_email_verified: bool = False
    supply_evidence_ids: tuple[str, ...] = Field(min_length=1)
    supply_evidence_unambiguous: bool = False
    clobe_source: ClobeObservationSource
    clobe_snapshot_fresh: bool
    clobe_coverage_complete: bool
    clobe_reconciliation_complete: bool
    issuance_eligible: bool

    @model_validator(mode="after")
    def operation_contract(self) -> CRMInvoiceIntent:
        match self.operation:
            case BoltaOperation.REGULAR | BoltaOperation.REVERSE:
                if self.original_issuance_key is not None:
                    raise CRMInvoiceIntentError("REGULAR_ORIGINAL_KEY_FORBIDDEN")
            case (
                BoltaOperation.TERMINATION
                | BoltaOperation.CHANGE_SUPPLY_COST
                | BoltaOperation.DOUBLE_ISSUANCE
                | BoltaOperation.RETURN_GOODS
                | BoltaOperation.CORRECTION
            ):
                if self.original_issuance_key is None:
                    raise CRMInvoiceIntentError("AMENDMENT_ORIGINAL_KEY_REQUIRED")
            case unreachable:
                assert_never(unreachable)
        if "@" not in self.recipient_email:
            raise CRMInvoiceIntentError("RECIPIENT_EMAIL_INVALID")
        self._validate_monetary_fields()
        return self

    def _validate_monetary_fields(self) -> None:
        for key in _MONETARY_KEYS:
            if key in self.invoice and not _is_strict_int(self.invoice[key]):
                raise CRMInvoiceIntentError("MONETARY_AMOUNT_INVALID")
        items = self.invoice.get("items")
        if self.operation in _ITEM_REQUIRED_OPERATIONS:
            if not isinstance(items, list) or not items:
                raise CRMInvoiceIntentError("INVOICE_ITEMS_REQUIRED")
        elif items is None:
            return
        elif not isinstance(items, list):
            raise CRMInvoiceIntentError("INVOICE_ITEMS_INVALID")
        tax_type = self.invoice.get("taxType")
        for item in items:
            if not isinstance(item, dict):
                raise CRMInvoiceIntentError("INVOICE_ITEMS_INVALID")
            if not _is_strict_int(item.get("supplyCost")):
                raise CRMInvoiceIntentError("MONETARY_AMOUNT_INVALID")
            if "tax" in item:
                if not _is_strict_int(item["tax"]):
                    raise CRMInvoiceIntentError("MONETARY_AMOUNT_INVALID")
            elif tax_type == "TAXABLE":
                raise CRMInvoiceIntentError("MONETARY_AMOUNT_INVALID")
            for key in _MONETARY_KEYS:
                if key in item and not _is_strict_int(item[key]):
                    raise CRMInvoiceIntentError("MONETARY_AMOUNT_INVALID")


class PipelineRunResult(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(frozen=True)

    intent_id: str | None
    action: str
    state: str
