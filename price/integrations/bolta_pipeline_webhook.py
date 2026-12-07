"""Standard Webhooks verification for Bolta tax-invoice events."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import time
from collections.abc import Callable, Mapping
from enum import StrEnum
from typing import Final, Literal, TypeAlias

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .bolta_models import BoltaEnvironment


SIGNATURE_TOLERANCE_SECONDS: Final = 300


class BoltaWebhookVerificationError(RuntimeError):
    pass


class BoltaWebhookEventType(StrEnum):
    SUCCESS = "TAX_INVOICE_ISSUANCE_SUCCESS"
    FAILURE = "TAX_INVOICE_ISSUANCE_FAILURE"


class _WebhookModel(BaseModel):
    model_config = ConfigDict(frozen=True, populate_by_name=True)


class TaxInvoiceSuccessData(_WebhookModel):
    issuance_key: str = Field(alias="issuanceKey")
    tax_invoice_url: str = Field(alias="taxInvoiceUrl")


class TaxInvoiceFailureCause(_WebhookModel):
    code: str
    message: str


class TaxInvoiceFailureData(_WebhookModel):
    issuance_key: str = Field(alias="issuanceKey")
    cause: TaxInvoiceFailureCause


class TaxInvoiceSuccessEvent(_WebhookModel):
    event_type: Literal["TAX_INVOICE_ISSUANCE_SUCCESS"] = Field(alias="eventType")
    data: TaxInvoiceSuccessData

    @property
    def issuance_key(self) -> str:
        return self.data.issuance_key


class TaxInvoiceFailureEvent(_WebhookModel):
    event_type: Literal["TAX_INVOICE_ISSUANCE_FAILURE"] = Field(alias="eventType")
    data: TaxInvoiceFailureData

    @property
    def issuance_key(self) -> str:
        return self.data.issuance_key


BoltaWebhookEvent: TypeAlias = TaxInvoiceSuccessEvent | TaxInvoiceFailureEvent


class BoltaWebhookVerifier:
    def __init__(
        self,
        secret: str,
        clock: Callable[[], float] = time.time,
        tolerance_seconds: int = SIGNATURE_TOLERANCE_SECONDS,
    ) -> None:
        if not secret.startswith("whsec_"):
            raise BoltaWebhookVerificationError("Bolta webhook secret must start with whsec_")
        try:
            key = base64.b64decode(secret.removeprefix("whsec_"), validate=True)
        except (binascii.Error, ValueError) as error:
            raise BoltaWebhookVerificationError("Bolta webhook secret is not valid Base64") from error
        if not key:
            raise BoltaWebhookVerificationError("Bolta webhook secret is empty")
        self._key = key
        self._clock = clock
        self._tolerance_seconds = tolerance_seconds

    @classmethod
    def from_environment(
        cls,
        environment: BoltaEnvironment,
        clock: Callable[[], float] = time.time,
    ) -> BoltaWebhookVerifier:
        if environment is not BoltaEnvironment.TEST:
            raise BoltaWebhookVerificationError("Only the Bolta test webhook is supported")
        variable = "BOLTA_TEST_WEBHOOK_SECRET"
        secret = os.getenv(variable)
        if not secret:
            raise BoltaWebhookVerificationError(
                f"Required environment variable is not set: {variable}"
            )
        return cls(secret, clock)

    def verify(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
    ) -> BoltaWebhookEvent:
        normalized = {name.lower(): value for name, value in headers.items()}
        event_id = normalized.get("webhook-id", "")
        timestamp_text = normalized.get("webhook-timestamp", "")
        signature_header = normalized.get("webhook-signature", "")
        if not event_id or not timestamp_text or not signature_header:
            raise BoltaWebhookVerificationError("Required webhook headers are missing")
        try:
            timestamp = int(timestamp_text)
        except ValueError as error:
            raise BoltaWebhookVerificationError("Webhook timestamp is invalid") from error
        if abs(self._clock() - timestamp) > self._tolerance_seconds:
            raise BoltaWebhookVerificationError("Webhook timestamp is outside tolerance")
        signed = (
            event_id.encode()
            + b"."
            + timestamp_text.encode()
            + b"."
            + raw_body
        )
        expected = hmac.new(self._key, signed, hashlib.sha256).digest()
        if not self._has_valid_signature(signature_header, expected):
            raise BoltaWebhookVerificationError("Webhook signature is invalid")
        return self._parse_event(raw_body)

    @staticmethod
    def _parse_event(raw_body: bytes) -> BoltaWebhookEvent:
        try:
            payload = json.loads(raw_body)
            event_type = BoltaWebhookEventType(payload["eventType"])
            match event_type:
                case BoltaWebhookEventType.SUCCESS:
                    return TaxInvoiceSuccessEvent.model_validate(payload)
                case BoltaWebhookEventType.FAILURE:
                    return TaxInvoiceFailureEvent.model_validate(payload)
                case unreachable:
                    assert_never(unreachable)
        except (
            json.JSONDecodeError,
            KeyError,
            TypeError,
            UnicodeDecodeError,
            ValueError,
            ValidationError,
        ) as error:
            raise BoltaWebhookVerificationError("Webhook payload is invalid") from error

    @staticmethod
    def _has_valid_signature(header: str, expected: bytes) -> bool:
        for candidate in header.split():
            version, separator, encoded = candidate.partition(",")
            if version != "v1" or separator != ",":
                continue
            try:
                actual = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError):
                continue
            if hmac.compare_digest(actual, expected):
                return True
        return False
