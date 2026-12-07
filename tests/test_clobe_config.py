"""Synthetic contract checks; no provider connection or credential is used."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from price.integrations.clobe_config import (
    BlockCode,
    Capability,
    ClobeBlocked,
    ClobeReadOnlyConfig,
    ContractSnapshot,
    Coverage,
    require_usable_snapshot,
)

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
DIGEST = "a" * 64
ACCOUNTS = frozenset({"acct-synthetic-a", "acct-synthetic-b"})


def config() -> ClobeReadOnlyConfig:
    return ClobeReadOnlyConfig(
        company_id="company-synthetic",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        account_ids=ACCOUNTS,
        expected_schema_sha256=DIGEST,
        maximum_snapshot_age=timedelta(hours=36),
    )


def coverage(capability: Capability) -> Coverage:
    account_ids = (
        ACCOUNTS
        if capability
        in {
            Capability.ACCOUNTS,
            Capability.BALANCES,
            Capability.BANK_TRANSACTIONS,
        }
        else frozenset[str]()
    )
    return Coverage(
        capability=capability,
        company_id="company-synthetic",
        period_start=date(2026, 11, 1),
        period_end=date(2026, 11, 30),
        account_ids=account_ids,
        complete=True,
        terminal_page_observed=True,
    )


def snapshot() -> ContractSnapshot:
    return ContractSnapshot(
        endpoint="https://api.clobe.ai/mcp",
        authorization_environment="provider_authorized_non_production",
        read_only_allowlist_reviewed=True,
        observed_schema_sha256=DIGEST,
        capabilities=frozenset(Capability),
        company_id="company-synthetic",
        provider_fresh_at=NOW - timedelta(hours=2),
        fetched_at=NOW - timedelta(hours=1),
        coverage=tuple(coverage(item) for item in Capability),
    )


def blocked_code(current: ContractSnapshot) -> BlockCode:
    with pytest.raises(ClobeBlocked) as failure:
        require_usable_snapshot(config(), current, now=NOW)
    return failure.value.code


def test_complete_scoped_snapshot_passes_without_network_access():
    require_usable_snapshot(config(), snapshot(), now=NOW)


@pytest.mark.parametrize(
    ("current", "expected"),
    [
        (replace(snapshot(), observed_schema_sha256=None), BlockCode.SCHEMA_MISSING),
        (replace(snapshot(), observed_schema_sha256="b" * 64), BlockCode.SCHEMA_CHANGED),
        (
            replace(snapshot(), authorization_environment="production"),
            BlockCode.NON_SANDBOX_AUTHORIZATION,
        ),
        (
            replace(snapshot(), read_only_allowlist_reviewed=False),
            BlockCode.READ_ONLY_NOT_PROVEN,
        ),
        (
            replace(snapshot(), provider_fresh_at=NOW - timedelta(days=3)),
            BlockCode.SNAPSHOT_STALE,
        ),
        (
            replace(snapshot(), company_id="other-company"),
            BlockCode.COMPANY_SCOPE_CHANGED,
        ),
    ],
)
def test_missing_changed_or_unsafe_contract_fails_closed(
    current: ContractSnapshot,
    expected: BlockCode,
):
    assert blocked_code(current) is expected


def test_partial_or_unfinished_coverage_fails_closed():
    partial = replace(
        coverage(Capability.BANK_TRANSACTIONS),
        account_ids=frozenset({"acct-synthetic-a"}),
    )
    rows = tuple(
        partial if item.capability is Capability.BANK_TRANSACTIONS else item
        for item in snapshot().coverage
    )
    assert blocked_code(replace(snapshot(), coverage=rows)) is BlockCode.COVERAGE_PARTIAL

    unfinished = replace(
        coverage(Capability.PURCHASE_INVOICES),
        terminal_page_observed=False,
    )
    rows = tuple(
        unfinished if item.capability is Capability.PURCHASE_INVOICES else item
        for item in snapshot().coverage
    )
    assert (
        blocked_code(replace(snapshot(), coverage=rows))
        is BlockCode.PAGINATION_INCOMPLETE
    )

    duplicated = (*snapshot().coverage, coverage(Capability.PURCHASE_INVOICES))
    assert (
        blocked_code(replace(snapshot(), coverage=duplicated))
        is BlockCode.COVERAGE_PARTIAL
    )


@pytest.mark.parametrize(
    "incomplete",
    [
        replace(coverage(Capability.SALE_INVOICES), complete=False),
        replace(coverage(Capability.SALE_INVOICES), period_start=date(2026, 11, 2)),
    ],
)
def test_unproven_completeness_or_partial_dates_block(incomplete: Coverage):
    rows = tuple(
        incomplete if item.capability is incomplete.capability else item
        for item in snapshot().coverage
    )
    assert blocked_code(replace(snapshot(), coverage=rows)) is BlockCode.COVERAGE_PARTIAL
