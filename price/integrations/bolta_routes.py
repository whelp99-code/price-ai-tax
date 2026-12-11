"""FastAPI registration seam for Bolta webhook ingress."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from fastapi import FastAPI, Request
from fastapi.responses import Response

from .bolta_pipeline_webhook import (
    BoltaWebhookEvent,
    BoltaWebhookVerificationError,
    BoltaWebhookVerifier,
)


MAX_WEBHOOK_BYTES = 64 * 1024


class BoltaWebhookReceiver(Protocol):
    def receive_event(self, event_id: str, event: BoltaWebhookEvent) -> None: ...


@dataclass(frozen=True, slots=True)
class BoltaWebhookIngress:
    verifier: BoltaWebhookVerifier
    receiver: BoltaWebhookReceiver

    async def receive(self, request: Request) -> Response:
        raw_body = await request.body()
        if len(raw_body) > MAX_WEBHOOK_BYTES:
            return Response(status_code=413)
        try:
            event = self.verifier.verify(raw_body, request.headers)
        except BoltaWebhookVerificationError:
            return Response(status_code=400)
        event_id = request.headers["webhook-id"]
        self.receiver.receive_event(event_id, event)
        return Response(status_code=204)


def register_bolta_webhook_routes(
    app: FastAPI,
    ingress: BoltaWebhookIngress,
    path: str = "/webhooks/bolta",
) -> None:
    app.add_api_route(
        path,
        ingress.receive,
        methods=["POST"],
        status_code=204,
        name="bolta-webhook",
    )
