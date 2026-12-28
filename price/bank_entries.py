"""Bank facts are testimony. Only a reviewed rule can supply an account."""
import re
from functools import lru_cache
from datetime import date, datetime, timedelta, timezone
from typing import Annotated
from pydantic import Field, StrictInt
from .accounts import ONE_DAY_ACCOUNTS
from .casework import normalized_id
from .db import DomainError, digest, now
from .journal_lineage import reversed_entries
from .models import Input, Money, Text
from .owner_decisions import ADVANCE_PURPOSE

PAYMENTS = {
    'debit_card': '체크카드 사용', 'card_bill': '카드값 결제', 'wage': '직원 월급',
    'withholding_tax': '월급에서 뗀 세금 납부', 'social_insurance': '직원 4대 보험',
    'vat': '부가세 납부', 'other_tax': '그 밖의 세금 납부', 'insurance': '보험료 납부',
    'bank_fee': '은행 이용료', 'utilities_rent': '공과금이나 임대료',
}
RECEIPTS = {'interest_income': '통장에 붙은 이자', 'tax_refund': '돌려받은 세금', 'card_refund': '카드 결제 취소'}
COMMON = {'invoice_settlement': '거래처 대금', 'own_transfer': '회사 통장 사이 이체',
          'owner_related': '대표가 넣거나 가져간 돈', 'unknown': '모르겠어요'}


def choices(direction: str) -> dict[str, str]:
    return (PAYMENTS if direction == 'payment' else RECEIPTS) | COMMON


def group_key(tx, *, trade=False):
    # Reviewed rules retain their exact party scope; insight history uses trade names.
    party = trade_name(tx['counterparty']) if trade else normalized_id(tx['counterparty'])
    memo = ' '.join((tx.get('memo') or tx.get('business_purpose') or '').casefold().split())
    return (party if party and party != '표시없음' else tx['id'], tx['direction'], memo)


def suggestion(tx, history):
    key = group_key(tx)
    prior = [row['bank_nature']['value'] for row in history
             if row['kind'] == 'bank' and row.get('bank_nature') and row['id'] != tx['id']
             and row['bank_nature'].get('origin') != 'automatic'
             and row.get('state') != 'CANCELLED' and group_key(row) == key]
    mixed = len(set(prior)) > 1
    value = prior[0] if not mixed and len(prior) >= 3 else None
    return {'value': value, 'mixed': mixed, 'count': len(prior),
            'reason': f'앞서 같은 거래에 {len(prior)}번 같은 답을 주셨어요.' if value else ''}


class NatureAnswer(Input):
    expected_revision: Annotated[StrictInt, Field(gt=0)]
    value: Text


def editable_bank(service, c, actor, company, ident):
    role = service.auth.guard(c, actor, company, ('owner', 'preparer', 'reviewer'))
    tx = service.db.active_transaction(c, company, ident)
    if tx['kind'] != 'bank':
        raise DomainError('BANK_REQUIRED', '통장 거래를 선택해 주세요.')
    service._locked(c, company, tx['event_date'])
    if ident in service.booked(c, company):
        raise DomainError('POSTED_BANK_IMMUTABLE', '이미 장부에 반영된 거래입니다.')
    return tx, role


def answer_in(service, c, actor, company, ident, data: NatureAnswer):
    """Use the caller's transaction so a stale group can roll back together."""
    tx, role = editable_bank(service, c, actor, company, ident)
    if data.value not in choices(tx['direction']):
        raise DomainError('BANK_NATURE', '입출금 방향과 답변을 확인해 주세요.', 422)
    fact = dict(value=data.value, answered_by=actor.id, answered_at=now(), origin=role)
    if (before := tx.get('bank_nature') or {}).get('value') == data.value and before.get('kind'):
        fact['kind'] = before['kind']  # Confirming a use says nothing against the expense found for it.
    if tx.get('bank_nature', {}).get('value') != data.value:
        tx.pop('bank_detail', None)
    updated = service.db.replace(c, company, 'transaction', ident, {**tx, 'bank_nature': fact}, data.expected_revision)
    service._supersede(c, company, ident)
    service.db.audit(c, company, actor.id, 'transaction.nature_answered', ident, fact)
    if data.value in ('unknown', 'owner_related'):
        service.db.create(c, company, 'case', dict(transaction_id=ident, transaction_revision=updated['revision'],
            event_date=tx['event_date'], title=tx['counterparty'] + ' · 거래 이유 확인', state='BLOCKED_SCOPE',
            questions=[], blockers=['전문 검토 필요'], risk='high', journal_id=None, author=actor.id,
            execution_mode='bank_fact'))
    return updated


