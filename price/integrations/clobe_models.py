"""Typed normalized values for the read-only Clobe boundary."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum

from .clobe_config import ClobeReadOnlyConfig, ContractSnapshot


class CashPurpose(StrEnum):
    """Explicit upstream purpose; descriptions are never used to infer it."""

    SALE_SETTLEMENT = "sale_settlement"
    PURCHASE_SETTLEMENT = "purchase_settlement"
    SALE_REFUND = "sale_refund"
    PURCHASE_REFUND = "purchase_refund"
    OWNER = "owner"
    INTEREST = "interest"
    LOAN = "loan"
    CARD = "card"
    PG = "pg"
    INTERNAL_TRANSFER = "internal_transfer"
    UNKNOWN = "unknown"


class InvoiceDirection(StrEnum):
    """Invoice side relative to the configured company."""

    SALE = "sale"
    PURCHASE = "purchase"


class FindingKind(StrEnum):
    """Observable outcomes without accounting or VAT guesses."""

    MATCHED = "matched"
    SPLIT_MATCHED = "split_matched"
    BATCH_MATCHED = "batch_matched"
    REFUND_MATCHED = "refund_matched"
    PARTIAL = "partial"
    RECEIVABLE = "receivable"
    PAYABLE = "payable"
    MISSING_SALE_INVOICE_CANDIDATE = "missing_sale_invoice_candidate"
    MISSING_PURCHASE_INVOICE_CANDIDATE = "missing_purchase_invoice_candidate"
    MISSING_ISSUE_DATE = "missing_issue_date"
    DUPLICATE_INVOICE_CANDIDATE = "duplicate_invoice_candidate"
    AMBIGUOUS = "ambiguous"
    EXCLUDED = "excluded"


class ClobeDataBlocked(RuntimeError):
    """Normalized data violated the configured scope."""


@dataclass(frozen=True, slots=True)
class AccountBalance:
    company_id: str
    account_id: str
    currency: str
    balance_krw: int


@dataclass(frozen=True, slots=True)
class BankTransaction:
    source_id: str
    company_id: str
    account_id: str
    occurred_on: date
    amount_krw: int
    purpose: CashPurpose
    counterparty_key: str


@dataclass(frozen=True, slots=True)
class Invoice:
    source_id: str
    company_id: str
    direction: InvoiceDirection
    document_date: date
    issue_date: date | None
    gross_krw: int
    counterparty_key: str
    duplicate_key: str | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationInput:
    config: ClobeReadOnlyConfig
    contract: ContractSnapshot
    observed_at: datetime
    balances: tuple[AccountBalance, ...]
    transactions: tuple[BankTransaction, ...]
    invoices: tuple[Invoice, ...]


@dataclass(frozen=True, slots=True)
class Finding:
    kind: FindingKind
    side: InvoiceDirection | None
    counterparty_key: str | None
    transaction_ids: tuple[str, ...]
    invoice_ids: tuple[str, ...]
    cash_total_krw: int
    invoice_total_krw: int
    difference_krw: int
    reason: str


@dataclass(frozen=True, slots=True)
class ReconciliationReport:
    company_id: str
    period_start: date
    period_end: date
    balance_by_account: tuple[tuple[str, int], ...]
    findings: tuple[Finding, ...]
    read_only: bool = True
    issueability_inferred: bool = False
    vat_classification_inferred: bool = False
