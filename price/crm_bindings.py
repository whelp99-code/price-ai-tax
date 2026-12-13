"""Native company identity candidates and event-level CRM links; never a financial confirmation."""
import json
import os
from importlib.resources import files
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .auth import Actor
from .casework import Casework
from .db import DomainError, digest, now
from .service import Service

OWNER_REGISTRATION = json.loads(files("price").joinpath("rt_registration.json").read_text())


def _active_registration() -> dict[str, str]:
    override = os.environ.get("PRICE_RT_REGISTRATION_PATH", "").strip()
    if override:
        return json.loads(Path(override).read_text(encoding="utf-8"))
    return OWNER_REGISTRATION


class CRMCompanyCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    crm_workspace_id: UUID
    price_company_id: str
    source_reference: str = Field(min_length=1)
    registered_by: Literal["omonyang-root"] = "omonyang-root"
    confirmed_by_human: bool = False
    confirmed_by: Literal["owner"] | None = None
    confirmation_ref: str | None = None

    @model_validator(mode="after")
    def owner_confirmation(self):
        registration = _active_registration()
        expected_ref = registration.get("confirmation_ref") or "C0C6HJM0BV5:1791500798.801419"
        if self.confirmed_by_human:
            if self.confirmed_by != "owner" or self.confirmation_ref is None:
                raise ValueError("Human confirmation requires the recorded owner decision")
            if self.confirmation_ref != expected_ref:
                raise ValueError("Confirmation reference must match the recorded owner decision")
            if (str(self.crm_workspace_id) != registration["crm_workspace_id"]
                    or self.price_company_id != registration["price_company_id"]
                    or self.source_reference != registration["source_reference"]):
                raise ValueError("Owner confirmation applies only to its approved native binding")
        elif self.confirmed_by is not None or self.confirmation_ref is not None:
            raise ValueError("Unconfirmed candidates cannot carry confirmation fields")
        return self


class CRMCompanyBindings:
    def __init__(self, service: Service):
        self.service = service
        self.db = service.db

    def register(self, actor: Actor, company: str, data: CRMCompanyCandidate) -> dict[str, object]:
        with self.db.transaction() as connection:
            self.service.auth.guard(connection, actor, company, ("owner",))
            if data.price_company_id != company:
                raise DomainError("CRM_COMPANY_MISMATCH", "등록 대상 회사가 다릅니다.", 404)
            current = self.db.list(connection, company, "crm_company_binding")
            workspace = str(data.crm_workspace_id)
            if current:
                if (len(current) == 1 and current[0].get("confirmed_by_human") == data.confirmed_by_human
                        and current[0]["crm_workspace_id"] == workspace
                        and current[0]["price_company_id"] == company
                        and current[0].get("registered_by") == data.registered_by
                        and current[0].get("source_reference") == data.source_reference
                        and current[0].get("confirmed_by") == data.confirmed_by
                        and current[0].get("confirmation_ref") == data.confirmation_ref):
                    return current[0]
                raise DomainError("CRM_BINDING_CONFLICT", "기존 연결을 덮어쓸 수 없습니다.", 409)
            row = self.db.create(connection, company, "crm_company_binding", {
                "crm_workspace_id": workspace,
                "price_company_id": company,
                "registered_by": data.registered_by,
                "registered_at": now(),
                "registered_actor_id": actor.id,
                "confirmed_by_human": data.confirmed_by_human,
                "confirmed_by": data.confirmed_by,
                "confirmation_ref": data.confirmation_ref,
                "source_reference": data.source_reference,
            }, ident="crm_company_binding_" + digest({"company": company}))
            self.db.audit(connection, company, actor.id, "crm_company_binding.registered",
                          row["id"], {"identity_only": True,
                                      "confirmed_by_human": data.confirmed_by_human,
                                      "confirmation_ref": data.confirmation_ref})
            return row

    def get(self, actor: Actor, company: str) -> dict[str, object]:
        with self.db.connect() as connection:
            self.service.auth.guard(connection, actor, company)
            rows = self.db.list(connection, company, "crm_company_binding")
            candidate = next(iter(rows), None)
            return {"candidate": candidate,
                    "confirmed_connection": bool(candidate and candidate.get("confirmed_by_human") is True)}


class CRMEventLinkInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_id: UUID
    engagement_id: str = Field(min_length=1, max_length=256)
    plan_id: str = Field(min_length=1, max_length=256)
    plan_version: int = Field(ge=1)


