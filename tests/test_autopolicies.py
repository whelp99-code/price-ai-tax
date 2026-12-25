from __future__ import annotations
import time
from concurrent.futures import ThreadPoolExecutor
import pytest
from price.autopolicies import PolicyEngine,PolicyInput,PolicyReview,PolicyTruthCase,PolicyAction
from price.models import AuthorityInput
from price.db import DomainError
from price.auth import Actor
from test_casework import setup_sources,invoice,answer
from price.bank_entries import NatureAnswer, BankDetail, record_detail, suggestion, answer_in
from price.bank_rules import BankRule, BankRules
from price.financial_statements import FinancialStatements
from datetime import date

EXPECTED=[{'account':'expense','side':'debit','amount':1000},{'account':'vat_input','side':'debit','amount':100},{'account':'payable','side':'credit','amount':1100}]


def prepared(w,*,enabled=False):
    work=setup_sources(w);event=invoice(work,w)
    answer(work,w,event,'business_use','business');answer(work,w,event,'use_type','operations',key='policy-purpose-01')
    authority=w.svc.add_authority(w.owner,w.company,AuthorityInput(title='SYNTHETIC policy test, not tax advice',url='https://www.law.go.kr',effective_from='2020-01-01',effective_to='2099-12-31',excerpt='Synthetic fixture; not an asserted legal source or professional signoff.',kind='sample'))
    authority=w.svc.review_authority(w.reviewer,w.company,authority['id'],authority['revision'],'synthetic fixture review')
    engine=PolicyEngine(w.svc,posting_enabled=enabled)
    policy=engine.create(w.owner,w.company,PolicyInput(name='Synthetic narrow supplier purchase',direction='purchase',counterparties=['1111111111'],use_type='operations',tax_category='standard',deductible=True,amount_limit=10000,effective_from='2026-01-01',effective_to='2026-12-31',authority_ids=[authority['id']]))
    return engine,policy,event,work


def activated(w,*,enabled=False):
    engine,policy,event,work=prepared(w,enabled=enabled)
    policy=engine.review(w.reviewer,w.company,policy['id'],PolicyReview(expected_revision=policy['revision'],cases=[PolicyTruthCase(event_id=event['id'],expected_lines=EXPECTED)],reason='independent fixture comparison'))
    policy=engine.activate(w.owner,w.company,policy['id'],PolicyAction(expected_revision=policy['revision'],reason='synthetic validation only'))
    return engine,policy,event,work


def test_unreviewed_policy_cannot_activate(w):
    engine,policy,event,_=prepared(w)
    with pytest.raises(DomainError):engine.activate(w.owner,w.company,policy['id'],PolicyAction(expected_revision=policy['revision'],reason='must not bypass'))


def test_wrong_independent_truth_rejects_policy(w):
    engine,policy,event,_=prepared(w)
    wrong=[{**x,'amount':x['amount']+1} for x in EXPECTED]
    with pytest.raises(DomainError) as err:engine.review(w.reviewer,w.company,policy['id'],PolicyReview(expected_revision=policy['revision'],cases=[PolicyTruthCase(event_id=event['id'],expected_lines=wrong)],reason='must fail'))
    assert err.value.code=='POLICY_TRUTH_MISMATCH'


def test_default_runtime_never_enables_posting(w):
    engine,policy,event,_=activated(w)
    auth=engine.evaluate(w.owner,w.company,policy['id'],event['id'])
    with pytest.raises(DomainError) as err:engine.execute(w.owner,w.company,auth['id'])
    assert err.value.code=='POLICY_EXECUTION_NOT_RELEASED'
    with w.db.connect() as c:assert not w.db.list(c,w.company,'journal')


def test_isolated_enabled_executor_uses_authorization_once(w):
    engine,policy,event,_=activated(w,enabled=True)
    auth=engine.evaluate(w.owner,w.company,policy['id'],event['id'])
    result=engine.execute(w.owner,w.company,auth['id'])
    repeated=engine.execute(w.owner,w.company,auth['id'])
    assert result['id']==repeated['id'] and result['state']=='POSTED'
    assert result['approved_by'] is None and result['authorization_kind']=='APPROVED_POLICY'
    assert result['lines']==EXPECTED
    with w.db.connect() as c:
        assert len(w.db.list(c,w.company,'journal'))==1
        assert w.db.verify_audit(c,w.company)['valid']
        with pytest.raises(Exception):c.execute("DELETE FROM objects WHERE company_id=? AND kind='journal'",(w.company,))


