"""Effect runner for the durable, test-only Bolta outbox."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import assert_never

from ..db import DomainError
from .bolta_pipeline_client import BoltaClient
from .bolta_models import (
    BoltaApiError,
    BoltaEnvironment,
    BoltaProtocolError,
    BoltaTransportError,
    ReverseStatus,
)
from .bolta_pipeline_models import BoltaOperation, PipelineRunResult
from .bolta_store import BoltaStore, BoltaWork
from .bolta_pipeline_webhook import BoltaWebhookEvent


class BoltaPipelineDisabled(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class BoltaPipeline:
    store: BoltaStore
    client: BoltaClient | None = None
    unattended_enabled: bool = False
    clock: Callable[[], float] = time.time

    def run_unattended_once(self, company: str) -> PipelineRunResult:
        if self.client is None or not self.unattended_enabled:
            return PipelineRunResult(
                intent_id=None,
                action="unattended_disabled",
                state="HOLD",
            )
        candidate = self.store.next_preflight(company, self.client.environment)
        if candidate is not None:
            intent_id, business_number = candidate
            try:
                status = self.client.get_business_registration_status(business_number)
            except BoltaTransportError:
                self.store.preflight_hold(
                    intent_id,
                    "BUSINESS_STATUS_LOOKUP_UNCERTAIN",
                )
                return PipelineRunResult(
                    intent_id=intent_id,
                    action="preflight",
                    state="HOLD",
                )
            except (BoltaApiError, BoltaProtocolError):
                self.store.preflight_hold(
                    intent_id,
                    "BUSINESS_STATUS_LOOKUP_FAILED",
                )
                return PipelineRunResult(
                    intent_id=intent_id,
                    action="preflight",
                    state="HOLD",
                )
            if not self.store.complete_preflight(intent_id, status.registration.status):
                return PipelineRunResult(
                    intent_id=intent_id,
                    action="preflight",
                    state="HOLD",
                )
        return self.run_once(company)

    def run_once(self, company: str) -> PipelineRunResult:
        if self.client is None:
            return PipelineRunResult(intent_id=None, action="disabled", state="HOLD")
        work = self.store.claim(company, self.client.environment, int(self.clock()))
        if work is None:
            return PipelineRunResult(intent_id=None, action="idle", state="IDLE")
        if work.recover_only:
            return self._recover(work)
        return self._create(work)

    def poll_once(self, company: str) -> PipelineRunResult:
        if self.client is None:
            return PipelineRunResult(intent_id=None, action="disabled", state="HOLD")
        candidate = self.store.next_poll(company, self.client.environment)
        if candidate is None:
            return PipelineRunResult(intent_id=None, action="idle", state="IDLE")
        intent_id, issuance_key, operation = candidate
        if operation is BoltaOperation.REVERSE:
            return self._poll_reverse(intent_id, issuance_key)
        try:
            receipt = self.client.get_tax_invoice(issuance_key)
        except BoltaTransportError:
            code = "POLL_TRANSPORT_UNCERTAIN"
        except BoltaProtocolError:
            code = "POLL_RESPONSE_UNKNOWN"
        except BoltaApiError as error:
            code = "POLL_REFERENCE_UNKNOWN" if error.status_code in {400, 404} else "POLL_PROVIDER_ERROR"
        else:
            state = self.store.apply_poll(intent_id, issuance_key, succeeded=True, nts_id=receipt.nts_transaction_id)
            return PipelineRunResult(intent_id=intent_id, action="poll", state=state)
        state = self.store.apply_poll(intent_id, issuance_key, hold_code=code)
        return PipelineRunResult(intent_id=intent_id, action="poll", state=state)

    def _poll_reverse(self, intent_id: str, issuance_key: str) -> PipelineRunResult:
        try:
            result = self._client().get_reverse_issue_status(issuance_key)
        except BoltaTransportError:
            code = "REVERSE_STATUS_UNCERTAIN"
        except (BoltaApiError, BoltaProtocolError):
            code = "REVERSE_STATUS_FAILED"
        else:
            match result.status:
                case ReverseStatus.REQUESTED | ReverseStatus.APPROVED:
                    code = None
                case ReverseStatus.ISSUED:
                    state = self.store.apply_poll(intent_id, issuance_key, succeeded=True)
                    return PipelineRunResult(intent_id=intent_id, action="reverse_poll", state=state)
                case _:
                    code = f"REVERSE_{result.status.value}"
        state = self.store.apply_poll(intent_id, issuance_key, hold_code=code)
        return PipelineRunResult(intent_id=intent_id, action="reverse_poll", state=state)

    def _create(self, work: BoltaWork) -> PipelineRunResult:
        client = self._client()
        try:
            match work.operation:
                case BoltaOperation.REGULAR:
                    result = client.issue_tax_invoice(
                        work.payload,
                        work.client_reference_id,
                    )
                    state = self.store.bind_regular(work, result.issuance_key)
                case BoltaOperation.TERMINATION:
                    result = client.terminate_contract(
                        self._original_key(work),
                        work.payload,
                        work.client_reference_id,
                    )
                    state = self.store.bind_regular(work, result.issuance_key)
                case BoltaOperation.CHANGE_SUPPLY_COST:
                    result = client.change_supply_cost(
                        self._original_key(work),
                        work.payload,
                        work.client_reference_id,
                    )
                    state = self.store.bind_regular(work, result.issuance_key)
                case BoltaOperation.DOUBLE_ISSUANCE:
                    result = client.cancel_double_issuance(
                        self._original_key(work),
                        work.client_reference_id,
                    )
                    state = self.store.bind_regular(work, result.issuance_key)
                case BoltaOperation.RETURN_GOODS:
                    result = client.return_goods(
                        self._original_key(work),
                        work.payload,
                        work.client_reference_id,
                    )
                    state = self.store.bind_regular(work, result.issuance_key)
                case BoltaOperation.CORRECTION:
                    result = client.correct_entries(
                        self._original_key(work),
                        work.payload,
                        work.client_reference_id,
                    )
                    state = self.store.bind_correction(
                        work,
                        result.corrected_issuance_key,
                        result.cancellation_issuance_key,
                    )
                case BoltaOperation.REVERSE:
                    result = client.request_reverse_issue(
                        work.payload,
                        work.client_reference_id,
                    )
                    state = self.store.bind_regular(work, result.issuance_key)
                case unreachable:
                    assert_never(unreachable)
        except (BoltaTransportError, BoltaProtocolError):
            self.store.mark_recover_only(work, "CREATE_OUTCOME_UNCERTAIN")
            return PipelineRunResult(intent_id=work.intent_id, action="create", state="RECOVERING")
        except BoltaApiError as error:
            if error.status_code >= 500 or error.code == "INVALID_REQUEST":
                self.store.mark_recover_only(work, "CREATE_PROVIDER_UNCERTAIN")
                return PipelineRunResult(intent_id=work.intent_id, action="create", state="RECOVERING")
            self.store.hold(work, "CREATE_REJECTED")
            return PipelineRunResult(intent_id=work.intent_id, action="create", state="HOLD")
        except DomainError as error:
            if error.code != "BOLTA_ISSUANCE_KEY_CONFLICT":
                raise
            self.store.hold(work, error.code)
            state = "HOLD"
        return PipelineRunResult(intent_id=work.intent_id, action="create", state=state)

    def _recover(self, work: BoltaWork) -> PipelineRunResult:
        client = self._client()
        try:
            recovered = client.get_issue_by_reference(work.client_reference_id)
        except (BoltaTransportError, BoltaProtocolError):
            self.store.hold(work, "REFERENCE_LOOKUP_UNCERTAIN")
            return PipelineRunResult(intent_id=work.intent_id, action="recover", state="HOLD")
        except BoltaApiError as error:
            code = "REFERENCE_NOT_FOUND" if error.status_code in {400, 404} else "REFERENCE_LOOKUP_FAILED"
            self.store.hold(work, code)
            return PipelineRunResult(intent_id=work.intent_id, action="recover", state="HOLD")
        try:
            match work.operation:
                case (
                    BoltaOperation.REGULAR
                    | BoltaOperation.TERMINATION
                    | BoltaOperation.CHANGE_SUPPLY_COST
                    | BoltaOperation.DOUBLE_ISSUANCE
                    | BoltaOperation.RETURN_GOODS
                    | BoltaOperation.REVERSE
                ):
                    state = self.store.bind_regular(work, recovered.issuance_key)
                case BoltaOperation.CORRECTION:
                    self.store.bind_incomplete_correction(work, recovered.issuance_key)
                    state = "HOLD"
                case unreachable:
                    assert_never(unreachable)
        except DomainError as error:
            if error.code != "BOLTA_ISSUANCE_KEY_CONFLICT":
                raise
            self.store.hold(work, error.code)
            state = "HOLD"
        return PipelineRunResult(intent_id=work.intent_id, action="recover", state=state)

    def _original_key(self, work: BoltaWork) -> str:
        if work.original_issuance_key is None:
            self.store.hold(work, "ORIGINAL_ISSUANCE_KEY_MISSING")
            raise BoltaPipelineDisabled("Amendment original issuance key is missing")
        return work.original_issuance_key

    def _client(self) -> BoltaClient:
        if self.client is None:
            raise BoltaPipelineDisabled("Bolta test runtime is not configured")
        return self.client


@dataclass(frozen=True, slots=True)
class DurableBoltaWebhook:
    store: BoltaStore
    environment: BoltaEnvironment

    def receive_event(self, event_id: str, event: BoltaWebhookEvent) -> None:
        self.store.receive_webhook(self.environment, event_id, event)
