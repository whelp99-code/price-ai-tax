"""Reviewed, company-scoped rules for unallocated cash movements."""
from datetime import date
from typing import Annotated, Literal
from pydantic import Field, StrictInt, model_validator
from .accounts import AccountCode, EXPENSE_ACCOUNTS
from .auth import Actor
from .autopolicies import ReviewedRules
from .bank_entries import PAYMENTS, RECEIPTS, group_key
from .casework import normalized_id
from .db import DomainError, digest
from .models import Text
from .upload_models import UploadInput


FIXED = {'card_bill': 'card_payable', 'wage': 'payroll_expense', 'vat': 'vat_payable',
         'withholding_tax': 'withholding_payable', 'social_insurance': 'social_insurance_expense',
         'interest_income': 'interest_income', 'tax_refund': 'tax_receivable'}


class BankRule(UploadInput):
    name: Text
    direction: Literal['payment', 'receipt']
    nature: Text
    party: Text | None
    memo_contains: Text | None = None
    amount_limit: Annotated[StrictInt, Field(gt=0, le=1_000_000_000_000)]
    account: AccountCode
    effective_from: date
    effective_to: date
    authority_ids: Annotated[list[Text], Field(min_length=1, max_length=20)]

    @model_validator(mode='after')
    def conditions(self):
        owner = self.nature == 'owner_related'
        if not owner and self.nature not in (PAYMENTS if self.direction == 'payment' else RECEIPTS):
            raise ValueError('입출금 방향과 거래 종류를 확인하세요.')
        if not normalized_id(self.party or '') and (self.party is not None or self.nature not in {*FIXED, 'bank_fee'}):
            raise ValueError('상대방을 확인하세요.')
        if owner and self.effective_from != self.effective_to:
            raise ValueError('대표와 오간 돈은 하루씩 검토하세요.')
        allowed = {'owner_loan', 'owner_advance'} if owner else {FIXED[self.nature]} if self.nature in FIXED else EXPENSE_ACCOUNTS - {
            'payroll_expense', 'social_insurance_expense', 'depreciation_expense', 'asset_disposal_loss', 'cost_of_sales'}
        if self.account not in allowed or self.effective_from > self.effective_to:
            raise ValueError('규칙의 계정과 적용기간을 확인하세요.')
        if len(set(self.authority_ids)) != len(self.authority_ids):
            raise ValueError('근거가 중복되었습니다.')
        return self


def matches(spec, tx):
    party, direction, memo = group_key(tx)
    return (direction == spec['direction'] and tx['bank_nature']['value'] == spec['nature']
            and (spec['party'] is None or normalized_id(spec['party']) == party)
            and ' '.join((spec['memo_contains'] or '').casefold().split()) in memo
            and tx['gross'] <= spec['amount_limit']
            and spec['effective_from'] <= tx['event_date'] <= spec['effective_to'])


class BankRules(ReviewedRules):
    kind = 'bank_rule'
    audit_prefix = 'bank_rule'
    spec_model = BankRule

    def _proposal(self, c, company, policy, event_id):
        tx = self.db.active_transaction(c, company, event_id)
        self.service._locked(c, company, tx['event_date'])
        result = self.service._assessment(c, company, tx, candidate=policy)
        if not result['lines'] or result.get('bank_basis', {}).get('policy_id') != policy['id']:
            raise DomainError('POLICY_SOURCE_SCOPE', '규칙과 일치하는 원본 및 확인 자료가 필요합니다.')
        return {'lines': result['lines'], 'input_hash': digest([tx, result, policy['spec']])}

    def select(self, c, company, tx, candidate):
        rules = [candidate] if candidate else [p for p in self.db.list(c, company, self.kind) if p['state'] == 'ACTIVE']
        found = [p for p in rules if matches(p['spec'], tx)]
        if len(found) != 1:
            raise DomainError('BANK_RULE_COUNT', '여러 규칙이 겹칩니다.' if found else '일치하는 승인 규칙이 없습니다.')
        rule = found[0]
        if not candidate:
            if rule['review_hash'] != digest(rule['spec']) or not rule['truth_cases']:
                raise DomainError('POLICY_INACTIVE', '규칙을 다시 검토해야 합니다.')
            self.auth.guard(c, Actor(rule['reviewed_by'], 'reviewer'), company, ('reviewer',))
            self.auth.guard(c, Actor(rule['activated_by'], 'owner'), company, ('owner',))
        refs = self._authorities(c, company, rule, tx['event_date'])
        return rule, digest([rule, refs])

    def execute(self, actor, company, ident, action):
        if not self.posting_enabled:
            raise DomainError('POLICY_EXECUTION_NOT_RELEASED', '규칙으로 장부에 자동 반영하는 기능은 꺼져 있습니다.', 403)
        with self.db.transaction() as c:
            self.auth.guard(c, actor, company, ('owner', 'preparer'))
            j = self.db.get(c, company, 'journal', ident)
            if j['state'] != 'VALIDATED' or not j.get('bank_basis'):
                raise DomainError('POLICY_STATE', '검증된 통장 초안이 필요합니다.')
            self.service._journal_valid(c, company, j)
            rule = self.db.get(c, company, self.kind, j['policy_id'])
            if rule['reviewed_by'] in self.service._journal_contributors(c, company, j):
                raise DomainError('SELF_APPROVAL', '거래에 참여하지 않은 검토자가 필요합니다.', 403)
            posted = self.db.replace(c, company, 'journal', ident, {**j, 'state': 'POSTED',
                'authorization_kind': 'APPROVED_BANK_RULE'}, action.expected_revision)
            for case in self.db.list(c, company, 'case'):
                if case.get('journal_id') == ident and case['state'] == 'PROPOSED':
                    self.db.replace(c, company, 'case', case['id'], {**case, 'state': 'CLOSED'}, case['revision'])
            self.db.audit(c, company, actor.id, 'journal.bank_rule_posted', ident,
                          {'policy_id': rule['id'], 'hash': j['bank_basis'], 'reason': action.reason})
            return posted