def test_fact_change_invalidates_unused_authorization(w):
    engine,policy,event,work=activated(w,enabled=True);auth=engine.evaluate(w.owner,w.company,policy['id'],event['id'])
    answer(work,w,event,'business_use','personal',key='change-policy-facts',expected_fact_revision=1)
    with pytest.raises(DomainError):engine.execute(w.owner,w.company,auth['id'])
    with w.db.connect() as c:assert not w.db.list(c,w.company,'journal')


def test_policy_revocation_blocks_pending_authorization(w):
    engine,policy,event,_=activated(w,enabled=True);auth=engine.evaluate(w.owner,w.company,policy['id'],event['id'])
    result=engine.revoke(w.reviewer,w.company,policy['id'],PolicyAction(expected_revision=policy['revision'],reason='suspend policy'))
    assert not result['posted_records_changed']
    with pytest.raises(DomainError):engine.execute(w.owner,w.company,auth['id'])


def test_revoked_reviewer_role_invalidates_policy_execution(w):
    engine,policy,event,_=activated(w,enabled=True);auth=engine.evaluate(w.owner,w.company,policy['id'],event['id'])
    with w.db.transaction() as c:c.execute('DELETE FROM memberships WHERE user_id=? AND company_id=?',(w.reviewer.id,w.company))
    with pytest.raises(DomainError):engine.execute(w.owner,w.company,auth['id'])


def test_worker_cannot_become_policy_executor(w):
    engine,policy,event,_=activated(w,enabled=True);auth=engine.evaluate(w.owner,w.company,policy['id'],event['id'])
    with pytest.raises(DomainError) as err:engine.execute(Actor('worker','worker',worker=True),w.company,auth['id'])
    assert err.value.code=='WORKER_FORBIDDEN'


def test_concurrent_execution_conserves_single_ledger_effect(w):
    engine,policy,event,_=activated(w,enabled=True);auth=engine.evaluate(w.owner,w.company,policy['id'],event['id'])
    with ThreadPoolExecutor(max_workers=2) as pool:results=list(pool.map(lambda _:engine.execute(w.owner,w.company,auth['id']),[1,2]))
    assert results[0]['id']==results[1]['id']


def test_posted_policy_revocation_produces_impact_not_rollback(w):
    engine,policy,event,_=activated(w,enabled=True);auth=engine.evaluate(w.owner,w.company,policy['id'],event['id']);j=engine.execute(w.owner,w.company,auth['id'])
    impact=engine.revoke(w.reviewer,w.company,policy['id'],PolicyAction(expected_revision=policy['revision'],reason='recheck prior effects'))
    assert impact['posted_review_ids']==[j['id']]
    assert w.svc.get_object(w.owner,w.company,'journal',j['id'])==j


def test_duplicate_truth_case_does_not_inflate_validation(w):
    engine,policy,event,_=prepared(w);case=PolicyTruthCase(event_id=event['id'],expected_lines=EXPECTED)
    with pytest.raises(DomainError) as err:engine.review(w.reviewer,w.company,policy['id'],PolicyReview(expected_revision=policy['revision'],cases=[case,case],reason='duplicate is not separate validation'))
    assert err.value.code=='POLICY_TRUTH_DUPLICATE'


def test_other_company_cannot_use_posting_authorization(w):
    engine,policy,event,_=activated(w,enabled=True);auth=engine.evaluate(w.owner,w.company,policy['id'],event['id'])
    with pytest.raises(DomainError):engine.execute(w.other_owner,w.company,auth['id'])


