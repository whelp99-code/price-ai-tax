"""Fail-closed configuration gate for read-only Clobe snapshots.

This module does not name or call a Clobe MCP tool. An authorized discovery
run must first retain the exact advertised schemas and provide their digest.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
import re
from typing import Final, Never

CLOBE_MCP_ENDPOINT: Final = "https://api.clobe.ai/mcp"
_SHA256: Final = re.compile(r"^[0-9a-f]{64}$")


class Capability(StrEnum):
    """Semantic reads required by the reconciliation layer."""

    COMPANIES = "companies"
    ACCOUNTS = "accounts"
    BALANCES = "balances"
    BANK_TRANSACTIONS = "bank_transactions"
    PURCHASE_INVOICES = "purchase_invoices"
    SALE_INVOICES = "sale_invoices"


class BlockCode(StrEnum):
    """Reasons a provider snapshot cannot be reconciled."""

    ENDPOINT_CHANGED = "endpoint_changed"
    NON_SANDBOX_AUTHORIZATION = "non_sandbox_authorization"
    READ_ONLY_NOT_PROVEN = "read_only_not_proven"
    SCHEMA_MISSING = "schema_missing"
    SCHEMA_CHANGED = "schema_changed"
    CAPABILITY_MISSING = "capability_missing"
    COMPANY_SCOPE_CHANGED = "company_scope_changed"
    FRESHNESS_MISSING = "freshness_missing"
    SNAPSHOT_STALE = "snapshot_stale"
    COVERAGE_MISSING = "coverage_missing"
    COVERAGE_PARTIAL = "coverage_partial"
    PAGINATION_INCOMPLETE = "pagination_incomplete"


class ClobeBlocked(RuntimeError):
    """A typed fail-closed result at the provider boundary."""

    def __init__(self, code: BlockCode, detail: str) -> None:
        self.code: BlockCode = code
        self.detail: str = detail
        super().__init__(f"{code.value}: {detail}")


@dataclass(frozen=True, slots=True)
class ClobeReadOnlyConfig:
    """Expected scope established after authorized schema discovery."""

    company_id: str
    period_start: date
    period_end: date
    account_ids: frozenset[str]
    expected_schema_sha256: str
    maximum_snapshot_age: timedelta = timedelta(hours=36)
    endpoint: str = CLOBE_MCP_ENDPOINT


@dataclass(frozen=True, slots=True)
class Coverage:
    """Observed completeness for one semantic capability."""

    capability: Capability
    company_id: str
    period_start: date
    period_end: date
    account_ids: frozenset[str]
    complete: bool
    terminal_page_observed: bool


@dataclass(frozen=True, slots=True)
class ContractSnapshot:
    """Evidence retained from an authorized non-production read."""

    endpoint: str
    authorization_environment: str
    read_only_allowlist_reviewed: bool
    observed_schema_sha256: str | None
    capabilities: frozenset[Capability]
    company_id: str
    provider_fresh_at: datetime | None
    fetched_at: datetime
    coverage: tuple[Coverage, ...]


_REQUIRED_CAPABILITIES: Final = frozenset(Capability)


def _block(code: BlockCode, detail: str) -> Never:
    raise ClobeBlocked(code, detail)


def _require_digest(value: str | None, code: BlockCode) -> str:
    if value is None or _SHA256.fullmatch(value) is None:
        _block(code, "a retained sha256 of the exact advertised discovery schema is required")
    return value


def _require_aware(value: datetime, field: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        _block(BlockCode.FRESHNESS_MISSING, f"{field} must be timezone-aware")
    return value.astimezone(timezone.utc)


def require_usable_snapshot(
    config: ClobeReadOnlyConfig,
    snapshot: ContractSnapshot,
    *,
    now: datetime,
) -> None:
    """Refuse reconciliation unless schema, scope, freshness, and coverage hold."""

    if config.period_start > config.period_end:
        _block(BlockCode.COVERAGE_PARTIAL, "configured period is reversed")
    expected_digest = _require_digest(
        config.expected_schema_sha256,
        BlockCode.SCHEMA_MISSING,
    )
    observed_digest = _require_digest(
        snapshot.observed_schema_sha256,
        BlockCode.SCHEMA_MISSING,
    )
    if config.endpoint != CLOBE_MCP_ENDPOINT or snapshot.endpoint != config.endpoint:
        _block(BlockCode.ENDPOINT_CHANGED, "the configured or observed endpoint differs")
    if snapshot.authorization_environment != "provider_authorized_non_production":
        _block(
            BlockCode.NON_SANDBOX_AUTHORIZATION,
            "only a provider-authorized non-production environment is accepted",
        )
    if snapshot.read_only_allowlist_reviewed is not True:
        _block(
            BlockCode.READ_ONLY_NOT_PROVEN,
            "the discovered tool allowlist was not reviewed as read-only",
        )
    if observed_digest != expected_digest:
        _block(BlockCode.SCHEMA_CHANGED, "the advertised schema digest changed")
    missing = _REQUIRED_CAPABILITIES - snapshot.capabilities
    if missing:
        names = ",".join(sorted(item.value for item in missing))
        _block(BlockCode.CAPABILITY_MISSING, f"missing capabilities: {names}")
    if snapshot.company_id != config.company_id:
        _block(BlockCode.COMPANY_SCOPE_CHANGED, "snapshot company differs from config")
    if snapshot.provider_fresh_at is None:
        _block(BlockCode.FRESHNESS_MISSING, "provider freshness timestamp is unavailable")
    current = _require_aware(now, "now")
    provider_fresh = _require_aware(snapshot.provider_fresh_at, "provider_fresh_at")
    fetched = _require_aware(snapshot.fetched_at, "fetched_at")
    if provider_fresh > fetched or fetched > current:
        _block(BlockCode.SNAPSHOT_STALE, "snapshot timestamps are inconsistent")
    if current - provider_fresh > config.maximum_snapshot_age:
        _block(BlockCode.SNAPSHOT_STALE, "provider data is older than the configured limit")

    by_capability = {item.capability: item for item in snapshot.coverage}
    if len(by_capability) != len(snapshot.coverage):
        _block(BlockCode.COVERAGE_PARTIAL, "coverage contains duplicate capabilities")
    for capability in _REQUIRED_CAPABILITIES:
        coverage = by_capability.get(capability)
        if coverage is None:
            _block(BlockCode.COVERAGE_MISSING, f"no coverage for {capability.value}")
        if coverage.company_id != config.company_id:
            _block(
                BlockCode.COMPANY_SCOPE_CHANGED,
                f"{capability.value} has a different company scope",
            )
        if (
            coverage.period_start > config.period_start
            or coverage.period_end < config.period_end
        ):
            _block(
                BlockCode.COVERAGE_PARTIAL,
                f"{capability.value} does not cover the requested period",
            )
        if capability in {
            Capability.ACCOUNTS,
            Capability.BALANCES,
            Capability.BANK_TRANSACTIONS,
        } and coverage.account_ids != config.account_ids:
            _block(
                BlockCode.COVERAGE_PARTIAL,
                f"{capability.value} does not cover exactly the configured accounts",
            )
        if coverage.complete is not True:
            _block(
                BlockCode.COVERAGE_PARTIAL,
                f"{capability.value} completeness is not proven",
            )
        if coverage.terminal_page_observed is not True:
            _block(
                BlockCode.PAGINATION_INCOMPLETE,
                f"{capability.value} did not reach its advertised terminal condition",
            )
