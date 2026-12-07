import base64
import hmac

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from price.integrations.bolta_webhook import WebhookVerifier, create_bolta_router

KEY = b"synthetic webhook fixture"
OLD_KEY = b"synthetic previous webhook fixture"
NOW = 1_800_000_000
BODY = (
    b'{ "eventType": "TAX_INVOICE_ISSUANCE_SUCCESS",\n'
    b'"data": {"issuanceKey":"fixture", "taxInvoiceUrl":"https://example.invalid/fixture"} }'
)


def headers(*, key=KEY, body=BODY, timestamp=NOW, event_id="evt-fixture"):
    signature = hmac.digest(key, f"{event_id}.{timestamp}.".encode() + body, "sha256")
    return {
        "webhook-id": event_id,
        "webhook-timestamp": str(timestamp),
        "webhook-signature": "v1," + base64.b64encode(signature).decode(),
    }


def secret(key):
    return "whsec_" + base64.b64encode(key).decode()


class SyntheticInbox:
    def __init__(self):
        self.events = {}
        self.insertions = 0
        self.unavailable = False

    async def accept(self, event):
        if self.unavailable:
            raise RuntimeError("synthetic transient failure")
        if event.event_id not in self.events:
            self.events[event.event_id] = event
            self.insertions += 1


@pytest.fixture
def receiver():
    app = FastAPI()
    inbox = SyntheticInbox()
    verifier = WebhookVerifier([secret(KEY), secret(OLD_KEY)], clock=lambda: NOW)
    app.include_router(create_bolta_router(verifier, inbox))
    with TestClient(app, raise_server_exceptions=False) as http:
        yield http, inbox


PATH = "/integrations/bolta/webhook"


def test_valid_rotated_signature_and_id_dedup(receiver):
    http, inbox = receiver
    signed = headers(key=OLD_KEY)
    signed["webhook-signature"] = "v1,invalid v2,AAAA " + signed["webhook-signature"]
    assert http.post(PATH, content=BODY, headers=signed).status_code == 204
    assert http.post(PATH, content=BODY, headers=headers(timestamp=NOW + 1)).status_code == 204
    assert inbox.insertions == 1
    assert inbox.events["evt-fixture"].issuance_key == "fixture"


@pytest.mark.parametrize(("body", "signed"), [
    (BODY.replace(b"\n", b" "), headers()),
    (BODY, headers(key=b"wrong synthetic key")),
    (BODY, headers(timestamp=NOW - 301)),
    (BODY, headers(timestamp=NOW + 301)),
    (b"not json", headers(body=b"not json")),
    (BODY, {}),
])
def test_invalid_webhook_is_never_forwarded(receiver, body, signed):
    http, inbox = receiver
    assert http.post(PATH, content=body, headers=signed).status_code == 400
    assert not inbox.events


def test_failed_persistence_can_retry_with_same_id(receiver):
    http, inbox = receiver
    inbox.unavailable = True
    assert http.post(PATH, content=BODY, headers=headers()).status_code == 500
    inbox.unavailable = False
    assert http.post(PATH, content=BODY, headers=headers(timestamp=NOW + 1)).status_code == 204
    assert inbox.insertions == 1


def test_failure_event_keeps_open_ended_nts_code(receiver):
    http, inbox = receiver
    body = (
        b'{"eventType":"TAX_INVOICE_ISSUANCE_FAILURE","data":'
        b'{"issuanceKey":"fixture","cause":{"code":"synthetic-nts","message":"fixture"}}}'
    )
    assert http.post(PATH, content=body, headers=headers(body=body)).status_code == 204
    assert inbox.events["evt-fixture"].data["cause"]["code"] == "synthetic-nts"
