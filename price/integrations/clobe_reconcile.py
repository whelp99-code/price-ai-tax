"""Pure, read-only reconciliation of normalized Clobe observations.

Provider field names are deliberately absent. A separate authorized adapter
must normalize an advertised schema before values can reach this module.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Final

from .clobe_config import require_usable_snapshot
from .clobe_models import (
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


_EXCLUDED = frozenset(
    {
        CashPurpose.OWNER,
        CashPurpose.INTEREST,
        CashPurpose.LOAN,
        CashPurpose.CARD,
        CashPurpose.PG,
        CashPurpose.INTERNAL_TRANSFER,
        CashPurpose.UNKNOWN,
    }
)

_CASH_SIDE: Final = {
    CashPurpose.SALE_SETTLEMENT: InvoiceDirection.SALE,
    CashPurpose.SALE_REFUND: InvoiceDirection.SALE,
    CashPurpose.PURCHASE_SETTLEMENT: InvoiceDirection.PURCHASE,
    CashPurpose.PURCHASE_REFUND: InvoiceDirection.PURCHASE,
}
_CASH_SIGN: Final = {
    CashPurpose.SALE_SETTLEMENT: 1,
    CashPurpose.PURCHASE_SETTLEMENT: 1,
    CashPurpose.SALE_REFUND: -1,
    CashPurpose.PURCHASE_REFUND: -1,
}


def _cash_side(purpose: CashPurpose) -> InvoiceDirection | None:
    return _CASH_SIDE.get(purpose)


def _cash_value(transaction: BankTransaction) -> int:
    return transaction.amount_krw * _CASH_SIGN.get(transaction.purpose, 1)


def _validate(data: ReconciliationInput) -> None:
    require_usable_snapshot(data.config, data.contract, now=data.observed_at)
    balance_accounts = {item.account_id for item in data.balances}
    if (
        frozenset(balance_accounts) != data.config.account_ids
        or len(data.balances) != len(balance_accounts)
    ):
        raise ClobeDataBlocked("balances do not cover each configured account exactly once")
    seen: set[str] = set()
    for item in (*data.transactions, *data.invoices):
        if item.source_id in seen:
            raise ClobeDataBlocked("provider source identifiers are not unique")
        seen.add(item.source_id)
        if item.company_id != data.config.company_id:
            raise ClobeDataBlocked("a normalized record crossed company scope")
    for balance in data.balances:
        if balance.company_id != data.config.company_id or balance.currency != "KRW":
            raise ClobeDataBlocked("balance company or currency is outside scope")
        if type(balance.balance_krw) is not int:
            raise ClobeDataBlocked("balance is not integer KRW")
    for transaction in data.transactions:
        if transaction.account_id not in data.config.account_ids:
            raise ClobeDataBlocked("transaction account is outside configured scope")
        if not data.config.period_start <= transaction.occurred_on <= data.config.period_end:
            raise ClobeDataBlocked("transaction date is outside configured coverage")
        if type(transaction.amount_krw) is not int or transaction.amount_krw <= 0:
            raise ClobeDataBlocked("transaction amount is not positive integer KRW")
    for invoice in data.invoices:
        if not data.config.period_start <= invoice.document_date <= data.config.period_end:
            raise ClobeDataBlocked("invoice document date is outside configured coverage")
        if type(invoice.gross_krw) is not int or invoice.gross_krw == 0:
            raise ClobeDataBlocked("invoice gross is not non-zero integer KRW")


def _finding(
    kind: FindingKind,
    side: InvoiceDirection | None,
    key: str | None,
    transactions: list[BankTransaction],
    invoices: list[Invoice],
    reason: str,
) -> Finding:
    cash = sum(_cash_value(item) for item in transactions)
    invoiced = sum(item.gross_krw for item in invoices)
    return Finding(
        kind=kind,
        side=side,
        counterparty_key=key,
        transaction_ids=tuple(sorted(item.source_id for item in transactions)),
        invoice_ids=tuple(sorted(item.source_id for item in invoices)),
        cash_total_krw=cash,
        invoice_total_krw=invoiced,
        difference_krw=invoiced - cash,
        reason=reason,
    )


def _classify_group(
    side: InvoiceDirection,
    key: str,
    transactions: list[BankTransaction],
    invoices: list[Invoice],
) -> Finding:
    if not invoices:
        kind = (
            FindingKind.MISSING_SALE_INVOICE_CANDIDATE
            if side is InvoiceDirection.SALE
            else FindingKind.MISSING_PURCHASE_INVOICE_CANDIDATE
        )
        return _finding(
            kind,
            side,
            key,
            transactions,
            invoices,
            "cash alone does not prove an invoice can or should be issued",
        )
    if not transactions:
        kind = (
            FindingKind.RECEIVABLE
            if side is InvoiceDirection.SALE
            else FindingKind.PAYABLE
        )
        return _finding(kind, side, key, transactions, invoices, "invoice has no cash settlement")
    cash = sum(_cash_value(item) for item in transactions)
    invoiced = sum(item.gross_krw for item in invoices)
    if len(transactions) > 1 and len(invoices) > 1:
        return _finding(
            FindingKind.AMBIGUOUS,
            side,
            key,
            transactions,
            invoices,
            "multiple cash and invoice rows have no unique allocation",
        )
    cash_signs = {_cash_value(item) < 0 for item in transactions}
    invoice_signs = {item.gross_krw < 0 for item in invoices}
    if len(cash_signs) > 1 or len(invoice_signs) > 1:
        return _finding(
            FindingKind.AMBIGUOUS,
            side,
            key,
            transactions,
            invoices,
            "settlements and refunds require separate allocation evidence",
        )
    if cash == invoiced:
        if cash < 0:
            kind = FindingKind.REFUND_MATCHED
        elif len(transactions) > 1:
            kind = FindingKind.SPLIT_MATCHED
        elif len(invoices) > 1:
            kind = FindingKind.BATCH_MATCHED
        else:
            kind = FindingKind.MATCHED
        return _finding(kind, side, key, transactions, invoices, "signed KRW totals match")
    same_sign = (cash < 0) == (invoiced < 0)
    if same_sign and abs(cash) < abs(invoiced):
        return _finding(
            FindingKind.PARTIAL,
            side,
            key,
            transactions,
            invoices,
            "cash settles only part of the signed invoice total",
        )
    return _finding(
        FindingKind.AMBIGUOUS,
        side,
        key,
        transactions,
        invoices,
        "cash exceeds or conflicts with the signed invoice total",
    )


def reconcile(data: ReconciliationInput) -> ReconciliationReport:
    """Reconcile only observations whose provider boundary passed all gates."""

    _validate(data)
    findings: list[Finding] = []
    grouped_cash: dict[tuple[InvoiceDirection, str], list[BankTransaction]] = defaultdict(list)
    grouped_invoices: dict[tuple[InvoiceDirection, str], list[Invoice]] = defaultdict(list)
    duplicate_groups: dict[
        tuple[InvoiceDirection, str, str],
        list[Invoice],
    ] = defaultdict(list)

    for transaction in data.transactions:
        if transaction.purpose in _EXCLUDED:
            findings.append(
                _finding(
                    FindingKind.EXCLUDED,
                    None,
                    transaction.counterparty_key,
                    [transaction],
                    [],
                    f"explicitly excluded purpose: {transaction.purpose.value}",
                )
            )
            continue
        side = _cash_side(transaction.purpose)
        if side is None:
            raise ClobeDataBlocked("included cash purpose has no reconciliation side")
        grouped_cash[(side, transaction.counterparty_key)].append(transaction)

    withheld_groups: set[tuple[InvoiceDirection, str]] = set()
    usable_invoices: list[Invoice] = []
    for invoice in data.invoices:
        if invoice.issue_date is None:
            withheld_groups.add((invoice.direction, invoice.counterparty_key))
            findings.append(
                _finding(
                    FindingKind.MISSING_ISSUE_DATE,
                    invoice.direction,
                    invoice.counterparty_key,
                    [],
                    [invoice],
                    "issue date is absent; cash must not be used as a substitute",
                )
            )
            continue
        if invoice.duplicate_key is not None:
            duplicate_groups[
                (invoice.direction, invoice.counterparty_key, invoice.duplicate_key)
            ].append(invoice)
        usable_invoices.append(invoice)

    duplicate_ids = {
        invoice.source_id
        for invoices in duplicate_groups.values()
        if len(invoices) > 1
        for invoice in invoices
    }
    for (side, key, duplicate_key), invoices in sorted(duplicate_groups.items()):
        if len(invoices) > 1:
            withheld_groups.add((side, key))
            findings.append(
                _finding(
                    FindingKind.DUPLICATE_INVOICE_CANDIDATE,
                    invoices[0].direction,
                    invoices[0].counterparty_key,
                    [],
                    invoices,
                    f"distinct provider rows share retained duplicate key {duplicate_key}",
                )
            )
    for invoice in usable_invoices:
        if invoice.source_id not in duplicate_ids:
            grouped_invoices[(invoice.direction, invoice.counterparty_key)].append(invoice)

    keys = sorted(set(grouped_cash) | set(grouped_invoices))
    for side, key in keys:
        transactions = grouped_cash.get((side, key), [])
        invoices = grouped_invoices.get((side, key), [])
        if (side, key) in withheld_groups:
            findings.append(
                _finding(
                    FindingKind.AMBIGUOUS,
                    side,
                    key,
                    transactions,
                    invoices,
                    "related invoice observations require review before allocation",
                )
            )
        else:
            findings.append(_classify_group(side, key, transactions, invoices))
    balances = tuple(sorted((item.account_id, item.balance_krw) for item in data.balances))
    return ReconciliationReport(
        company_id=data.config.company_id,
        period_start=data.config.period_start,
        period_end=data.config.period_end,
        balance_by_account=balances,
        findings=tuple(findings),
    )
