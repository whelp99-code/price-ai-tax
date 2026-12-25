"""Present the period gate and statement qualifications without changing either."""
from calendar import monthrange
from datetime import date
from typing import TypedDict

from .db import DomainError
from .financial_statements import FinancialStatements


REASONS = {
    'NO_PERIOD': ('마감 기간 미등록', '외부 검토자', '이 달의 마감 기간과 필요한 자료를 등록하세요.'),
    'OPENING_UNREVIEWED': ('시작 잔액 확인 전', '외부 검토자', '이전 장부와 시작 잔액을 대조하세요.'),
    'SOURCES_UNCONFIRMED': ('수집을 확인하지 않은 자료', '대표', '빠진 기간이 없는지 확인하고 원본을 올려 주세요.'),
    'UNDECLARED_SOURCES': ('수집 목록에 없는 자료', '외부 검토자', '마감에 포함할 자료 목록을 확인하세요.'),
    'BANK_PURPOSE': ('용도를 확인할 통장 거래', '대표', '입출금 이유를 확인해 답변하거나 근거 자료를 올려 주세요.'),
    'BANK': ('장부에 반영하지 않은 통장 거래', '외부 검토자', '입출금과 연결된 거래를 대조하세요.'),
    'INVOICE': ('장부에 반영하지 않은 계산서', '외부 검토자', '계산서와 거래를 대조하고 장부 반영을 검토하세요.'),
    'PENDING_JOURNAL': ('확정을 기다리는 장부 초안', '외부 검토자', '원본과 초안을 비교하고 승인 여부를 판단하세요.'),
    'OPEN_CASE': ('해결하지 않은 거래 검토', '외부 검토자', '질문과 답변을 검토하고 필요한 사실을 확인하세요.'),
    'AUDIT_INVALID': ('변경 기록 불일치', '외부 검토자', '관리자와 함께 변경 기록을 대조하세요.'),
    'UNRESOLVED_SOURCE_DOCUMENT': ('읽지 못한 자료', '대표', '날짜와 금액이 보이는 원본을 다시 올려 주세요.'),
    'UNLINKED_SOURCE_RECORD': ('거래와 연결되지 않은 자료', '앱', '원본에서 일치하는 거래를 찾습니다.'),
    'UNACCOUNTED_SOURCE_EVENT': ('장부 반영 전인 원본 내역', '외부 검토자', '원본과 장부의 연결을 검토하세요.'),
    'REPORT_PERIOD_NOT_CLOSED': ('마감 전인 기간', '외부 검토자', '다른 확인 사항을 처리한 뒤 기간을 마감하세요.'),
    'OPENING_BALANCE_NOT_VERIFIED': ('이전 장부 잔액 미반영', '외부 검토자', '이전 결산 자료를 확인하고 시작 잔액을 반영하세요.'),
}


class Coverage(TypedDict):
    opening_reviewed: bool
    sources_confirmed: list[str]
    required_sources: list[str]


def monthly(svc, c, actor, company, month):
    try:
        start = date.fromisoformat(month + '-01')
        if start.isoformat() != month + '-01':
            raise ValueError
    except ValueError as exc:
        raise DomainError('PERIOD_RANGE', '연도와 달을 확인해 주세요.', 422) from exc
    end = start.replace(day=monthrange(start.year, start.month)[1])
    report = FinancialStatements(svc).build(actor, company, start, end, snapshot=c)
    span = report['period']
    periods = [p for p in svc.db.list(c, company, 'period')
               if p['start'] <= span['start'] and p['end'] >= span['end']]
    period = min(periods, key=lambda p: (date.fromisoformat(p['end']) - date.fromisoformat(p['start'])),
                 default=None)
    txs = {t['id']: t for t in svc.db.list(c, company, 'transaction')
           if span['start'] <= t['event_date'] <= span['end']}
    basis: Coverage = period or {'opening_reviewed': False, 'sources_confirmed': [],
                       'required_sources': sorted({t['source'] for t in txs.values()})}
    gate = svc._readiness(c, company, {**basis, **span})
    issues = list(gate['blockers'])
    if not period:
        issues.append({'code': 'NO_PERIOD', 'message': '등록된 마감 기간이 없습니다.'})
    seen = {(b['code'], b.get('id')) for b in issues}
    issues.extend(b for b in report['blockers'] if (b['code'], b.get('id')) not in seen)
    journals = {j['id']: j for j in svc.db.list(c, company, 'journal')}
    cases = {x['id']: x for x in svc.db.list(c, company, 'case')}
    records = {x['id']: x['values'] for x in svc.db.list(c, company, 'source_record')}
    groups = {}
    items = []
    for issue in issues:
        code, ident = issue['code'], issue.get('id', '')
        journal = journals.get(ident, {})
        tx = txs.get(ident) or txs.get((journal or cases.get(ident, {})).get('transaction_id'), {})
        amount = tx.get('gross', records.get(ident, {}).get('gross'))
        if isinstance(amount, str) and amount.removeprefix('-').isdecimal():
            amount = int(amount)
        if journal and not tx:
            amount = sum(l['amount'] for l in journal['lines'] if l['side'] == 'debit')
        currency = tx.get('currency', 'KRW')
        if type(amount) is not int:
            amount = None
        if code == 'UNPOSTED_TRANSACTION':
            code = 'INVOICE' if tx['kind'] == 'invoice' else 'BANK' if tx['business_purpose'] or tx.get('bank_nature') else 'BANK_PURPOSE'
        label, who, step = REASONS.get(code, (issue['message'], '외부 검토자', '원본과 해당 장부 기록을 대조하세요.'))
        group = groups.setdefault((code, currency), dict(label=label, who=who, step=step,
                                  currency=currency, count=0, amount=0))
        count = issue.get('pending_entries', 1)
        if code == 'SOURCES_UNCONFIRMED':
            count = len(set(basis['required_sources']) - set(basis['sources_confirmed']))
        if code == 'UNDECLARED_SOURCES':
            count = len({t['source'] for t in txs.values()} - set(basis['required_sources']))
        group['count'] += count
        group['amount'] = None if amount is None or group['amount'] is None else group['amount'] + amount
        items.append((label, who, step, ident, issue['message'], currency, amount))
    pending = {b['id'] for b in gate['blockers'] if b['code'] == 'UNPOSTED_TRANSACTION'}
    summary = dict(month=month, total=len(txs), recorded=len(txs)-len(pending),
                   confirmed=len(basis['sources_confirmed']), required=len(basis['required_sources']),
                   finished=bool(period and period['closed'] and gate['ready'] and not issues),
                   groups=list(groups.values()))
    return summary, report, items, list(txs.values()), [journals[i] for i in report['journal_ids']]