def bank(w, nature, actor=None, **details):
    direction = 'receipt' if nature in ('interest_income', 'tax_refund', 'card_refund') else 'payment'
    tx = w.tx(kind='bank', direction=direction, net=1100, tax=0, business_purpose='')
    tx = w.svc.record_bank_nature(actor or w.owner, w.company, tx['id'], NatureAnswer(expected_revision=1, value=nature))
    if details:
        tx = record_detail(w.svc, w.preparer, w.company, tx['id'],
                           BankDetail(expected_revision=2, evidence_id=w.evidence, **details))
    return tx


def entry(account, side, amount=1100):
    return dict(account=account, side=side, amount=amount)


def activate_bank(w, tx, account, expected=None):
    engine = BankRules(w.svc)
    authority = w.svc.add_authority(w.owner, w.company, AuthorityInput.model_validate(dict(
        title='Synthetic bank review', url='https://www.law.go.kr', effective_from='2020-01-01',
        effective_to='2099-12-31', excerpt='Synthetic example only, not professional signoff.', kind='sample')))
    w.svc.review_authority(w.reviewer, w.company, authority['id'], 1, 'synthetic authority')
    rule = engine.create(w.owner, w.company, dict(name='synthetic', nature=tx['bank_nature']['value'],
        direction=tx['direction'], party=tx['counterparty'], account=account, amount_limit=1200,
        effective_from='2026-01-01', effective_to='2026-12-31', authority_ids=[authority['id']]))
    dr, cr = (account, 'cash') if tx['direction'] == 'payment' else ('cash', account)
    case = PolicyTruthCase.model_validate(dict(event_id=tx['id'], expected_lines=expected or [entry(dr, 'debit'), entry(cr, 'credit')]))
    engine.review(w.reviewer, w.company, rule['id'], PolicyReview(expected_revision=1, cases=[case], reason='synthetic truth'))
    return engine.activate(w.owner, w.company, rule['id'], PolicyAction(expected_revision=2, reason='trial'))


@pytest.mark.parametrize('nature,account', [
    ('debit_card', 'supplies_expense'), ('insurance', 'insurance_expense'), ('bank_fee', 'commission_expense'),
    ('utilities_rent', 'building_expense'), ('other_tax', 'taxes_dues_expense'), ('vat', 'vat_payable'),
    ('tax_refund', 'tax_receivable'), ('interest_income', 'interest_income')])
def test_bank_rule_only_drafts_after_activation(w, nature, account):
    tx = bank(w, nature)
    assert w.analyze(tx)['journal'] is None
    rule = activate_bank(w, tx, account)
    j = w.analyze(tx)['journal']
    assert j['state'] == 'VALIDATED' and j['policy_id'] == rule['id']
    assert {x['account'] for x in j['lines']} == {account, 'cash'}


@pytest.mark.parametrize('nature,reason', [
    ('unknown', '전문 검토'), ('owner_related', '전문 검토'), ('own_transfer', '회사 계좌'),
    ('invoice_settlement', '거래처'), ('wage', '급여대장'), ('card_bill', '카드 사용 내역'),
    ('card_refund', '취소한 카드'), ('social_insurance', '부담액'), ('withholding_tax', '지방소득세')])
def test_bank_missing_basis_stays_open(w, nature, reason):
    result = w.analyze(bank(w, nature))
    assert result['journal'] is None and reason in result['case']['blockers'][0]


def test_bank_wage_validates_cash_not_gross_and_rechecks_payroll(w):
    tx = bank(w, 'wage')
    with w.db.transaction() as c:
        p = w.db.create(c, w.company, 'payroll_record', dict(paid_on=tx['event_date'], person_key=tx['counterparty'],
            gross=1400, income_tax=100, local_income_tax=10, employee_insurance=190, net=1100,
            document_id='synthetic-register', validation='NORMALIZED'))
    expected = [entry('payroll_expense', 'debit', 1400), entry('withholding_payable', 'credit', 100),
                entry('local_withholding_payable', 'credit', 10), entry('other_payable', 'credit', 190), entry('cash', 'credit')]
    activate_bank(w, tx, 'payroll_expense', expected)
    j = w.analyze(tx)['journal']
    assert j['lines'] == expected
    with w.db.transaction() as c:
        w.db.replace(c, w.company, 'payroll_record', p['id'], {**p, 'gross': 1401}, 1)
    with pytest.raises(DomainError, match='필수 사실'):
        w.svc.transition_journal(w.reviewer, w.company, j['id'], 'approve', j['revision'])


