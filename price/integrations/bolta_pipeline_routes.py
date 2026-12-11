"""Authenticated app routes for the durable test-only Bolta pipeline."""

from __future__ import annotations

from dataclasses import dataclass
from fastapi import Depends, FastAPI

from .bolta_pipeline_client import BoltaClient
from .bolta_models import BoltaEnvironment
from .bolta_pipeline import BoltaPipeline, DurableBoltaWebhook
from .bolta_pipeline_models import CRMInvoiceIntent
from .bolta_routes import BoltaWebhookIngress, register_bolta_webhook_routes
from .bolta_store import BoltaStore
from .bolta_pipeline_webhook import BoltaWebhookVerifier
from ..auth import Actor
from ..service import Service


class BoltaLiveRuntimeBlocked(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class BoltaRuntime:
    client: BoltaClient
    webhook_verifier: BoltaWebhookVerifier
    unattended_enabled: bool = False

    def __post_init__(self) -> None:
        if self.client.environment is not BoltaEnvironment.TEST:
            raise BoltaLiveRuntimeBlocked("Price only mounts the Bolta test runtime")


def register_bolta_pipeline_routes(
    app: FastAPI,
    service: Service,
    actor_dependency,
    runtime: BoltaRuntime | None,
) -> None:
    store = BoltaStore(service)
    pipeline = BoltaPipeline(
        store,
        runtime.client if runtime else None,
        unattended_enabled=runtime.unattended_enabled if runtime else False,
    )
    app.state.bolta_store = store
    app.state.bolta_pipeline = pipeline
    prefix = "/api/companies/{company}/bolta"

    @app.post(prefix + "/intents", status_code=201)
    def create_intent(
        company: str,
        data: CRMInvoiceIntent,
        actor: Actor = Depends(actor_dependency),
    ):
        return store.create(actor, company, data)

    @app.get(prefix + "/intents")
    def list_intents(
        company: str,
        actor: Actor = Depends(actor_dependency),
    ):
        return {"intents": store.list(actor, company)}

    @app.get(prefix + "/notices")
    def list_notices(
        company: str,
        actor: Actor = Depends(actor_dependency),
    ):
        return {"notices": store.notices(actor, company)}

    @app.post(prefix + "/unattended/run")
    def run_unattended(
        company: str,
        actor: Actor = Depends(actor_dependency),
    ):
        with service.db.connect() as connection:
            service.auth.guard(connection, actor, company, ("owner",))
        return pipeline.run_unattended_once(company)

    @app.post(prefix + "/poller/run")
    def run_poller(
        company: str,
        actor: Actor = Depends(actor_dependency),
    ):
        with service.db.connect() as connection:
            service.auth.guard(connection, actor, company, ("owner",))
        return pipeline.poll_once(company)

    if runtime is not None:
        register_bolta_webhook_routes(
            app,
            BoltaWebhookIngress(
                runtime.webhook_verifier,
                DurableBoltaWebhook(store, BoltaEnvironment.TEST),
            ),
            path="/webhooks/bolta/test",
        )