class BankDetail(Input):
    expected_revision: Annotated[StrictInt, Field(gt=0)]
    evidence_id: Text
    income_tax: Money | None = None
    local_income_tax: Money | None = None
    employee: Money | None = None
    company_share: Money | None = None
    withheld: Money | None = None
    original_id: Text | None = None
    statement_plan_ids: list[Text] | None = None


def record_detail(service, actor, company, ident, data: BankDetail):
    with service.db.transaction() as c:
        service.auth.guard(c, actor, company, ('preparer', 'reviewer'))
        tx, _ = editable_bank(service, c, actor, company, ident)
        service._evidence_check(c, company, [data.evidence_id], required=True)
        if data.evidence_id in tx.get('bank_export_ids', []):
            raise DomainError('BANK_ONLY', '통장 내역 외에 별도 자료가 필요합니다.')
        detail = data.model_dump(exclude={'expected_revision'}, exclude_none=True)
        changed = service.db.replace(c, company, 'transaction', ident, {**tx, 'bank_detail': detail}, data.expected_revision)
        service._supersede(c, company, ident)
        service.db.audit(c, company, actor.id, 'transaction.bank_detail_recorded', ident, {'hash': digest(detail)})
        return changed


def payroll(db, c, company, tx):
    records = [p for p in db.list(c, company, 'payroll_record')
               if p['paid_on'] == tx['event_date'] and p['net'] == tx['gross']
               and normalized_id(p['person_key']) == normalized_id(tx['counterparty'])]
    if len(records) != 1:
        raise DomainError('PAYROLL_REQUIRED', '급여대장이 필요합니다')
    p = records[0]
    amounts = [p[k] for k in ('gross', 'income_tax', 'local_income_tax', 'employee_insurance', 'net')]
    if (not p.get('document_id') or p['validation'] != 'NORMALIZED'
            or any(type(x) is not int or x < 0 for x in amounts) or amounts[0] != sum(amounts[1:])):
        raise DomainError('PAYROLL_INVALID', '급여대장의 금액을 확인해 주세요.')
    return p


def card_bill(service, c, company, tx, ids):
    from .card_books import CardBooks
    books = CardBooks(service)
    claimed = {i for p in service.db.list(c, company, 'card_book')
               if p['state'] == 'POSTED' and p['input']['operation'] == 'billing'
               for i in p['input']['statement_plan_ids']}
    if not ids or len(set(ids)) != len(ids) or claimed.intersection(ids):
        raise DomainError('CARD_REQUIRED', '카드 사용 내역이 먼저 필요합니다')
    plans = [books._posted_plan(c, company, i)[0] for i in ids]
    if (any(p['input']['operation'] not in ('invoice_charge', 'cancellation')
            or p['basis']['date'] > tx['event_date'] for p in plans)
            or len({p['basis']['card'] for p in plans}) != 1
            or sum(p['basis']['signed_card_debt'] for p in plans) != tx['gross']):
        raise DomainError('CARD_MISMATCH', '카드 사용 내역과 출금액을 확인해 주세요.')
    return plans[0]['basis']['card']


def reuses(entry, journals):
    return any((j.get('payroll_id') and j['payroll_id'] == entry.get('payroll_id'))
               or set(j.get('bank_card_plans') or ()).intersection(entry.get('bank_card_plans') or ()) for j in journals)


def stated(tx: dict) -> dict:
    """An advance the owner declared before the row was imported carries no answer field, but it is an answer."""
    if tx.get("kind") == "bank" and not tx.get("bank_nature") and tx.get("use_type") == "other" and tx.get("business_purpose") == ADVANCE_PURPOSE:
        return dict(tx, bank_nature=dict(value="owner_related", kind="owner_advance", origin="owner"))
    return tx