class CRMEventLinks:
    """Event-level CRM candidate links (stored in existing crm_candidate_link kind). Never posts journals."""

    def __init__(self, service: Service):
        self.service = service
        self.db = service.db
        self.casework = Casework(service)

    def _event_provenance(self, connection, company: str, event_id: str) -> tuple[str, str, str]:
        try:
            event = self.casework._fresh_event(connection, company, event_id)
        except DomainError as error:
            if error.code == "NOT_FOUND":
                raise DomainError("EVENT_NOT_FOUND", "연결할 경제 이벤트를 찾지 못했습니다.", 404) from error
            raise
        context_hash = str(event.get("context_hash") or "")
        doc_ids = event.get("document_ids") or []
        if not doc_ids or len(context_hash) != 64:
            raise DomainError("EVENT_PROVENANCE_REQUIRED", "이벤트 원본 문서와 해시가 필요합니다.", 409)
        source_document_id = str(doc_ids[0])
        row = connection.execute(
            "SELECT sha256 FROM upload_documents WHERE company_id=? AND id=?",
            (company, source_document_id),
        ).fetchone()
        if row is None or len(str(row["sha256"] or "")) != 64:
            raise DomainError("EVENT_PROVENANCE_REQUIRED", "이벤트 원본 문서 해시를 확인할 수 없습니다.", 409)
        source_digest = str(row["sha256"])
        return source_document_id, source_digest, context_hash

    def register(self, actor: Actor, company: str, event_id: str, data: CRMEventLinkInput) -> dict[str, object]:
        with self.db.transaction() as connection:
            self.service.auth.guard(connection, actor, company, ("owner", "reviewer", "preparer"))
            source_document_id, source_digest, context_hash = self._event_provenance(connection, company, event_id)
            workspace = str(data.workspace_id)
            link_id = "crm_link_" + digest({
                "company": company,
                "event_id": event_id,
                "workspace_id": workspace,
                "engagement_id": data.engagement_id,
                "plan_id": data.plan_id,
                "plan_version": data.plan_version,
            })
            existing = next((r for r in self.db.list(connection, company, "crm_candidate_link") if r["id"] == link_id), None)
            if existing is not None:
                if (source_document_id, source_digest, context_hash) != (
                    existing.get("source_document_id"), existing.get("source_digest"), existing.get("context_hash")
                ):
                    raise DomainError("CRM_LINK_SOURCE_CHANGED", "원본 증빙이 바뀌어 연결을 재확인해야 합니다.", 409)
                return existing
            row = self.db.create(connection, company, "crm_candidate_link", {
                "event_id": event_id,
                "workspace_id": workspace,
                "engagement_id": data.engagement_id,
                "plan_id": data.plan_id,
                "plan_version": data.plan_version,
                "native_reference_id": f"normalized-{source_digest}",
                "source_digest": source_digest,
                "source_document_id": source_document_id,
                "context_hash": context_hash,
                "state": "UNAPPROVED",
                "confirmed_by": None,
                "confirmed_at": None,
                "registered_by": actor.id,
                "registered_at": now(),
                "financial_confirmation": False,
            }, ident=link_id)
            self.db.audit(connection, company, actor.id, "crm_candidate_link.registered", link_id, {
                "event_id": event_id,
                "workspace_id": workspace,
                "engagement_id": data.engagement_id,
                "identity_only": True,
            })
            return row

    def confirm(self, actor: Actor, company: str, event_id: str, link_id: str) -> dict[str, object]:
        with self.db.transaction() as connection:
            self.service.auth.guard(connection, actor, company, ("owner",))
            link = next((r for r in self.db.list(connection, company, "crm_candidate_link") if r["id"] == link_id), None)
            if link is None or link.get("event_id") != event_id:
                raise DomainError("CRM_LINK_NOT_FOUND", "CRM 업무 연결 후보를 찾지 못했습니다.", 404)
            binding = next(iter(self.db.list(connection, company, "crm_company_binding")), None)
            if (binding is None or binding.get("confirmed_by_human") is not True
                    or binding.get("crm_workspace_id") != link.get("workspace_id")):
                raise DomainError("CRM_BINDING_UNCONFIRMED", "대표가 확정한 회사 단위 CRM 연결이 필요합니다.", 409)
            try:
                provenance = self._event_provenance(connection, company, event_id)
            except DomainError as error:
                if error.code not in {"SOURCE_CHANGED", "EVENT_NOT_FOUND", "EVENT_PROVENANCE_REQUIRED"}:
                    raise
                provenance = None
            if provenance == (link.get("source_document_id"), link.get("source_digest"), link.get("context_hash")):
                if link.get("state") == "CONFIRMED":
                    return link
                updated = {
                    **link,
                    "state": "CONFIRMED",
                    "confirmed_by": actor.id,
                    "confirmed_at": now(),
                    "financial_confirmation": False,
                }
                saved = self.db.replace(connection, company, "crm_candidate_link", link_id, updated, link["revision"])
                self.db.audit(connection, company, actor.id, "crm_candidate_link.confirmed", link_id, {
                    "event_id": event_id,
                    "engagement_id": link["engagement_id"],
                    "financial_confirmation": False,
                })
                return saved
            if link.get("state") != "SOURCE_CHANGED":
                updated = {**link, "state": "SOURCE_CHANGED", "confirmed_by": None, "confirmed_at": None}
                self.db.replace(connection, company, "crm_candidate_link", link_id, updated, link["revision"])
                self.db.audit(connection, company, actor.id, "crm_candidate_link.source_changed", link_id, {
                    "event_id": event_id,
                })
        raise DomainError("CRM_LINK_SOURCE_CHANGED", "원본 증빙이 바뀌어 연결을 재확인해야 합니다.", 409)

    def list_for_event(self, actor: Actor, company: str, event_id: str) -> dict[str, object]:
        with self.db.connect() as connection:
            self.service.auth.guard(connection, actor, company)
            links = [row for row in self.db.list(connection, company, "crm_candidate_link") if row.get("event_id") == event_id]
            return {"event_id": event_id, "links": links}