@pytest.mark.parametrize('nature,account,detail,expected', [
    ('withholding_tax', 'withholding_payable', dict(income_tax=1000, local_income_tax=100),
     [entry('withholding_payable', 'debit', 1000), entry('local_withholding_payable', 'debit', 100), entry('cash', 'credit')]),
    ('social_insurance', 'social_insurance_expense', dict(employee=400, company_share=700),
     [entry('other_payable', 'debit', 400), entry('social_insurance_expense', 'debit', 700), entry('cash', 'credit')]),
    ('interest_income', 'interest_income', dict(withheld=200),
     [entry('cash', 'debit'), entry('tax_receivable', 'debit', 200), entry('interest_income', 'credit', 1300)])])
def test_bank_split_requires_documented_amounts(w, nature, account, detail, expected):
    tx = bank(w, nature, **detail)
    activate_bank(w, tx, account, expected)
    assert w.analyze(tx)['journal']['lines'] == expected


def test_bank_card_bill_relies_on_posted_charge(w):
    from tests.test_card_books import charge
    _, plan, _, _ = charge(w)
    tx = bank(w, 'card_bill', statement_plan_ids=[plan['id']])
    activate_bank(w, tx, 'card_payable')
    assert w.analyze(tx)['journal']['lines'] == [entry('card_payable', 'debit'), entry('cash', 'credit')]


def test_bank_refund_reverses_original_expense_in_statements(w):
    tx = bank(w, 'debit_card')
    activate_bank(w, tx, 'entertainment_expense')
    w.post(tx)
    report = FinancialStatements(w.svc).build(w.owner, w.company, date(2026, 1, 1), date(2026, 12, 31))
    statement = report['income_statement']
    assert isinstance(statement, dict) and statement['expenses'] == 1100
    refund = bank(w, 'card_refund', original_id=tx['id'])
    activate_bank(w, refund, 'entertainment_expense')
    assert w.post(refund)['lines'] == [entry('cash', 'debit'), entry('entertainment_expense', 'credit')]


def test_bank_ambiguous_and_revoked_rules_invalidate_cached_case(w):
    tx = bank(w, 'bank_fee')
    rules = [activate_bank(w, tx, 'commission_expense') for _ in range(2)]
    assert '겹칩니다' in w.analyze(tx)['case']['blockers'][0]
    engine = BankRules(w.svc)
    action = PolicyAction(expected_revision=3, reason='trial ended')
    engine.revoke(w.owner, w.company, rules[0]['id'], action)
    j = w.analyze(tx)['journal']
    engine.revoke(w.owner, w.company, rules[1]['id'], action)
    with pytest.raises(DomainError, match='필수 사실'):
        w.svc.transition_journal(w.reviewer, w.company, j['id'], 'approve', j['revision'])
    assert w.analyze(tx)['journal'] is None


def test_bank_answerer_cannot_approve(w):
    tx = bank(w, 'bank_fee', w.reviewer)
    activate_bank(w, tx, 'commission_expense')
    j = w.analyze(tx)['journal']
    with pytest.raises(DomainError) as exc:
        w.svc.transition_journal(w.reviewer, w.company, j['id'], 'approve', j['revision'])
    assert exc.value.code == 'SELF_APPROVAL'


def test_bank_posting_requires_explicit_executor(w):
    tx = bank(w, 'insurance')
    activate_bank(w, tx, 'insurance_expense')
    j = w.analyze(tx)['journal']
    action = PolicyAction(expected_revision=j['revision'], reason='isolated synthetic run')
    with pytest.raises(DomainError) as exc:
        BankRules(w.svc).execute(w.owner, w.company, j['id'], action)
    assert exc.value.code == 'POLICY_EXECUTION_NOT_RELEASED'
    assert BankRules(w.svc, posting_enabled=True).execute(w.owner, w.company, j['id'], action)['state'] == 'POSTED'