KST = timezone(timedelta(hours=9))


def korean_time(at: str) -> str:
    """The Korean clock without a zone, as the bank prints it."""
    at = at.replace(" ", "T", 1)
    if len(at) > 10 and (when := datetime.fromisoformat(at)).tzinfo:
        return when.astimezone(KST).replace(tzinfo=None).isoformat(timespec="minutes" if re.match(r"[^T ]+[T ]\d\d:\d\d(?!:)", at) else "microseconds" if "." in at else "auto")
    return at


_CARD_NUMBER = re.compile(r"\d(?:[^\d가-힣]*\d){12,}")  # Whatever separates the digits, short of Korean words.


def without_card_numbers(text: str) -> str:
    return _CARD_NUMBER.sub("[번호 지움]", text)


@lru_cache(maxsize=65536)
def trade_name(value: str | None) -> str:
    return re.sub(r'\(주\)|㈜|주식회사|유한회사|[\W_]', '', normalized_id(value))


def same_deal(bank, invoice):
    """Money that an invoice of the same party could explain."""
    side = {'payment': 'purchase', 'receipt': 'sale'}
    name = trade_name(bank['counterparty'])
    return bool(name) and name == trade_name(invoice['counterparty']) and side[bank['direction']] == invoice['direction']


def twins(bank, invoice):
    days = date.fromisoformat(bank['event_date']) - date.fromisoformat(invoice['event_date'])
    return same_deal(bank, invoice) and bank['gross'] == invoice['gross'] and abs(days.days) <= 31


def open_invoice(service, c, company, bank):
    allocations = service.allocations(c, company)
    journals = service.db.list(c, company, 'journal')
    undone = reversed_entries(journals)
    withdrawn = {j.get('transaction_id') for j in journals if j['id'] in undone}
    return any(t['kind'] == 'invoice' and t['id'] not in withdrawn and same_deal(bank, t) and service.invoice_settled(c, company, t['id'], allocations) < t['gross']
               for t in service.db.list(c, company, 'transaction'))


def rule_booked(service, c, company, journals):
    # Owner money is a loan or an advance, so it never stands for an invoice.
    rows = {t['id']: t for t in service.db.list(c, company, 'transaction')
            if t['kind'] == 'bank' and t.get('bank_nature', {}).get('value') != 'owner_related'}
    return [rows[j['transaction_id']] for j in journals if j.get('bank_basis') and j.get('transaction_id') in rows]


def booked_by_rule(service, c, company, invoice):
    journals = service.db.list(c, company, 'journal')
    undone = reversed_entries(journals)
    standing = [j for j in journals if j['state'] == 'POSTED' and j['id'] not in undone]
    return any(twins(bank, invoice) for bank in rule_booked(service, c, company, standing))


def recorded_twice(service, c, company, entry, standing):
    """Would bringing this entry back repeat a refund, or money already booked from the other side?"""
    rows = {t['id']: t for t in service.db.list(c, company, 'transaction')}
    if entry.get('refund_of'):
        refunds = sum(rows[j['transaction_id']]['gross'] for j in [entry, *standing] if j.get('refund_of') == entry['refund_of'])
        return refunds > rows[entry['refund_of']]['gross'] or not any(j.get('transaction_id') == entry['refund_of'] for j in standing)
    back = rows.get(entry.get('transaction_id'))
    if back and back['kind'] == 'invoice':
        return any(twins(bank, back) for bank in rule_booked(service, c, company, standing))
    booked = [rows[j['transaction_id']] for j in standing if j.get('transaction_id') in rows]
    return any(twins(bank, t) for bank in rule_booked(service, c, company, [entry]) for t in booked if t['kind'] == 'invoice')


