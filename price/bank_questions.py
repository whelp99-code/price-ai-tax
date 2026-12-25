"""Owner questions expose labels, not the internal nature vocabulary."""
from pydantic import Field, StrictInt

from .bank_entries import NatureAnswer, answer_in, choices, group_key, suggestion
from .db import DomainError
from .models import Input, Text


class SelectedRow(Input):
    id: Text
    expected_revision: StrictInt = Field(gt=0)


class GroupAnswer(Input):
    rows: list[SelectedRow] = Field(min_length=1)
    answer: Text


def labels(direction):
    # Leave specialist distinctions to review rather than infer them from a broad answer.
    specialist = {'withholding_tax', 'vat', 'other_tax', 'tax_refund'}
    return {('보험사에 낸 돈' if key == 'insurance' else label): key
            for key, label in choices(direction).items() if key not in specialist}


def groups(service, c, company):
    db = service.db
    handled = {a['bank_id'] for a in db.list(c, company, 'allocation')}
    handled.update(j.get('transaction_id') for j in db.list(c, company, 'journal') if j['state'] == 'POSTED')
    buckets = {}
    for tx in db.list(c, company, 'transaction'):
        if tx['kind'] == 'bank' and tx['currency'] == 'KRW':
            buckets.setdefault(group_key(tx), []).append(tx)
    result = []
    for history in buckets.values():
        pending = []
        for tx in history:
            if tx.get('bank_nature') or tx['id'] in handled:
                continue
            try:
                service._locked(c, company, tx['event_date'])
            except DomainError as error:
                if error.code in ('PERIOD_LOCKED', 'BEFORE_OPENING_DATE'):
                    continue
                raise
            pending.append(tx)
        if not pending:
            continue
        hint = suggestion(pending[0], history)
        options = labels(pending[0]['direction'])
        if not hint['mixed']:
            hint = suggestion(pending[0], [t for t in history if t.get('bank_nature', {}).get('origin') == 'owner'])
        selected = next((label for label, key in options.items() if key == hint['value']), None)
        for batch in ([[tx] for tx in pending] if hint['mixed'] else [pending]):
            rows = [dict(id=t['id'], expected_revision=t['revision'], date=t['event_date'], amount=t['gross'])
                    for t in sorted(batch, key=lambda t: -t['gross'])]
            result.append(dict(party=batch[0]['counterparty'], direction=batch[0]['direction'],
                               count=len(rows), total=sum(row['amount'] for row in rows), rows=rows,
                               choices=list(options), suggestion=selected, reason=hint['reason'] if selected else ''))
    return sorted(result, key=lambda group: -group['total'])


def save_group(service, actor, company, data: GroupAnswer):
    with service.db.transaction() as c:
        service.auth.guard(c, actor, company, ('owner',))
        ids = {row.id for row in data.rows}
        group = next((g for g in groups(service, c, company) if ids <= {r['id'] for r in g['rows']}), None)
        if group is None or len(ids) != len(data.rows):
            raise DomainError('BANK_GROUP_CHANGED', '거래 목록이 달라졌습니다. 다시 확인해 주세요.')
        value = labels(group['direction']).get(data.answer)
        if not value:
            raise DomainError('BANK_CHOICE', '목록에서 답을 골라 주세요.', 422)
        for row in data.rows:
            answer_in(service, c, actor, company, row.id,
                      NatureAnswer(value=value, expected_revision=row.expected_revision))
        return {'saved': len(ids), 'needs_review': value in ('unknown', 'owner_related')}
