"""Read-only duplicate review. A source event is evidence, not proof of posting."""
from collections import defaultdict
from decimal import Decimal
import unicodedata

from .accounts import EXPENSE_ACCOUNTS
from .casework import normalized_id
from .notion_finance_ingest import NS_APPROVAL


def _name(value):
    return ''.join(unicodedata.normalize('NFKC', value or '').casefold().split())


def _ledger(db, c, company):
    approvals = defaultdict(set)
    for ref, ident in c.execute('SELECT external_id,object_id FROM external_ids WHERE company_id=? AND namespace=?',
                                (company, NS_APPROVAL)):
        approvals[ident].add(ref)
    transactions = db.list(c, company, 'transaction')
    for kind, direction in (('bank', 'payment'), ('invoice', 'purchase')):
        for tx in transactions:
            if tx['kind'] != kind or tx['currency'] != 'KRW' or tx['direction'] == 'sale':
                continue
            gross = tx['gross'] if tx['direction'] == direction else -tx['gross']
            yield {'kind': kind, 'id': tx['id'], 'date': tx['event_date'], 'gross': gross,
                   'description': tx['counterparty'], 'refs': approvals[tx['id']]}

    purchases = EXPENSE_ACCOUNTS | {'inventory', 'fixed_asset', 'prepaid_expense'}
    for journal in db.list(c, company, 'journal'):
        # The transaction already represents its posted journal; don't spend it twice.
        if journal['state'] != 'POSTED' or journal.get('transaction_id'):
            continue
        lines = journal['lines']
        if not any(line['account'] in purchases for line in lines):
            continue
        gross = sum(line['amount'] * (1 if line['side'] == 'debit' else -1)
                    for line in lines if line['account'] in purchases | {'vat_input'})
        yield {'kind': 'journal', 'id': journal['id'], 'date': journal['event_date'],
               'gross': gross, 'description': journal['description'], 'refs': set()}

    for event in db.list(c, company, 'economic_event'):
        if event['kind'] != 'card' or event.get('lifecycle') != 'CURRENT':
            continue
        values = event['values']
        if values.get('currency') == 'KRW' and values.get('gross'):
            yield {**values, 'kind': 'card', 'id': event['id'], 'description': event['display_counterparty'],
                   'refs': {values.get('reference')}, 'documents': event['document_ids'],
                   'conflict': 'SOURCE_IDENTITY_CONFLICT' in event['issues']}


def match_cards(rows, ledger):
    """Rank all claims before assigning a record, independently of file order."""
    by_day, by_ref = defaultdict(list), defaultdict(list)
    for item in ledger:
        amount = Decimal(item['gross'])
        by_day[item['date'][:10], amount].append(item)
        for ref in item['refs']:
            if ref:
                by_ref[ref, amount].append(item)

    results, claims = [], defaultdict(list)
    for index, row in enumerate(rows):
        v = row['values']
        matches = []
        result = {'row': row['row'], 'sheet': row.get('sheet'), 'status': 'NOT_FOUND',
                  'candidates': matches, 'review_required': True}
        results.append(result)
        amount = Decimal(v['gross'])
        if not amount or v.get('currency') not in (None, 'KRW'):
            continue
        ref = v.get('reference')
        candidates = by_ref[ref, amount] + by_day[v['date'][:10], amount]
        seen, proofs = set(), defaultdict(list)
        for item in candidates:
            if item['id'] in seen or row.get('document_id') in item.get('documents', ()):
                continue
            seen.add(item['id'])
            candidate = {'kind': item['kind'], 'id': item['id']}
            matches.append(candidate)
            result['status'] = 'AMBIGUOUS'
            if item.get('conflict') or row.get('validation', 'NORMALIZED') != 'NORMALIZED':
                continue
            if item['kind'] == 'card':
                if ref and item.get('reference') and ref != item['reference']:
                    continue
                if v.get('card') and item.get('card') and normalized_id(v['card']) != normalized_id(item['card']):
                    continue
            if ref and ref in item['refs']:
                proofs[0].append(candidate)
            elif _name(v.get('description')) and _name(v['description']) == _name(item['description']):
                proofs[('bank', 'invoice', 'journal', 'card').index(item['kind']) + 1].append(candidate)
        if proofs:
            rank = min(proofs)
            for candidate in proofs[rank]:
                claims[candidate['id']].append((rank, index, candidate, len(proofs[rank])))

    for contenders in claims.values():
        rank = min(entry[0] for entry in contenders)
        winners = [entry for entry in contenders if entry[0] == rank]
        if len(winners) == 1 and winners[0][3] == 1:
            _, index, candidate, _ = winners[0]
            results[index].update(status='ALREADY_RECORDED', matched=candidate, review_required=False)
    return results


def review_cards(db, c, company, rows):
    return match_cards(rows, _ledger(db, c, company))