def test_bank_suggestion_requires_three_unanimous_answers(w):
    history = [bank(w, 'insurance') for _ in range(3)]
    tx = w.tx(kind='bank', direction='payment', net=1100, tax=0, business_purpose='')
    assert suggestion(tx, history[:2])['value'] is None
    assert suggestion(tx, history)['value'] == 'insurance'
    assert suggestion(tx, history + [bank(w, 'unknown')])['value'] is None
    assert 'bank_nature' not in w.svc.get_object(w.owner, w.company, 'transaction', tx['id'])


def test_stale_bank_answer_rolls_back_caller_transaction(w):
    first, second = [bank(w, 'unknown') for _ in range(2)]
    with pytest.raises(DomainError) as exc, w.db.transaction() as c:
        for row, revision in [(first, 2), (second, 1)]:
            answer_in(w.svc, c, w.owner, w.company, row['id'], NatureAnswer(expected_revision=revision, value='wage'))
    assert exc.value.code == 'STALE_VERSION'
    assert w.svc.get_object(w.owner, w.company, 'transaction', first['id'])['bank_nature']['value'] == 'unknown'


@pytest.mark.parametrize('nature,account,allowed', [('bank_fee', 'commission_expense', True), ('card_bill', 'card_payable', True),
                                                     ('debit_card', 'supplies_expense', False), ('other_tax', 'taxes_dues_expense', False)])
def test_only_a_nature_with_one_account_may_cover_every_party(nature, account, allowed):
    spec = dict(name='합성', direction='payment', nature=nature, party=None, account=account, amount_limit=1200,
                effective_from='2026-01-01', effective_to='2026-12-31', authority_ids=['a'])
    if allowed:
        assert BankRule(**spec).party is None
    else:
        with pytest.raises(ValueError, match='상대방'):
            BankRule(**spec)


@pytest.mark.parametrize('nature,account', [('owner_related', 'owner_loan'), ('invoice_settlement', 'payable')])
def test_unusual_money_needs_a_reviewed_rule_for_that_party_and_day(w, nature, account):
    tx = w.tx(kind='bank', direction='receipt', net=1100, tax=0, business_purpose='', use_type='other', related_party=True)
    tx = w.svc.record_bank_nature(w.owner, w.company, tx['id'], NatureAnswer(expected_revision=1, value=nature))
    assert w.analyze(tx)['case']['state'] == 'BLOCKED_SCOPE'
    engine = BankRules(w.svc)
    authority = w.svc.add_authority(w.owner, w.company, AuthorityInput.model_validate(dict(
        title='Synthetic unusual receipt', url='https://www.law.go.kr', effective_from='2020-01-01',
        effective_to='2099-12-31', excerpt='Synthetic example only, not professional signoff.', kind='sample')))
    w.svc.review_authority(w.reviewer, w.company, authority['id'], 1, 'synthetic authority')
    spec = dict(name='synthetic', nature=nature, direction='receipt', party=tx['counterparty'], account=account,
                amount_limit=1100, effective_from=tx['event_date'], effective_to=tx['event_date'], authority_ids=[authority['id']])
    for change in (dict(party=None), dict(effective_to='2026-12-31'), dict(account='expense')):
        with pytest.raises(ValueError):
            BankRule(**{**spec, **change})
    rule = engine.create(w.owner, w.company, spec)
    case = PolicyTruthCase.model_validate(dict(event_id=tx['id'], expected_lines=[entry('cash', 'debit'), entry(account, 'credit')]))
    engine.review(w.reviewer, w.company, rule['id'], PolicyReview(expected_revision=1, cases=[case], reason='synthetic truth'))
    engine.activate(w.owner, w.company, rule['id'], PolicyAction(expected_revision=2, reason='trial'))
    assert w.post(tx)['state'] == 'POSTED'
    with w.db.connect() as c:
        assert not [x for x in w.db.list(c, w.company, 'case') if x['state'] not in ('CLOSED', 'SUPERSEDED')]


