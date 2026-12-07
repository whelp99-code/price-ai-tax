"""Verify exact Bolta webhook bytes before dispatching a validated event."""

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol

from fastapi import APIRouter, Request, Response


class InvalidWebhook(ValueError):
    pass


@dataclass(frozen=True, repr=False)
class BoltaEvent:
    event_id: str
    event_type: str
    issuance_key: str
    data: dict


class EventInbox(Protocol):
    async def accept(self, event: BoltaEvent) -> None:
        """Atomically store or enqueue by event_id within this credential scope.

        A committed duplicate succeeds without enqueueing again. Raise on
        transient failure so the sender retries. Keep records for manual replay.
        """
        ...


class WebhookVerifier:
    def __init__(self, secrets: Sequence[str], *, clock: Callable[[], float] = time.time):
        if not secrets or isinstance(secrets, str):
            raise ValueError("At least one Bolta signing secret is required")
        self._keys = tuple(self._decode_secret(secret) for secret in secrets)
        self._clock = clock

    @classmethod
    def from_env(cls) -> "WebhookVerifier":
        return cls([os.environ.get("BOLTA_TEST_WEBHOOK_SECRET", "")])

    @staticmethod
    def _decode_secret(secret: str) -> bytes:
        if secret.startswith("whsec_"):
            try:
                decoded = base64.b64decode(secret[6:], validate=True)
                if decoded:
                    return decoded
            except (ValueError, binascii.Error):
                pass
        raise ValueError("Invalid Bolta signing secret")

    def verify(self, body: bytes, event_id: str, timestamp: str, signatures: str) -> BoltaEvent:
        if not re.fullmatch(r"[!-~]+", event_id) or not re.fullmatch(r"[0-9]{1,20}", timestamp):
            raise InvalidWebhook("Invalid webhook headers")
        if abs(self._clock() - int(timestamp)) > 300:
            raise InvalidWebhook("Webhook timestamp outside tolerance")
        signed = event_id.encode() + b"." + timestamp.encode() + b"." + body
        expected = [hmac.digest(key, signed, hashlib.sha256) for key in self._keys]
        for token in signatures.split():
            version, _, encoded = token.partition(",")
            if version != "v1":
                continue
            try:
                signature = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error):
                continue
            if any(hmac.compare_digest(candidate, signature) for candidate in expected):
                return self._parse(body, event_id)
        raise InvalidWebhook("Invalid webhook signature")

    @staticmethod
    def _parse(body: bytes, event_id: str) -> BoltaEvent:
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError):
            raise InvalidWebhook("Invalid webhook JSON") from None
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise InvalidWebhook("Invalid webhook payload")
        event_type = payload.get("eventType")
        data = payload["data"]
        issuance_key = data.get("issuanceKey")
        if not isinstance(issuance_key, str) or not issuance_key.strip():
            raise InvalidWebhook("Missing issuance key")
        if event_type == "TAX_INVOICE_ISSUANCE_SUCCESS":
            if not isinstance(data.get("taxInvoiceUrl"), str) or not data["taxInvoiceUrl"]:
                raise InvalidWebhook("Missing invoice URL")
        elif event_type == "TAX_INVOICE_ISSUANCE_FAILURE":
            cause = data.get("cause")
            if not isinstance(cause, dict) or not all(
                isinstance(cause.get(key), str) for key in ("code", "message")
            ):
                raise InvalidWebhook("Invalid issuance failure")
        else:
            raise InvalidWebhook("Unsupported webhook event type")
        return BoltaEvent(event_id, event_type, issuance_key, data)


def create_bolta_router(verifier: WebhookVerifier, inbox: EventInbox) -> APIRouter:
    """Return an unmounted router for an explicitly configured sandbox inbox."""
    router = APIRouter()

    @router.post("/integrations/bolta/webhook", status_code=204)
    async def receive(request: Request) -> Response:
        event_ids = request.headers.getlist("webhook-id")
        timestamps = request.headers.getlist("webhook-timestamp")
        if len(event_ids) != 1 or len(timestamps) != 1:
            return Response(status_code=400)
        try:
            event = verifier.verify(
                await request.body(), event_ids[0], timestamps[0],
                " ".join(request.headers.getlist("webhook-signature")),
            )
        except InvalidWebhook:
            return Response(status_code=400)
        await inbox.accept(event)
        return Response(status_code=204)

    return router