def template(rules, c, company, tx, candidate):
    service = rules.service
    nature = tx['bank_nature']['value']
    amount = tx['gross']
    detail = tx.get('bank_detail', {})
    metadata = {}
    review = DomainError('BANK_REVIEW', {'invoice_settlement': '거래처 대금과 연결해 주세요.',
                         'own_transfer': '회사 계좌 사이 이체를 확인해 주세요.'}.get(nature, '전문 검토 필요'))
    if (nature in COMMON and nature not in ONE_DAY_ACCOUNTS) or tx.get('bank_fee'):
        raise review
    if nature != 'owner_related' and open_invoice(service, c, company, tx):
        raise DomainError('INVOICE_OPEN', '이 거래처에 정산하지 않은 계산서가 있습니다. 먼저 계산서와 연결해 주세요.')
    evidence = list(tx['evidence_ids'])
    if detail:
        evidence.append(detail['evidence_id'])
    debit, credit = [], []
    match nature:
        case 'wage':
            p = payroll(service.db, c, company, tx)
            metadata['payroll_id'] = p['id']
            metadata['payroll_hash'] = digest(p)
            debit.append(('payroll_expense', p['gross']))
            credit.extend([('withholding_payable', p['income_tax']), ('local_withholding_payable', p['local_income_tax']),
                           ('other_payable', p['employee_insurance'])])
        case 'card_bill':
            ids = detail.get('statement_plan_ids')
            metadata['card_instrument'] = card_bill(service, c, company, tx, ids)
            metadata['bank_card_plans'] = ids
        case 'withholding_tax' | 'social_insurance':
            tax = nature == 'withholding_tax'
            fields = ('income_tax', 'local_income_tax') if tax else ('employee', 'company_share')
            if not all(k in detail for k in fields) or sum(detail[k] for k in fields) != amount:
                raise DomainError('SPLIT_REQUIRED', '소득세와 지방소득세 내역이 필요합니다.' if tax else '직원과 회사의 부담액을 나눈 자료가 필요합니다.')
            accounts = ('withholding_payable', 'local_withholding_payable') if tax else ('other_payable', 'social_insurance_expense')
            debit.extend((a, detail[k]) for a, k in zip(accounts, fields))
        case 'card_refund':
            if not detail.get('original_id'):
                raise DomainError('ORIGINAL_REQUIRED', '취소한 카드 사용 내역을 연결해 주세요.')
            metadata['refund_of'] = detail['original_id']
        case 'interest_income':
            withheld = detail.get('withheld', 0)
            debit.append(('tax_receivable', withheld))
            credit.append(('interest_income', amount + withheld))
    try:
        rule, fingerprint = rules.select(c, company, tx, candidate)
    except DomainError as error:
        if nature in ONE_DAY_ACCOUNTS and error.code == 'BANK_RULE_COUNT':
            raise review from error
        raise
    account = rule['spec']['account']
    if metadata:
        journals = service.db.list(c, company, 'journal')
        undone = reversed_entries(journals)
        standing = [j for j in journals if j['state'] == 'POSTED' and j['id'] not in undone]
        if reuses(metadata, standing):
            raise DomainError('BANK_REUSED', '이미 장부에 반영한 자료입니다.')
        if nature == 'card_refund':
            original = metadata['refund_of']
            used = sum(l['amount'] for j in standing if j.get('refund_of') == original for l in j['lines'] if l['account'] == 'cash')
            if not any(j.get('transaction_id') == original and j.get('policy_id') and j['event_date'] <= tx['event_date']
                       and any(l['account'] == account and l['side'] == 'debit' and l['amount'] >= used + amount for l in j['lines'])
                       for j in standing) or service.db.active_transaction(c, company, original)['bank_nature']['value'] != 'debit_card':
                raise DomainError('REFUND_MISMATCH', '원래 카드 결제 내역과 환불액을 확인해 주세요.')
    if tx['direction'] == 'payment':
        if not debit:
            debit.append((account, amount))
        credit.append(('cash', amount))
    else:
        debit.insert(0, ('cash', amount))
        if not credit:
            credit.append((account, amount))
    lines = [dict(account=a, side=side, amount=n) for side, entries in [('debit', debit), ('credit', credit)]
             for a, n in entries if n]
    return dict(lines=lines, policy_id=rule['id'], bank_basis=fingerprint,
                evidence_ids=sorted(set(evidence)), **metadata)