def test_reviewed_rule_names_the_expense_of_a_purchase_invoice(w):
    lines = lambda tx: {(x['account'], x['side']): x['amount'] for x in w.analyze(tx)['journal']['lines']}
    tx = w.tx(direction='purchase', deductible=True)
    assert lines(tx) == {('expense', 'debit'): 1000, ('vat_input', 'debit'): 100, ('payable', 'credit'): 1100}
    engine = BankRules(w.svc)
    authority = w.svc.add_authority(w.owner, w.company, AuthorityInput.model_validate(dict(
        title='Synthetic purchase review', url='https://www.law.go.kr', effective_from='2020-01-01',
        effective_to='2099-12-31', excerpt='Synthetic example only, not professional signoff.', kind='sample')))
    w.svc.review_authority(w.reviewer, w.company, authority['id'], 1, 'synthetic authority')
    spec = dict(name='synthetic', nature='purchase_invoice', direction='purchase', party=tx['counterparty'], account='communication_expense',
                amount_limit=1100, effective_from='2026-01-01', effective_to='2026-12-31', authority_ids=[authority['id']])
    for change in (dict(party=None), dict(direction='payment'), dict(account='payable')):
        with pytest.raises(ValueError):
            BankRule(**{**spec, **change})
    rule = engine.create(w.owner, w.company, spec)
    expected = [entry('communication_expense', 'debit', 1000), entry('vat_input', 'debit', 100), entry('payable', 'credit', 1100)]
    case = PolicyTruthCase.model_validate(dict(event_id=tx['id'], expected_lines=expected))
    engine.review(w.reviewer, w.company, rule['id'], PolicyReview(expected_revision=1, cases=[case], reason='synthetic truth'))
    active = engine.activate(w.owner, w.company, rule['id'], PolicyAction(expected_revision=2, reason='trial'))
    assert lines(tx)['communication_expense', 'debit'] == 1000
    engine.revoke(w.reviewer, w.company, rule['id'], PolicyAction(expected_revision=active['revision'], reason='recheck'))
    assert lines(tx)['expense', 'debit'] == 1000
    other = w.tx(direction='purchase', deductible=True, counterparty='다른 상점')
    assert ('expense', 'debit') in lines(other)


@pytest.mark.parametrize('direction,account,allowed', [
    ('receipt', 'receivable', False), ('payment', 'payable', False), ('receipt', 'payable', True), ('payment', 'receivable', True), ('payment', 'other_payable', True)])
def test_money_an_invoice_can_explain_must_be_linked_to_it(direction, account, allowed):
    spec = dict(name='합성', direction=direction, nature='invoice_settlement', party='합성 거래처', account=account, amount_limit=1200,
                effective_from='2026-01-01', effective_to='2026-01-01', authority_ids=['a'])
    if allowed:
        assert BankRule(**spec).account == account
    else:
        with pytest.raises(ValueError, match='계산서'):
            BankRule(**spec)


def test_rule_author_cannot_approve_what_the_rule_books(w):
    from price.models import TransactionInput
    tx = w.svc.create_transaction(w.preparer, w.company, TransactionInput(external_id='rule-author', kind='bank', direction='payment',
        event_date='2026-09-12', counterparty='테스트 고객', net=1100, gross=1100, evidence_ids=[w.evidence]))
    tx = w.svc.record_bank_nature(w.preparer, w.company, tx['id'], NatureAnswer(expected_revision=1, value='bank_fee'))
    activate_bank(w, tx, 'commission_expense')
    j = w.svc.analyze(w.preparer, w.company, tx['id'])['journal']
    with pytest.raises(DomainError) as error:
        w.svc.transition_journal(w.owner, w.company, j['id'], 'approve', j['revision'])
    assert error.value.code == 'SELF_APPROVAL'
    assert w.svc.transition_journal(w.reviewer, w.company, j['id'], 'approve', j['revision'])['state'] == 'APPROVED'


def undo(w, journal):
    j = w.svc.reverse_journal(w.owner, w.company, journal['id'], '2026-09-13', '합성 정정', journal['revision'])
    for who, action in [(w.owner, 'validate'), (w.reviewer, 'approve'), (w.owner, 'post')]:
        j = w.svc.transition_journal(who, w.company, j['id'], action, j['revision'], '확인')
    return j


