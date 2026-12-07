"""Synthetic scoped reconciliation; no customer PII or live provider data."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from price.integrations.clobe_config import Capability, ClobeBlocked, ContractSnapshot
from price.integrations.clobe_models import (
    AccountBalance,
    BankTransaction,
    CashPurpose,
    ClobeDataBlocked,
    Finding,
    FindingKind,
    Invoice,
    InvoiceDirection,
    ReconciliationInput,
    ReconciliationReport,
)
from price.integrations.clobe_reconcile import (
    reconcile,
)
from tests.test_clobe_config import ACCOUNTS, NOW, config, snapshot

ISSUE_DATE = date(2026, 11, 10)


def tx(
    source_id: str,
    amount: int,
    purpose: CashPurpose,
    key: str,
) -> BankTransaction:
    return BankTransaction(
        source_id=source_id,
        company_id="company-synthetic",
        account_id="acct-synthetic-a",
        occurred_on=date(2026, 11, 15),
        amount_krw=amount,
        purpose=purpose,
        counterparty_key=key,
    )


def invoice(
    source_id: str,
    gross: int,
    direction: InvoiceDirection,
    key: str,
    *,
    issue_date: date | None = ISSUE_DATE,
    duplicate_key: str | None = None,
) -> Invoice:
    return Invoice(
        source_id=source_id,
        company_id="company-synthetic",
        direction=direction,
        document_date=date(2026, 11, 10),
        issue_date=issue_date,
        gross_krw=gross,
        counterparty_key=key,
        duplicate_key=duplicate_key,
    )


def data(
    *,
    transactions: tuple[BankTransaction, ...] = (),
    invoices: tuple[Invoice, ...] = (),
    contract: ContractSnapshot | None = None,
) -> ReconciliationInput:
    return ReconciliationInput(
        config=config(),
        contract=contract or snapshot(),
        observed_at=NOW,
        balances=(
            AccountBalance(
                company_id="company-synthetic",
                account_id="acct-synthetic-a",
                currency="KRW",
                balance_krw=5000,
            ),
            AccountBalance(
                company_id="company-synthetic",
                account_id="acct-synthetic-b",
                currency="KRW",
                balance_krw=7000,
            ),
        ),
        transactions=transactions,
        invoices=invoices,
    )


def by_kind(result: ReconciliationReport) -> dict[FindingKind, list[Finding]]:
    grouped: dict[FindingKind, list[Finding]] = {}
    for item in result.findings:
        grouped.setdefault(item.kind, []).append(item)
    return grouped


def test_missing_issue_receivable_and_cash_without_invoice_stay_distinct():
    result = reconcile(
        data(
            transactions=(
                tx("cash-without-invoice", 1100, CashPurpose.SALE_SETTLEMENT, "buyer-c"),
                tx("cash-with-undated-invoice", 1100, CashPurpose.SALE_SETTLEMENT, "buyer-a"),
            ),
            invoices=(
                invoice("missing-date", 1100, InvoiceDirection.SALE, "buyer-a", issue_date=None),
                invoice("unpaid-issued", 2200, InvoiceDirection.SALE, "buyer-b"),
            ),
        )
    )
    findings = by_kind(result)
    assert findings[FindingKind.MISSING_ISSUE_DATE][0].invoice_ids == ("missing-date",)
    assert findings[FindingKind.MISSING_SALE_INVOICE_CANDIDATE][0].transaction_ids == (
        "cash-without-invoice",
    )
    assert findings[FindingKind.AMBIGUOUS][0].transaction_ids == ("cash-with-undated-invoice",)
    assert findings[FindingKind.RECEIVABLE][0].difference_krw == 2200
    assert result.issueability_inferred is False
    assert result.vat_classification_inferred is False


def test_purchase_cash_without_invoice_and_unpaid_invoice_stay_distinct():
    result = reconcile(
        data(
            transactions=(
                tx(
                    "payment-without-invoice",
                    3300,
                    CashPurpose.PURCHASE_SETTLEMENT,
                    "supplier-a",
                ),
            ),
            invoices=(
                invoice(
                    "unpaid-purchase",
                    4400,
                    InvoiceDirection.PURCHASE,
                    "supplier-b",
                ),
            ),
        )
    )
    findings = by_kind(result)
    assert findings[
        FindingKind.MISSING_PURCHASE_INVOICE_CANDIDATE
    ][0].transaction_ids == ("payment-without-invoice",)
    assert findings[FindingKind.PAYABLE][0].difference_krw == 4400


def test_split_batch_partial_and_refund_are_reported_from_signed_totals():
    result = reconcile(
        data(
            transactions=(
                tx("split-1", 400, CashPurpose.SALE_SETTLEMENT, "buyer-split"),
                tx("split-2", 600, CashPurpose.SALE_SETTLEMENT, "buyer-split"),
                tx("batch", 3000, CashPurpose.SALE_SETTLEMENT, "buyer-batch"),
                tx("partial", 250, CashPurpose.PURCHASE_SETTLEMENT, "supplier-partial"),
                tx("refund", 500, CashPurpose.PURCHASE_REFUND, "supplier-refund"),
            ),
            invoices=(
                invoice("split-invoice", 1000, InvoiceDirection.SALE, "buyer-split"),
                invoice("batch-1", 1000, InvoiceDirection.SALE, "buyer-batch"),
                invoice("batch-2", 2000, InvoiceDirection.SALE, "buyer-batch"),
                invoice("partial-invoice", 1000, InvoiceDirection.PURCHASE, "supplier-partial"),
                invoice("refund-invoice", -500, InvoiceDirection.PURCHASE, "supplier-refund"),
            ),
        )
    )
    findings = by_kind(result)
    assert findings[FindingKind.SPLIT_MATCHED][0].difference_krw == 0
    assert findings[FindingKind.BATCH_MATCHED][0].difference_krw == 0
    assert findings[FindingKind.PARTIAL][0].difference_krw == 750
    assert findings[FindingKind.REFUND_MATCHED][0].difference_krw == 0


def test_duplicates_and_many_to_many_allocations_are_not_collapsed():
    result = reconcile(
        data(
            transactions=(
                tx("cash-a", 1000, CashPurpose.SALE_SETTLEMENT, "buyer-a"),
                tx("cash-b", 1000, CashPurpose.SALE_SETTLEMENT, "buyer-a"),
            ),
            invoices=(
                invoice(
                    "duplicate-a",
                    1000,
                    InvoiceDirection.SALE,
                    "buyer-duplicate",
                    duplicate_key="provider-fingerprint",
                ),
                invoice(
                    "duplicate-b",
                    1000,
                    InvoiceDirection.SALE,
                    "buyer-duplicate",
                    duplicate_key="provider-fingerprint",
                ),
                invoice("invoice-a", 1000, InvoiceDirection.SALE, "buyer-a"),
                invoice("invoice-b", 1000, InvoiceDirection.SALE, "buyer-a"),
            ),
        )
    )
    findings = by_kind(result)
    assert findings[FindingKind.DUPLICATE_INVOICE_CANDIDATE][0].invoice_ids == (
        "duplicate-a",
        "duplicate-b",
    )
    assert findings[FindingKind.AMBIGUOUS][0].difference_krw == 0


@pytest.mark.parametrize(
    "purpose",
    [
        CashPurpose.OWNER,
        CashPurpose.INTEREST,
        CashPurpose.LOAN,
        CashPurpose.CARD,
        CashPurpose.PG,
        CashPurpose.INTERNAL_TRANSFER,
        CashPurpose.UNKNOWN,
    ],
)
def test_non_invoice_cash_purposes_are_explicitly_excluded(purpose: CashPurpose):
    result = reconcile(data(transactions=(tx("excluded", 1000, purpose, "synthetic"),)))
    assert len(result.findings) == 1
    assert result.findings[0].kind is FindingKind.EXCLUDED
    assert result.findings[0].cash_total_krw == 1000


def test_scope_schema_and_account_drift_block_before_reconciliation():
    changed = replace(snapshot(), observed_schema_sha256="b" * 64)
    with pytest.raises(ClobeBlocked):
        _ = reconcile(data(contract=changed))

    outside = replace(tx("outside", 1000, CashPurpose.SALE_SETTLEMENT, "buyer"), account_id="other")
    with pytest.raises(ClobeDataBlocked):
        _ = reconcile(data(transactions=(outside,)))

    incomplete = replace(
        snapshot(),
        capabilities=frozenset(item for item in Capability if item is not Capability.BALANCES),
        provider_fresh_at=NOW - timedelta(hours=1),
        fetched_at=datetime(2026, 12, 5, 11, 30, tzinfo=timezone.utc),
    )
    with pytest.raises(ClobeBlocked):
        _ = reconcile(data(contract=incomplete))


def test_balance_lookup_retains_exact_configured_accounts():
    result = reconcile(data())
    assert dict(result.balance_by_account) == {
        account: amount
        for account, amount in zip(sorted(ACCOUNTS), (5000, 7000), strict=True)
    }


def test_refund_and_settlement_cannot_match_by_netting():
    result = reconcile(
        data(
            transactions=(
                tx("payment", 1500, CashPurpose.SALE_SETTLEMENT, "buyer"),
                tx("refund", 500, CashPurpose.SALE_REFUND, "buyer"),
            ),
            invoices=(invoice("sale", 1000, InvoiceDirection.SALE, "buyer"),),
        )
    )
    assert [finding.kind for finding in result.findings] == [FindingKind.AMBIGUOUS]
