# noqa: SIZE_OK — one transactional state machine owns all durable Bolta transitions.
"""SQLite persistence for Bolta intents, outbox work, legs, and webhooks."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TypeAlias, assert_never

from .bolta_models import (
    BoltaEnvironment,
    BusinessRegistrationState,
    JsonObject,
    JsonValue,
)
from .bolta_pipeline_models import (
    BoltaIntentState,
    BoltaLegRole,
    BoltaOperation,
    CRMInvoiceIntent,
)
from .bolta_pipeline_webhook import (
    BoltaWebhookEvent,
    TaxInvoiceFailureEvent,
    TaxInvoiceSuccessEvent,
)
from ..auth import Actor
from ..db import Database, DomainError, canonical, digest, now, uid
from ..service import Service


IntentRecord: TypeAlias = dict[str, JsonValue]
NoticeRecord: TypeAlias = dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class BoltaWork:
    intent_id: str
    company_id: str
    environment: BoltaEnvironment
    operation: BoltaOperation
    payload: JsonObject
    original_issuance_key: str | None
    client_reference_id: str
    lease_token: str
    recover_only: bool


class BoltaStore:
    def __init__(self, service: Service) -> None:
        self.service = service
        self.db: Database = service.db

    def create(self, actor: Actor, company: str, data: CRMInvoiceIntent) -> IntentRecord:
        with self.db.transaction() as connection:
            self.service.auth.guard(connection, actor, company, ("owner", "preparer"))
            binding = next(iter(self.db.list(connection, company, "crm_company_binding")), None)
            if not binding or binding.get("confirmed_by_human") is not True:
                raise DomainError("CRM_BINDING_REQUIRED", "확인된 CRM 회사 연결이 필요합니다.")
            if binding["crm_workspace_id"] != data.crm_workspace_id:
                raise DomainError("CRM_WORKSPACE_MISMATCH", "CRM 작업공간이 회사 연결과 다릅니다.")
            old = connection.execute(
                "SELECT * FROM bolta_intents WHERE company_id=? AND environment=? "
                "AND (business_event_id=? OR management_id=?)",
                (company, data.environment, data.business_event_id, data.management_id),
            ).fetchone()
            if old:
                if old["business_event_id"] == data.business_event_id and old["management_id"] == data.management_id:
                    if self._intent_digest(data) != self._stored_intent_digest(old):
                        raise DomainError(
                            "BOLTA_INTENT_CONFLICT",
                            "기존 CRM 참조 ID와 다른 내용의 의뢰는 재전송할 수 없습니다.",
                            409,
                        )
                    return self._intent(connection, old["id"])
                raise DomainError("BOLTA_REFERENCE_CONFLICT", "CRM 참조 ID가 기존 의뢰와 충돌합니다.")
            original = None
            if data.original_issuance_key is not None:
                original = connection.execute(
                    "SELECT i.business_registration_number,i.recipient_email_hash,i.supply_total_krw "
                    "FROM bolta_legs l JOIN bolta_intents i ON i.id=l.intent_id "
                    "WHERE l.company_id=? AND l.environment=? AND l.issuance_key=? "
                    "AND l.state='SUCCEEDED' AND l.role!='cancellation'",
                    (company, data.environment, data.original_issuance_key),
                ).fetchone()
            if original and data.operation in {BoltaOperation.TERMINATION, BoltaOperation.DOUBLE_ISSUANCE}:
                supply_total = -original["supply_total_krw"]
            else:
                supply_total = self._supply_total(data)
            for evidence_id in data.supply_evidence_ids:
                if connection.execute(
                    "SELECT 1 FROM blobs WHERE company_id=? AND id=?",
                    (company, evidence_id),
                ).fetchone() is None:
                    raise DomainError(
                        "SUPPLY_EVIDENCE_NOT_FOUND",
                        "현재 회사의 공급 증빙이 아닙니다.",
                        404,
                    )
            intent_id = uid("bolta_intent")
            reference = "price-" + digest({
                "company": company,
                "environment": data.environment,
                "business_event": data.business_event_id,
                "management": data.management_id,
            })[:48]
            hold_code = self._gate_hold_code(data, supply_total, original)
            timestamp = now()
            connection.execute(
                "INSERT INTO bolta_intents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    intent_id,
                    company,
                    data.environment,
                    data.crm_workspace_id,
                    data.business_event_id,
                    data.management_id,
                    reference,
                    data.operation.value,
                    BoltaIntentState.HOLD.value,
                    canonical(data.invoice),
                    data.original_issuance_key,
                    data.business_registration_number,
                    None,
                    None,
                    digest(data.recipient_email.strip().lower()),
                    int(data.recipient_email_verified),
                    canonical(data.supply_evidence_ids),
                    int(data.supply_evidence_unambiguous),
                    supply_total,
                    data.clobe_source.value,
                    int(data.clobe_snapshot_fresh),
                    int(data.clobe_coverage_complete),
                    int(data.clobe_reconciliation_complete),
                    int(data.issuance_eligible),
                    0,
                    hold_code,
                    timestamp,
                    timestamp,
                ),
            )
            connection.execute(
                "INSERT INTO bolta_outbox VALUES(?,?,?,?,?,?,?)",
                (intent_id, "BLOCKED", 0, None, 0, hold_code, timestamp),
            )
            self._notice(connection, intent_id, company, data.business_event_id, data.management_id, hold_code)
            self.db.audit(
                connection,
                company,
                actor.id,
                "bolta.intent_created",
                intent_id,
                {
                    "environment": data.environment,
                    "business_event_id": data.business_event_id,
                    "management_id": data.management_id,
                    "operation": data.operation.value,
                    "external_send": False,
                },
            )
            return self._intent(connection, intent_id)

    def next_preflight(
        self,
        company: str,
        environment: BoltaEnvironment,
    ) -> tuple[str, str] | None:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT id,business_registration_number FROM bolta_intents "
                "WHERE company_id=? AND environment=? AND state='HOLD' "
                "AND hold_code='PROVIDER_PREFLIGHT_REQUIRED' "
                "ORDER BY created_at,id LIMIT 1",
                (company, environment.value),
            ).fetchone()
            if row is None:
                return None
            return row["id"], row["business_registration_number"]

    def complete_preflight(
        self,
        intent_id: str,
        status: BusinessRegistrationState,
    ) -> bool:
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT company_id,state,hold_code FROM bolta_intents WHERE id=?",
                (intent_id,),
            ).fetchone()
            if not row:
                raise DomainError("NOT_FOUND", "Bolta 의뢰를 찾을 수 없습니다.", 404)
            if row["state"] != "HOLD" or row["hold_code"] != "PROVIDER_PREFLIGHT_REQUIRED":
                return False
            timestamp = now()
            if status is not BusinessRegistrationState.ACTIVE:
                connection.execute(
                    "UPDATE bolta_intents SET business_status=?,business_status_checked_at=? WHERE id=?",
                    (status.value, timestamp, intent_id),
                )
                self._hold(connection, intent_id, "BUSINESS_STATUS_NOT_ACTIVE")
                return False
            connection.execute(
                "UPDATE bolta_intents SET business_status=?,business_status_checked_at=?,"
                "state=?,dispatch_released=1,hold_code=NULL,updated_at=? WHERE id=?",
                (
                    status.value,
                    timestamp,
                    BoltaIntentState.READY.value,
                    timestamp,
                    intent_id,
                ),
            )
            connection.execute(
                "UPDATE bolta_outbox SET state='READY',last_error_code=NULL,updated_at=? WHERE intent_id=?",
                (timestamp, intent_id),
            )
            self.db.audit(
                connection,
                row["company_id"],
                "bolta-unattended-test-policy",
                "bolta.preflight_completed",
                intent_id,
                {
                    "business_status": status.value,
                    "unattended_test_policy": True,
                    "human_approval": False,
                },
            )
            return True

    def preflight_hold(self, intent_id: str, code: str) -> None:
        with self.db.transaction() as connection:
            pending = connection.execute(
                "SELECT 1 FROM bolta_intents WHERE id=? AND state='HOLD' "
                "AND hold_code='PROVIDER_PREFLIGHT_REQUIRED'",
                (intent_id,),
            ).fetchone()
            if pending:
                self._hold(connection, intent_id, code)

    def list(self, actor: Actor, company: str) -> list[IntentRecord]:
        with self.db.connect() as connection:
            self.service.auth.guard(connection, actor, company)
            rows = connection.execute(
                "SELECT id FROM bolta_intents WHERE company_id=? ORDER BY created_at,id",
                (company,),
            ).fetchall()
            return [self._intent(connection, row["id"]) for row in rows]

    def notices(self, actor: Actor, company: str) -> list[NoticeRecord]:
        with self.db.connect() as connection:
            self.service.auth.guard(connection, actor, company)
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT id,intent_id,business_event_id,management_id,code,created_at "
                    "FROM bolta_notices WHERE company_id=? ORDER BY created_at,id",
                    (company,),
                )
            ]

    def claim(
        self,
        company: str,
        environment: BoltaEnvironment,
        epoch: int,
        lease_seconds: int = 60,
    ) -> BoltaWork | None:
        with self.db.transaction() as connection:
            row = connection.execute(
                "SELECT i.*,o.state AS outbox_state,o.lease_until FROM bolta_intents i "
                "JOIN bolta_outbox o ON o.intent_id=i.id WHERE i.company_id=? AND i.environment=? AND "
                "((o.state='RECOVER_ONLY') OR (o.state IN ('SENDING','RECOVERING') AND o.lease_until<=?)) "
                "ORDER BY i.created_at LIMIT 1",
                (company, environment.value, epoch),
            ).fetchone()
            recover_only = row is not None
            if row is None:
                row = connection.execute(
                    "SELECT i.*,o.state AS outbox_state,o.lease_until FROM bolta_intents i "
                    "JOIN bolta_outbox o ON o.intent_id=i.id "
                    "WHERE i.company_id=? AND i.environment=? AND o.state='READY' "
                    "ORDER BY i.created_at LIMIT 1",
                    (company, environment.value),
                ).fetchone()
            if row is None:
                return None
            token = uid("bolta_lease")
            outbox_state = "RECOVERING" if recover_only else "SENDING"
            intent_state = BoltaIntentState.RECOVERING if recover_only else BoltaIntentState.SENDING
            timestamp = now()
            connection.execute(
                "UPDATE bolta_outbox SET state=?,attempts=attempts+1,lease_token=?,lease_until=?,updated_at=? "
                "WHERE intent_id=?",
                (outbox_state, token, epoch + lease_seconds, timestamp, row["id"]),
            )
            connection.execute(
                "UPDATE bolta_intents SET state=?,updated_at=? WHERE id=?",
                (intent_state.value, timestamp, row["id"]),
            )
            self._audit_state(connection, row["id"], intent_state.value)
            return BoltaWork(
                intent_id=row["id"],
                company_id=company,
                environment=environment,
                operation=BoltaOperation(row["operation"]),
                payload=json.loads(row["payload"]),
                original_issuance_key=row["original_issuance_key"],
                client_reference_id=row["client_reference_id"],
                lease_token=token,
                recover_only=recover_only,
            )

    def mark_recover_only(self, work: BoltaWork, code: str) -> None:
        with self.db.transaction() as connection:
            self._require_lease(connection, work)
            timestamp = now()
            connection.execute(
                "UPDATE bolta_outbox SET state='RECOVER_ONLY',lease_token=NULL,lease_until=0,"
                "last_error_code=?,updated_at=? WHERE intent_id=?",
                (code, timestamp, work.intent_id),
            )
            connection.execute(
                "UPDATE bolta_intents SET state=?,hold_code=?,updated_at=? WHERE id=?",
                (BoltaIntentState.RECOVERING.value, code, timestamp, work.intent_id),
            )
            self._notice_for_intent(connection, work.intent_id, code)
            self._audit_state(connection, work.intent_id, "RECOVERING", code)

    def hold(self, work: BoltaWork, code: str) -> None:
        with self.db.transaction() as connection:
            self._require_lease(connection, work)
            self._hold(connection, work.intent_id, code)

    def bind_regular(self, work: BoltaWork, issuance_key: str) -> str:
        with self.db.transaction() as connection:
            self._require_lease(connection, work)
            self._bind_leg(connection, work.intent_id, BoltaLegRole.PRIMARY, issuance_key)
            return self._accepted(connection, work.intent_id)

    def bind_correction(self, work: BoltaWork, corrected: str, cancellation: str) -> str:
        with self.db.transaction() as connection:
            self._require_lease(connection, work)
            self._bind_leg(connection, work.intent_id, BoltaLegRole.CORRECTED, corrected)
            self._bind_leg(connection, work.intent_id, BoltaLegRole.CANCELLATION, cancellation)
            return self._accepted(connection, work.intent_id)

    def bind_incomplete_correction(self, work: BoltaWork, corrected: str) -> None:
        with self.db.transaction() as connection:
            self._require_lease(connection, work)
            self._bind_leg(connection, work.intent_id, BoltaLegRole.CORRECTED, corrected)
            self._hold(connection, work.intent_id, "PAIRED_CANCELLATION_KEY_UNKNOWN")

    def next_poll(
        self,
        company: str,
        environment: BoltaEnvironment,
    ) -> tuple[str, str, BoltaOperation] | None:
        with self.db.connect() as connection:
            row = connection.execute(
                "SELECT l.intent_id,l.issuance_key,i.operation FROM bolta_legs l "
                "JOIN bolta_intents i ON i.id=l.intent_id "
                "WHERE i.company_id=? AND i.environment=? AND l.state IN ('ACCEPTED','FAILED') "
                "ORDER BY CASE l.state WHEN 'ACCEPTED' THEN 0 ELSE 1 END,l.updated_at,i.created_at,l.role LIMIT 1",
                (company, environment.value),
            ).fetchone()
            if row is None:
                return None
            return (
                row["intent_id"],
                row["issuance_key"],
                BoltaOperation(row["operation"]),
            )

    def apply_poll(
        self,
        intent_id: str,
        issuance_key: str,
        *,
        succeeded: bool = False,
        nts_id: str | None = None,
        hold_code: str | None = None,
    ) -> str:
        with self.db.transaction() as connection:
            # Poll selection precedes provider I/O. A webhook or another poll may
            # decide the leg before this result returns. Terminal success is never
            # reversed, while an authoritative successful poll supersedes FAILED.
            if succeeded:
                updated = connection.execute(
                    "UPDATE bolta_legs SET state='SUCCEEDED',nts_transaction_id=?,provider_code=NULL,updated_at=? "
                    "WHERE intent_id=? AND issuance_key=? AND state IN ('ACCEPTED','FAILED')",
                    (nts_id, now(), intent_id, issuance_key),
                )
            else:
                updated = connection.execute(
                    "UPDATE bolta_legs SET nts_transaction_id=COALESCE(?,nts_transaction_id),updated_at=? "
                    "WHERE intent_id=? AND issuance_key=? AND state IN ('ACCEPTED','FAILED')",
                    (nts_id, now(), intent_id, issuance_key),
                )
            if updated.rowcount:
                current_hold = connection.execute(
                    "SELECT hold_code FROM bolta_intents WHERE id=?", (intent_id,),
                ).fetchone()["hold_code"]
                if not succeeded and hold_code and current_hold != "PAIRED_CANCELLATION_KEY_UNKNOWN":
                    self._hold(connection, intent_id, hold_code)
                self._refresh_intent(connection, intent_id)
            return self._state(connection, intent_id)

    @staticmethod
    def _state(connection, intent_id: str) -> str:
        return connection.execute(
            "SELECT state FROM bolta_intents WHERE id=?", (intent_id,),
        ).fetchone()["state"]

    def receive_webhook(
        self,
        environment: BoltaEnvironment,
        event_id: str,
        event: BoltaWebhookEvent,
    ) -> None:
        payload = canonical(event.model_dump(mode="json", by_alias=True))
        with self.db.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO bolta_webhook_inbox VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    environment.value,
                    event_id,
                    None,
                    event.event_type,
                    event.issuance_key,
                    payload,
                    "RECEIVED",
                    now(),
                    None,
                ),
            )
            row = connection.execute(
                "SELECT state,payload FROM bolta_webhook_inbox WHERE environment=? AND event_id=?",
                (environment.value, event_id),
            ).fetchone()
            if row["state"] != "APPLIED":
                self._apply_webhook(
                    connection,
                    environment,
                    event_id,
                    self._webhook_event(json.loads(row["payload"])),
                )

    @staticmethod
    def _gate_hold_code(data: CRMInvoiceIntent, supply_total: int, original) -> str:
        if not data.recipient_email_verified:
            return "RECIPIENT_EMAIL_UNVERIFIED"
        if data.original_issuance_key is not None and original is None:
            return "AMENDMENT_ORIGINAL_UNVERIFIED"
        verified_email = data.recipient_email.strip().lower()
        changes_recipient = data.operation in {BoltaOperation.REGULAR, BoltaOperation.REVERSE, BoltaOperation.CORRECTION}
        if changes_recipient:
            recipient = data.invoice.get("supplied")
            if not isinstance(recipient, dict) or recipient.get("identificationNumber") != data.business_registration_number:
                return "RECIPIENT_BUSINESS_MISMATCH"
            managers = recipient.get("managers")
            if not isinstance(managers, list) or not managers or any(
                not isinstance(manager, dict)
                or not isinstance(manager.get("email"), str)
                or manager["email"].strip().lower() != verified_email
                for manager in managers
            ):
                return "RECIPIENT_EMAIL_MISMATCH"
        elif original is not None:
            if "supplied" in data.invoice or original["business_registration_number"] != data.business_registration_number:
                return "RECIPIENT_BUSINESS_MISMATCH"
            if original["recipient_email_hash"] != digest(verified_email):
                return "RECIPIENT_EMAIL_MISMATCH"

        if data.operation in {BoltaOperation.REGULAR, BoltaOperation.REVERSE} and supply_total <= 0:
            return "SUPPLY_AMOUNT_NOT_POSITIVE"
        if data.operation is BoltaOperation.RETURN_GOODS and supply_total >= 0:
            return "RETURN_AMOUNT_NOT_NEGATIVE"
        if data.operation is BoltaOperation.TERMINATION and supply_total >= 0:
            return "TERMINATION_ORIGINAL_AMOUNT_NOT_POSITIVE"
        if supply_total == 0:
            return "SUPPLY_AMOUNT_ZERO"
        if not data.supply_evidence_unambiguous:
            return "SUPPLY_EVIDENCE_AMBIGUOUS"
        if not data.clobe_snapshot_fresh:
            return "CLOBE_SNAPSHOT_STALE"
        if not data.clobe_coverage_complete:
            return "CLOBE_COVERAGE_INCOMPLETE"
        if not data.clobe_reconciliation_complete:
            return "CLOBE_RECONCILIATION_INCOMPLETE"
        if not data.issuance_eligible:
            return "ISSUANCE_NOT_ELIGIBLE"
        return "PROVIDER_PREFLIGHT_REQUIRED"

    @staticmethod
    def _intent_digest(data: CRMInvoiceIntent) -> str:
        return digest({
            "crm_workspace_id": data.crm_workspace_id,
            "operation": data.operation.value,
            "payload": canonical(data.invoice),
            "original_issuance_key": data.original_issuance_key,
            "business_registration_number": data.business_registration_number,
            "recipient_email_hash": digest(data.recipient_email.strip().lower()),
            "recipient_email_verified": int(data.recipient_email_verified),
            "supply_evidence_ids": canonical(data.supply_evidence_ids),
            "supply_evidence_unambiguous": int(data.supply_evidence_unambiguous),
            "clobe_source": data.clobe_source.value,
            "clobe_snapshot_fresh": int(data.clobe_snapshot_fresh),
            "clobe_coverage_complete": int(data.clobe_coverage_complete),
            "clobe_reconciliation_complete": int(data.clobe_reconciliation_complete),
            "issuance_eligible": int(data.issuance_eligible),
        })

    @staticmethod
    def _stored_intent_digest(row) -> str:
        return digest({
            "crm_workspace_id": row["crm_workspace_id"],
            "operation": row["operation"],
            "payload": row["payload"],
            "original_issuance_key": row["original_issuance_key"],
            "business_registration_number": row["business_registration_number"],
            "recipient_email_hash": row["recipient_email_hash"],
            "recipient_email_verified": int(row["recipient_email_verified"]),
            "supply_evidence_ids": row["supply_evidence_ids"],
            "supply_evidence_unambiguous": int(row["supply_evidence_unambiguous"]),
            "clobe_source": row["clobe_source"],
            "clobe_snapshot_fresh": int(row["clobe_snapshot_fresh"]),
            "clobe_coverage_complete": int(row["clobe_coverage_complete"]),
            "clobe_reconciliation_complete": int(row["clobe_reconciliation_complete"]),
            "issuance_eligible": int(row["issuance_eligible"]),
        })

    @staticmethod
    def _supply_total(data: CRMInvoiceIntent) -> int:
        items = data.invoice.get("items")
        if not isinstance(items, list):
            return 0
        total = 0
        for item in items:
            if not isinstance(item, dict):
                return 0
            amount = item.get("supplyCost")
            if isinstance(amount, bool) or not isinstance(amount, int):
                return 0
            total += amount
        return total

    def _intent(self, connection, intent_id: str) -> IntentRecord:
        row = connection.execute("SELECT * FROM bolta_intents WHERE id=?", (intent_id,)).fetchone()
        if row is None:
            raise DomainError("NOT_FOUND", "Bolta 의뢰를 찾을 수 없습니다.", 404)
        result = dict(row)
        result["payload"] = json.loads(result["payload"])
        result["supply_evidence_ids"] = json.loads(result["supply_evidence_ids"])
        result.pop("recipient_email_hash")
        result["legs"] = [
            dict(leg)
            for leg in connection.execute(
                "SELECT role,issuance_key,state,nts_transaction_id,provider_code,updated_at "
                "FROM bolta_legs WHERE intent_id=? ORDER BY role",
                (intent_id,),
            )
        ]
        return result

    def _require_lease(self, connection, work: BoltaWork) -> None:
        row = connection.execute(
            "SELECT o.lease_token FROM bolta_outbox o JOIN bolta_intents i ON i.id=o.intent_id "
            "WHERE o.intent_id=? AND i.company_id=? AND i.environment=?",
            (work.intent_id, work.company_id, work.environment.value),
        ).fetchone()
        if row is None or row["lease_token"] != work.lease_token:
            raise DomainError("BOLTA_LEASE_LOST", "다른 작업자가 의뢰를 이어받았습니다.")

    def _bind_leg(self, connection, intent_id: str, role: BoltaLegRole, issuance_key: str) -> None:
        intent = connection.execute(
            "SELECT company_id,environment FROM bolta_intents WHERE id=?",
            (intent_id,),
        ).fetchone()
        existing = connection.execute(
            "SELECT 1 FROM bolta_legs WHERE environment=? AND issuance_key=?",
            (intent["environment"], issuance_key),
        ).fetchone()
        if existing:
            raise DomainError("BOLTA_ISSUANCE_KEY_CONFLICT", "발급 키가 이미 연결되어 있습니다.")
        connection.execute(
            "INSERT INTO bolta_legs VALUES(?,?,?,?,?,?,?,?,?)",
            (
                intent_id,
                intent["company_id"],
                intent["environment"],
                role.value,
                issuance_key,
                "ACCEPTED",
                None,
                None,
                now(),
            ),
        )
        pending = connection.execute(
            "SELECT event_id,payload FROM bolta_webhook_inbox "
            "WHERE environment=? AND issuance_key=? AND state='RECEIVED'",
            (intent["environment"], issuance_key),
        ).fetchall()
        for row in pending:
            self._apply_webhook(
                connection,
                BoltaEnvironment(intent["environment"]),
                row["event_id"],
                self._webhook_event(json.loads(row["payload"])),
            )

    def _accepted(self, connection, intent_id: str) -> str:
        timestamp = now()
        connection.execute(
            "UPDATE bolta_outbox SET state='DONE',lease_token=NULL,lease_until=0,last_error_code=NULL,updated_at=? WHERE intent_id=?",
            (timestamp, intent_id),
        )
        connection.execute(
            "UPDATE bolta_intents SET state=?,hold_code=NULL,updated_at=? WHERE id=?",
            (BoltaIntentState.ACCEPTED.value, timestamp, intent_id),
        )
        self._audit_state(connection, intent_id, "ACCEPTED")
        self._refresh_intent(connection, intent_id)
        return self._state(connection, intent_id)

    def _hold(self, connection, intent_id: str, code: str) -> None:
        previous = connection.execute(
            "SELECT state,hold_code FROM bolta_intents WHERE id=?", (intent_id,),
        ).fetchone()
        timestamp = now()
        connection.execute(
            "UPDATE bolta_outbox SET state='HOLD',lease_token=NULL,lease_until=0,last_error_code=?,updated_at=? "
            "WHERE intent_id=?",
            (code, timestamp, intent_id),
        )
        connection.execute(
            "UPDATE bolta_intents SET state=?,hold_code=?,updated_at=? WHERE id=?",
            (BoltaIntentState.HOLD.value, code, timestamp, intent_id),
        )
        self._notice_for_intent(connection, intent_id, code)
        if (previous["state"], previous["hold_code"]) != ("HOLD", code):
            self._audit_state(connection, intent_id, "HOLD", code)

    def _audit_state(self, connection, intent_id: str, state: str, code: str | None = None) -> None:
        row = connection.execute(
            "SELECT company_id FROM bolta_intents WHERE id=?", (intent_id,),
        ).fetchone()
        self.db.audit(connection, row["company_id"], "bolta-test-runtime",
                      "bolta.state_changed", intent_id, {"state": state, "code": code})

    def _refresh_intent(self, connection, intent_id: str) -> None:
        intent = connection.execute("SELECT operation,state FROM bolta_intents WHERE id=?", (intent_id,)).fetchone()
        states = {
            row["role"]: row["state"]
            for row in connection.execute("SELECT role,state FROM bolta_legs WHERE intent_id=?", (intent_id,))
        }
        operation = BoltaOperation(intent["operation"])
        match operation:
            case (
                BoltaOperation.REGULAR
                | BoltaOperation.TERMINATION
                | BoltaOperation.CHANGE_SUPPLY_COST
                | BoltaOperation.DOUBLE_ISSUANCE
                | BoltaOperation.RETURN_GOODS
                | BoltaOperation.REVERSE
            ):
                complete = states.get(BoltaLegRole.PRIMARY.value) == "SUCCEEDED"
                failed = states.get(BoltaLegRole.PRIMARY.value) == "FAILED"
            case BoltaOperation.CORRECTION:
                complete = all(states.get(role.value) == "SUCCEEDED" for role in (BoltaLegRole.CORRECTED, BoltaLegRole.CANCELLATION))
                failed = any(states.get(role.value) == "FAILED" for role in (BoltaLegRole.CORRECTED, BoltaLegRole.CANCELLATION))
            case unreachable:
                assert_never(unreachable)
        if operation is BoltaOperation.CORRECTION and BoltaLegRole.CANCELLATION.value not in states:
            return
        if complete and intent["state"] != "SUCCEEDED":
            connection.execute(
                "UPDATE bolta_outbox SET state='DONE',last_error_code=NULL,updated_at=? WHERE intent_id=?",
                (now(), intent_id),
            )
            connection.execute(
                "UPDATE bolta_intents SET state=?,hold_code=NULL,updated_at=? WHERE id=?",
                (BoltaIntentState.SUCCEEDED.value, now(), intent_id),
            )
            self._audit_state(connection, intent_id, "SUCCEEDED")
        elif failed:
            self._hold(connection, intent_id, "PROVIDER_ISSUANCE_FAILED")

    def _apply_webhook(
        self,
        connection,
        environment: BoltaEnvironment,
        event_id: str,
        event: BoltaWebhookEvent,
    ) -> None:
        leg = connection.execute(
            "SELECT intent_id,company_id FROM bolta_legs WHERE environment=? AND issuance_key=?",
            (environment.value, event.issuance_key),
        ).fetchone()
        if leg is None:
            return
        match event:
            case TaxInvoiceSuccessEvent():
                connection.execute(
                    "UPDATE bolta_legs SET state='SUCCEEDED',provider_code=NULL,updated_at=? "
                    "WHERE environment=? AND issuance_key=? AND state!='SUCCEEDED'",
                    (now(), environment.value, event.issuance_key),
                )
            case TaxInvoiceFailureEvent():
                connection.execute(
                    "UPDATE bolta_legs SET state='FAILED',provider_code=?,updated_at=? "
                    "WHERE environment=? AND issuance_key=? AND state!='SUCCEEDED'",
                    (event.data.cause.code, now(), environment.value, event.issuance_key),
                )
            case unreachable:
                assert_never(unreachable)
        connection.execute(
            "UPDATE bolta_webhook_inbox SET company_id=?,state='APPLIED',applied_at=? "
            "WHERE environment=? AND event_id=?",
            (leg["company_id"], now(), environment.value, event_id),
        )
        self._refresh_intent(connection, leg["intent_id"])

    @staticmethod
    def _webhook_event(payload: dict[str, JsonValue]) -> BoltaWebhookEvent:
        if payload.get("eventType") == "TAX_INVOICE_ISSUANCE_SUCCESS":
            return TaxInvoiceSuccessEvent.model_validate(payload)
        return TaxInvoiceFailureEvent.model_validate(payload)

    def _notice_for_intent(self, connection, intent_id: str, code: str) -> None:
        row = connection.execute(
            "SELECT company_id,business_event_id,management_id FROM bolta_intents WHERE id=?",
            (intent_id,),
        ).fetchone()
        self._notice(
            connection,
            intent_id,
            row["company_id"],
            row["business_event_id"],
            row["management_id"],
            code,
        )

    @staticmethod
    def _notice(connection, intent_id: str, company: str, business_event: str, management: str, code: str) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO bolta_notices VALUES(?,?,?,?,?,?,?)",
            (uid("bolta_notice"), company, intent_id, business_event, management, code, now()),
        )