def test_reversed_wage_frees_the_payroll_row_and_cannot_come_back_twice(w):
    first, second = bank(w, 'wage'), bank(w, 'wage')
    with w.db.transaction() as c:
        w.db.create(c, w.company, 'payroll_record', dict(paid_on=first['event_date'], person_key=first['counterparty'], gross=1300, income_tax=100,
            local_income_tax=10, employee_insurance=90, net=1100, document_id='synthetic', validation='NORMALIZED'))
    activate_bank(w, first, 'payroll_expense', [entry('payroll_expense', 'debit', 1300), entry('cash', 'credit', 1100),
        entry('withholding_payable', 'credit', 100), entry('local_withholding_payable', 'credit', 10), entry('other_payable', 'credit', 90)])
    posted = w.post(first)
    assert w.analyze(second)['journal'] is None
    reversal = undo(w, posted)
    assert w.post(second)['state'] == 'POSTED'
    with pytest.raises(DomainError) as error:
        undo(w, reversal)
    assert error.value.code == 'BANK_REUSED'


@pytest.mark.parametrize('nature,account', [('debit_card', 'supplies_expense'), ('utilities_rent', 'building_expense'), ('invoice_settlement', 'other_payable')])
def test_a_rule_cannot_book_money_an_open_invoice_explains(w, nature, account):
    invoice = w.tx(direction='purchase', deductible=True, counterparty='(주)합성 상사')
    tx = w.tx(kind='bank', direction='payment', net=600, tax=0, gross=600, business_purpose='', counterparty='주식회사 합성상사')
    tx = w.svc.record_bank_nature(w.owner, w.company, tx['id'], NatureAnswer(expected_revision=1, value=nature))
    assert '계산서' in w.analyze(tx)['case']['blockers'][0]
    w.svc.cancel_transaction(w.owner, w.company, invoice['id'], invoice['revision'], '합성 취소')
    rule = BankRules(w.svc)
    authority = w.svc.add_authority(w.owner, w.company, AuthorityInput.model_validate(dict(
        title='Synthetic', url='https://www.law.go.kr', effective_from='2020-01-01', effective_to='2099-12-31', excerpt='Synthetic only.', kind='sample')))
    w.svc.review_authority(w.reviewer, w.company, authority['id'], 1, 'synthetic authority')
    made = rule.create(w.owner, w.company, dict(name='synthetic', nature=nature, direction='payment', party=tx['counterparty'], account=account,
        amount_limit=1200, effective_from=tx['event_date'], effective_to=tx['event_date'], authority_ids=[authority['id']]))
    case = PolicyTruthCase.model_validate(dict(event_id=tx['id'], expected_lines=[entry(account, 'debit', 600), entry('cash', 'credit', 600)]))
    rule.review(w.reviewer, w.company, made['id'], PolicyReview(expected_revision=1, cases=[case], reason='synthetic truth'))
    rule.activate(w.owner, w.company, made['id'], PolicyAction(expected_revision=2, reason='trial'))
    posted = w.post(tx)
    late = w.tx(direction='purchase', deductible=True, counterparty='합성상사', net=600, tax=0, gross=600, tax_category='exempt')
    assert '이미' in w.analyze(late)['case']['blockers'][0]
    reversal = undo(w, posted)
    assert w.post(late)['state'] == 'POSTED'
    with pytest.raises(DomainError) as error:
        undo(w, reversal)
    assert error.value.code == 'BANK_REUSED'


def test_refund_and_its_original_stay_consistent_through_reversals(w):
    tx = bank(w, 'debit_card')
    activate_bank(w, tx, 'entertainment_expense')
    original = w.post(tx)
    refund = bank(w, 'card_refund', original_id=tx['id'])
    activate_bank(w, refund, 'entertainment_expense')
    first = w.post(refund)
    with pytest.raises(DomainError) as error:
        undo(w, original)
    assert error.value.code == 'REFUND_STANDS'
    reversal = undo(w, first)
    assert w.post(bank(w, 'card_refund', original_id=tx['id']))['state'] == 'POSTED'
    with pytest.raises(DomainError) as error:
        undo(w, reversal)
    assert error.value.code == 'BANK_REUSED'


