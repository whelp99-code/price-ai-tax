from __future__ import annotations

import base64
import hashlib
import hmac
import json
from dataclasses import dataclass, field

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from price.integrations.bolta_pipeline_webhook import (
    BoltaWebhookEvent,
    BoltaWebhookVerificationError,
    BoltaWebhookVerifier,
)
from price.integrations.bolta_routes import (
    BoltaWebhookIngress,
    register_bolta_webhook_routes,
)


SECRET = "whsec_" + base64.b64encode(b"synthetic-webhook-secret").decode()
NOW = 1_800_000_000


def sign(body: bytes, event_id: str = "evt_001", timestamp: int = NOW) -> str:
    key = base64.b64decode(SECRET.removeprefix("whsec_"))
    message = event_id.encode() + b"." + str(timestamp).encode() + b"." + body
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def headers(
    body: bytes,
    *,
    event_id: str = "evt_001",
    timestamp: int = NOW,
    signature: str | None = None,
) -> dict[str, str]:
    return {
        "webhook-id": event_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": signature or sign(body, event_id, timestamp),
    }


def success_body() -> bytes:
    return (
        b'{\n  "eventType": "TAX_INVOICE_ISSUANCE_SUCCESS",'
        b'\n  "data": {"issuanceKey": "issue-key", '
        b'"taxInvoiceUrl": "https://invoice.example.test/"}\n}'
    )


def test_verifier_accepts_the_exact_raw_body_bytes() -> None:
    body = success_body()
    verifier = BoltaWebhookVerifier(SECRET, clock=lambda: NOW)

    event = verifier.verify(body, headers(body))

    assert event.event_type == "TAX_INVOICE_ISSUANCE_SUCCESS"
    assert event.issuance_key == "issue-key"


def test_verifier_rejects_reserialized_or_modified_body_bytes() -> None:
    body = success_body()
    reserialized = json.dumps(json.loads(body), separators=(",", ":")).encode()
    verifier = BoltaWebhookVerifier(SECRET, clock=lambda: NOW)

    with pytest.raises(BoltaWebhookVerificationError):
        verifier.verify(reserialized, headers(body))


@pytest.mark.parametrize("timestamp", [NOW - 301, NOW + 301])
def test_verifier_rejects_stale_and_future_signatures(timestamp: int) -> None:
    body = success_body()
    verifier = BoltaWebhookVerifier(SECRET, clock=lambda: NOW)

    with pytest.raises(BoltaWebhookVerificationError):
        verifier.verify(body, headers(body, timestamp=timestamp))


def test_verifier_accepts_any_one_valid_v1_signature() -> None:
    body = success_body()
    signature = "v1," + base64.b64encode(b"bad-signature").decode()
    signature += " " + sign(body)
    verifier = BoltaWebhookVerifier(SECRET, clock=lambda: NOW)

    event = verifier.verify(body, headers(body, signature=signature))

    assert event.issuance_key == "issue-key"


@dataclass(slots=True)  # noqa: MUTABLE_OK
class Receiver:
    """Mutable fake that owns durable-style duplicate suppression."""

    seen: set[str] = field(default_factory=set)
    claims: list[tuple[str, str, str]] = field(default_factory=list)
    events: list[tuple[str, BoltaWebhookEvent]] = field(default_factory=list)

    def receive_event(self, event_id: str, event: BoltaWebhookEvent) -> None:
        self.claims.append((event_id, event.event_type, event.issuance_key))
        if event_id in self.seen:
            return
        self.seen.add(event_id)
        self.events.append((event_id, event))


def test_ingress_returns_204_and_deduplicates_by_webhook_id() -> None:
    body = success_body()
    receiver = Receiver()
    app = FastAPI()
    register_bolta_webhook_routes(
        app,
        BoltaWebhookIngress(
            BoltaWebhookVerifier(SECRET, clock=lambda: NOW),
            receiver,
        ),
    )

    with TestClient(app) as client:
        first = client.post("/webhooks/bolta", content=body, headers=headers(body))
        duplicate = client.post("/webhooks/bolta", content=body, headers=headers(body))

    assert first.status_code == 204
    assert duplicate.status_code == 204
    assert len(receiver.events) == 1
    assert receiver.claims == [
        ("evt_001", "TAX_INVOICE_ISSUANCE_SUCCESS", "issue-key"),
        ("evt_001", "TAX_INVOICE_ISSUANCE_SUCCESS", "issue-key"),
    ]


def test_ingress_rejects_bad_signature_before_dedup_or_processing() -> None:
    body = success_body()
    receiver = Receiver()
    app = FastAPI()
    register_bolta_webhook_routes(
        app,
        BoltaWebhookIngress(
            BoltaWebhookVerifier(SECRET, clock=lambda: NOW),
            receiver,
        ),
    )

    with TestClient(app) as client:
        response = client.post(
            "/webhooks/bolta",
            content=body,
            headers=headers(body, signature="v1,AAAA"),
        )

    assert response.status_code == 400
    assert receiver.claims == []
    assert receiver.events == []