def test_purchase_rule_leaves_the_event_policy_engine_alone(w):
    engine, policy, event, _ = activated(w, enabled=True)
    authorization = engine.evaluate(w.owner, w.company, policy['id'], event['id'])
    with w.db.transaction() as c:
        w.db.create(c, w.company, 'bank_rule', dict(state='ACTIVE', author=w.owner.id, spec=dict(direction='purchase', nature='purchase_invoice', party=event['display_counterparty'],
            memo_contains=None, amount_limit=10**9, account='communication_expense', effective_from='2020-01-01', effective_to='2099-12-31', authority_ids=[])))
    assert engine.execute(w.owner, w.company, authorization['id'])['state'] == 'POSTED'


def test_a_reversed_invoice_does_not_lock_its_party(w):
    invoice = w.post(w.tx(direction='purchase', deductible=True))
    tx = bank(w, 'debit_card')
    assert '계산서' in w.analyze(tx)['case']['blockers'][0]
    undo(w, invoice)
    activate_bank(w, tx, 'supplies_expense')
    assert w.post(tx)['state'] == 'POSTED'


@pytest.mark.parametrize('answered_first', [True, False])
def test_an_invoice_link_does_not_replace_the_rule_for_owner_money(w, answered_first):
    from price.models import AllocationInput
    invoice = w.tx()
    w.post(invoice)
    tx = w.tx(kind='bank', direction='receipt', net=1100, tax=0)
    say = lambda value: w.svc.record_bank_nature(w.owner, w.company, tx['id'], NatureAnswer(value=value,
        expected_revision=w.svc.get_object(w.owner, w.company, 'transaction', tx['id'])['revision']))
    link = lambda: w.svc.allocate(w.owner, w.company, AllocationInput(bank_id=tx['id'], invoice_id=invoice['id'], amount=1100, reason='입금'))
    if answered_first:
        say('owner_related')
        with pytest.raises(DomainError) as error:
            link()
        assert error.value.code == 'OWNER_MONEY'
        say('invoice_settlement')
        link()
    else:
        link()
        say('owner_related')
        result = w.analyze(tx)
        assert result['journal'] is None and result['case']['state'] == 'BLOCKED_SCOPE'
        say('invoice_settlement')
    assert w.post(tx)['state'] == 'POSTED'


def test_owner_money_and_an_invoice_of_the_same_party_do_not_block_each_other(w):
    invoice = w.tx()
    tx = w.tx(kind='bank', direction='receipt', net=1100, tax=0)
    tx = w.svc.record_bank_nature(w.owner, w.company, tx['id'], NatureAnswer(expected_revision=1, value='owner_related'))
    engine = BankRules(w.svc)
    authority = w.svc.add_authority(w.owner, w.company, AuthorityInput.model_validate(dict(
        title='Synthetic', url='https://www.law.go.kr', effective_from='2020-01-01', effective_to='2099-12-31', excerpt='Synthetic only.', kind='sample')))
    w.svc.review_authority(w.reviewer, w.company, authority['id'], 1, 'synthetic authority')
    rule = engine.create(w.owner, w.company, dict(name='synthetic', nature='owner_related', direction='receipt', party=tx['counterparty'], account='owner_loan',
        amount_limit=1100, effective_from=tx['event_date'], effective_to=tx['event_date'], authority_ids=[authority['id']]))
    assert w.analyze(tx)['case']['blockers'] == ['전문 검토 필요']
    case = PolicyTruthCase.model_validate(dict(event_id=tx['id'], expected_lines=[entry('cash', 'debit'), entry('owner_loan', 'credit')]))
    engine.review(w.reviewer, w.company, rule['id'], PolicyReview(expected_revision=1, cases=[case], reason='synthetic truth'))
    engine.activate(w.owner, w.company, rule['id'], PolicyAction(expected_revision=2, reason='trial'))
    assert w.post(tx)['state'] == 'POSTED'
    assert w.post(invoice)['state'] == 'POSTED'
