from datetime import date
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
import pytest
from price.auth import Actor
from price.db import DomainError
from price.financial_statements import FinancialStatements
from price.models import *
from price.filing import Filings
from price.worker import Queue


def test_supported_transaction_analysis_reused_not_posted(w):
    tx=w.tx(); r=w.analyze(tx); again=w.analyze(tx)
    assert r['case']['state']=='PROPOSED'
    assert r['journal']['state']=='VALIDATED'
    assert again['reused'] and again['journal']['id']==r['journal']['id']
    assert w.svc.trial_balance(w.owner,w.company)['debit']==0

@pytest.mark.parametrize('changes,state', [(dict(business_purpose=''),'NEEDS_FACTS'),(dict(evidence_ids=[]),'NEEDS_FACTS'),(dict(direction='purchase',deductible=None),'NEEDS_FACTS'),(dict(currency='USD'),'BLOCKED_SCOPE'),(dict(related_party=True),'BLOCKED_SCOPE'),(dict(use_type='asset'),'BLOCKED_SCOPE')])
def test_missing_or_unsupported_never_silently_posts(w,changes,state):
    r=w.analyze(w.tx(**changes))
    assert r['case']['state']==state and r['journal'] is None

def test_self_approval_and_skipped_state_rejected(w):
    j=w.analyze(w.tx())['journal']
    with pytest.raises(DomainError) as e: w.svc.transition_journal(w.owner,w.company,j['id'],'approve',j['revision'])
    assert e.value.code=='SELF_APPROVAL'
    with pytest.raises(DomainError): w.svc.transition_journal(w.owner,w.company,j['id'],'post',j['revision'])
    with pytest.raises(DomainError): w.svc.transition_journal(w.preparer,w.company,j['id'],'approve',j['revision'])

def test_stale_revision_and_exact_approved_post(w):
    j=w.analyze(w.tx())['journal']
    with pytest.raises(DomainError) as e: w.svc.transition_journal(w.reviewer,w.company,j['id'],'approve',1)
    assert e.value.code=='STALE_VERSION'
    j=w.svc.transition_journal(w.reviewer,w.company,j['id'],'approve',j['revision'])
    j=w.svc.transition_journal(w.owner,w.company,j['id'],'post',j['revision'])
    assert j['state']=='POSTED' and w.svc.trial_balance(w.owner,w.company)['balanced']
    with pytest.raises(DomainError): w.svc.transition_journal(w.owner,w.company,j['id'],'post',j['revision'])
    with pytest.raises(sqlite3.IntegrityError):
        with w.db.transaction() as c: c.execute("UPDATE objects SET body='{}' WHERE company_id=? AND kind='journal' AND id=?",(w.company,j['id']))

def test_approved_source_fact_change_invalidates_draft(w):
    tx=w.tx(); j=w.analyze(tx)['journal']
    j=w.svc.transition_journal(w.reviewer,w.company,j['id'],'approve',j['revision'])
    w.svc.update_facts(w.owner,w.company,tx['id'],FactsInput(expected_revision=tx['revision'],business_purpose='수정 목적',tax_category='standard',evidence_ids=[w.evidence],reason='새 사실'))
    with pytest.raises(DomainError): w.svc.transition_journal(w.owner,w.company,j['id'],'post',j['revision'])
    assert w.svc.get_object(w.owner,w.company,'journal',j['id'])['state']=='SUPERSEDED'

def test_approval_expired_or_reviewer_revoked(w):
    j=w.analyze(w.tx())['journal']; j=w.svc.transition_journal(w.reviewer,w.company,j['id'],'approve',j['revision'])
    with w.db.transaction() as c: c.execute('UPDATE users SET disabled=1 WHERE id=?',(w.reviewer.id,))
    with pytest.raises(DomainError): w.svc.transition_journal(w.owner,w.company,j['id'],'post',j['revision'])
    with w.db.transaction() as c:
        c.execute('UPDATE users SET disabled=0 WHERE id=?',(w.reviewer.id,))
        j=w.db.replace(c,w.company,'journal',j['id'],j|{'approval_expires':int(time.time())-1},j['revision'])
    with pytest.raises(DomainError) as e: w.svc.transition_journal(w.owner,w.company,j['id'],'post',j['revision'])
    assert e.value.code=='INVALID_APPROVAL'

def test_manual_journal_cannot_bypass_missing_facts(w):
    tx=w.tx(business_purpose='')
    j=w.svc.create_journal(w.owner,w.company,JournalInput(transaction_id=tx['id'],event_date=tx['event_date'],description='attempt',evidence_ids=[w.evidence],lines=[Line(account='receivable',side='debit',amount=1100),Line(account='revenue',side='credit',amount=1000),Line(account='vat_output',side='credit',amount=100)]))
    with pytest.raises(DomainError) as e: w.svc.transition_journal(w.owner,w.company,j['id'],'validate',j['revision'])
    assert e.value.code=='SOURCE_FACTS_UNRESOLVED'

def test_manual_tax_without_transaction_blocked(w):
    j=w.svc.create_journal(w.owner,w.company,JournalInput(event_date='2026-09-12',description='attempt',evidence_ids=[w.evidence],lines=[Line(account='vat_input',side='debit',amount=100),Line(account='cash',side='credit',amount=100)]))
    with pytest.raises(DomainError) as e: w.svc.transition_journal(w.owner,w.company,j['id'],'validate',j['revision'])
    assert e.value.code=='TAX_SOURCE_REQUIRED'

def test_reversal_preserves_original_and_balances(w):
    original=w.post(w.tx())
    reverse=w.svc.reverse_journal(w.owner,w.company,original['id'],'2026-09-20','시험 취소',original['revision'])
    for actor,action in [(w.owner,'validate'),(w.reviewer,'approve'),(w.owner,'post')]:
        reverse=w.svc.transition_journal(actor,w.company,reverse['id'],action,reverse['revision'])
    assert w.svc.get_object(w.owner,w.company,'journal',original['id'])==original
    assert all(row['net_debit']==0 for row in w.svc.trial_balance(w.owner,w.company)['rows'])
    with pytest.raises(DomainError): w.svc.reverse_journal(w.owner,w.company,original['id'],'2026-09-20','twice',original['revision'])
    p=w.closed_period(); calc=w.svc.calculate(w.owner,w.company,CalculationInput(period_id=p['id']))
    assert calc['totals']['net_vat']==0

def test_partial_and_full_reconciliation(w):
    sale=w.tx(); bank=w.tx(kind='bank',direction='receipt',net=1100,tax=0,gross=1100)
    w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=sale['id'],amount=500,reason='부분 수금'))
    assert w.analyze(bank)['case']['state']=='NEEDS_FACTS'
    with pytest.raises(DomainError): w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=sale['id'],amount=601,reason='초과'))
    w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=sale['id'],amount=600,reason='잔여 수금'))
    assert w.analyze(bank)['journal']['state']=='VALIDATED'

@pytest.mark.parametrize('direction,settlement',[('sale','receipt'),('purchase','payment')])
def test_combined_settlement_waits_for_every_invoice(w,direction,settlement):
    first,second=[w.tx(direction=direction,deductible=True) for _ in range(2)]
    w.post(first)
    bank=w.tx(kind='bank',direction=settlement,net=1100,tax=0)
    for invoice,amount in [(first,500),(second,600)]:
        w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=invoice['id'],amount=amount,reason='합산 정산'))
    draft=w.analyze(bank)['journal']
    approved=w.svc.transition_journal(w.reviewer,w.company,draft['id'],'approve',draft['revision'])
    with pytest.raises(DomainError) as error:
        w.svc.transition_journal(w.owner,w.company,approved['id'],'post',approved['revision'])
    assert error.value.code=='PAYMENT_INVOICE_NOT_POSTED'
    w.post(second)
    assert w.svc.transition_journal(w.owner,w.company,approved['id'],'post',approved['revision'])['state']=='POSTED'


def test_reversed_payment_frees_the_invoice_until_the_reversal_is_undone(w):
    purchase=w.tx(direction='purchase',deductible=True)
    w.post(purchase)
    def pay():
        bank=w.tx(kind='bank',direction='payment',net=1100,tax=0)
        w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=purchase['id'],amount=1100,reason='대금'))
        return bank
    def undo(journal):
        j=w.svc.reverse_journal(w.owner,w.company,journal['id'],'2026-09-13','잘못 보낸 돈',journal['revision'])
        for who,action in [(w.owner,'validate'),(w.reviewer,'approve'),(w.owner,'post')]:
            j=w.svc.transition_journal(who,w.company,j['id'],action,j['revision'],'확인')
        return j
    reversal=undo(w.post(pay()))
    undo(reversal)
    with pytest.raises(DomainError) as error:pay()
    assert error.value.code=='OVER_ALLOCATION'
    w2=w.tx(direction='purchase',deductible=True);w.post(w2);purchase=w2
    returned=undo(w.post(pay()))
    assert w.post(pay())['state']=='POSTED'
    with pytest.raises(DomainError) as error:undo(returned)
    assert error.value.code=='OVER_ALLOCATION'


def test_paid_invoice_cannot_be_reversed_before_its_payment(w):
    purchase=w.tx(direction='purchase',deductible=True)
    booked=w.post(purchase)
    bank=w.tx(kind='bank',direction='payment',net=1100,tax=0)
    w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=purchase['id'],amount=1100,reason='대금'))
    paid=w.post(bank)
    def undo(journal):
        j=w.svc.reverse_journal(w.owner,w.company,journal['id'],'2026-09-13','정정',journal['revision'])
        for who,action in [(w.owner,'validate'),(w.reviewer,'approve'),(w.owner,'post')]:
            j=w.svc.transition_journal(who,w.company,j['id'],action,j['revision'],'확인')
        return j
    with pytest.raises(DomainError) as error:undo(booked)
    assert error.value.code=='INVOICE_SETTLED'
    returned=undo(paid)
    draft=next(j for j in w.svc.list_objects(w.owner,w.company,'journal') if j.get('reversal_of')==booked['id'])
    assert w.svc.transition_journal(w.owner,w.company,draft['id'],'post',draft['revision'],'확인')['state']=='POSTED'
    with pytest.raises(DomainError) as error:undo(returned)
    assert error.value.code=='PAYMENT_INVOICE_NOT_POSTED'


def test_payment_moves_from_a_withdrawn_invoice_to_its_replacement(w):
    def undo(journal):
        j=w.svc.reverse_journal(w.owner,w.company,journal['id'],'2026-09-13','정정',journal['revision'])
        for who,action in [(w.owner,'validate'),(w.reviewer,'approve'),(w.owner,'post')]:
            j=w.svc.transition_journal(who,w.company,j['id'],action,j['revision'],'확인')
        return j
    def link(invoice):
        w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=invoice['id'],amount=1100,reason='대금'))
        return w.post(bank)
    def open_rows():
        p=next(p for p in w.svc.list_objects(w.owner,w.company,'period') if p['label']==period['label'])
        return [b['id'] for b in w.svc.readiness(w.owner,w.company,p['id'])['blockers'] if b['code']=='UNPOSTED_TRANSACTION']
    period=w.period()
    wrong=w.tx(direction='purchase',deductible=True)
    bank=w.tx(kind='bank',direction='payment',net=1100,tax=0)
    booked=w.post(wrong)
    returned=undo(link(wrong))
    assert open_rows()==[bank['id']]
    report=FinancialStatements(w.svc).build(w.owner,w.company,date(2026,9,1),date(2026,9,30))
    assert [b['id'] for b in report['blockers'] if b['code']=='UNPOSTED_TRANSACTION']==[bank['id']]
    undo(booked)
    right=w.tx(direction='purchase',deductible=True);w.post(right)
    assert link(right)['state']=='POSTED' and open_rows()==[]
    accounts={}
    for j in w.svc.list_objects(w.owner,w.company,'journal'):
        if j['state']=='POSTED':
            for x in j['lines']:accounts[x['account']]=accounts.get(x['account'],0)+x['amount']*(1 if x['side']=='debit' else -1)
    assert accounts['cash']==-1100 and accounts['payable']==0 and accounts['expense']==1000
    with pytest.raises(DomainError) as error:undo(returned)
    assert error.value.code=='BANK_REUSED'
    with pytest.raises(DomainError) as error:w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=wrong['id'],amount=1,reason='중복'))
    assert error.value.code=='OVER_ALLOCATION'


@pytest.mark.parametrize('edit',['fee','nature'])
def test_an_edited_bank_row_must_be_booked_again_not_restored(w,edit):
    from price.bank_entries import NatureAnswer
    def undo(journal):
        j=w.svc.reverse_journal(w.owner,w.company,journal['id'],'2026-09-13','정정',journal['revision'])
        for who,action in [(w.owner,'validate'),(w.reviewer,'approve'),(w.owner,'post')]:
            j=w.svc.transition_journal(who,w.company,j['id'],action,j['revision'],'확인')
        return j
    invoice=w.tx(direction='purchase',deductible=True,net=10000,tax=1000,gross=11000);w.post(invoice)
    bank=w.tx(kind='bank',direction='payment',net=10500,tax=0,gross=10500)
    fee=lambda amount:w.svc.record_bank_fee(w.owner,w.company,bank['id'],BankFeeInput(expected_revision=w.svc.get_object(w.owner,w.company,'transaction',bank['id'])['revision'],amount=amount,reason='수수료'))
    link=lambda amount:w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=invoice['id'],amount=amount,reason='대금'))
    fee(500);link(10000)
    returned=undo(w.post(bank))
    if edit=='fee':fee(400)
    else:w.svc.record_bank_nature(w.owner,w.company,bank['id'],NatureAnswer(value='bank_fee',expected_revision=w.svc.get_object(w.owner,w.company,'transaction',bank['id'])['revision']))
    with pytest.raises(DomainError) as error:undo(returned)
    assert error.value.code=='SOURCE_CHANGED'
    if edit=='fee':
        link(10100)
        assert ('commission_expense','debit',400) in [(x['account'],x['side'],x['amount']) for x in w.post(bank)['lines']]


def test_undoing_a_reversal_restores_the_link_to_the_invoice(w):
    def undo(journal):
        j=w.svc.reverse_journal(w.owner,w.company,journal['id'],'2026-09-13','정정',journal['revision'])
        for who,action in [(w.owner,'validate'),(w.reviewer,'approve'),(w.owner,'post')]:
            j=w.svc.transition_journal(who,w.company,j['id'],action,j['revision'],'확인')
        return j
    invoice=w.tx();w.post(invoice)
    first,second=[w.tx(kind='bank',direction='receipt',net=1100,tax=0) for _ in range(2)]
    pay=lambda row:w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=row['id'],invoice_id=invoice['id'],amount=1100,reason='입금'))
    pay(first);undo(undo(w.post(first)))
    with pytest.raises(DomainError) as error:pay(second)
    assert error.value.code=='OVER_ALLOCATION'


def test_bank_fee_splits_payment_and_caps_allocation(w):
    purchase=w.tx(direction='purchase',deductible=True,net=10000,tax=1000,gross=11000)
    bank=w.tx(kind='bank',direction='payment',net=10500,tax=0,gross=10500,tax_category='unknown')
    bank=w.svc.record_bank_fee(w.owner,w.company,bank['id'],BankFeeInput(expected_revision=bank['revision'],amount=500,reason='송금 수수료'))
    with pytest.raises(DomainError) as error: w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=purchase['id'],amount=10001,reason='초과'))
    assert error.value.code=='OVER_ALLOCATION'
    assert w.analyze(bank)['case']['state']=='NEEDS_FACTS'
    w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=purchase['id'],amount=10000,reason='공급가 지급'))
    journal=w.analyze(bank)['journal']
    assert journal['state']=='VALIDATED'
    assert [(x['account'],x['side'],x['amount']) for x in journal['lines']]==[('payable','debit',10000),('commission_expense','debit',500),('cash','credit',10500)]

def test_bank_fee_recorder_cannot_approve_the_journal(w):
    bank=w.tx(kind='bank',direction='payment',net=10500,tax=0,gross=10500,tax_category='unknown')
    invoice=w.tx(direction='purchase',net=10000,tax=0,gross=10000,tax_category='exempt')
    w.svc.record_bank_fee(w.reviewer,w.company,bank['id'],BankFeeInput(expected_revision=bank['revision'],amount=500,reason='송금 수수료'))
    w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=invoice['id'],amount=10000,reason='대사'))
    journal=w.svc.analyze(w.owner,w.company,bank['id'])['journal']
    with pytest.raises(DomainError) as error: w.svc.transition_journal(w.reviewer,w.company,journal['id'],'approve',journal['revision'],'본인 승인')
    assert error.value.code=='SELF_APPROVAL'

def test_bank_fee_must_leave_an_amount_to_allocate(w):
    bank=w.tx(kind='bank',direction='payment',net=5000,tax=0,gross=5000,tax_category='unknown')
    with pytest.raises(DomainError) as error: w.svc.record_bank_fee(w.owner,w.company,bank['id'],BankFeeInput(expected_revision=bank['revision'],amount=5000,reason='전액 수수료'))
    assert error.value.code=='BANK_FEE_MISMATCH'
    assert w.svc.record_bank_fee(w.owner,w.company,bank['id'],BankFeeInput(expected_revision=bank['revision'],amount=500,reason='송금 수수료'))['bank_fee']==500

def test_bank_fee_only_on_unposted_payments(w):
    receipt=w.tx(kind='bank',direction='receipt',net=1100,tax=0,gross=1100,tax_category='unknown')
    with pytest.raises(DomainError) as error: w.svc.record_bank_fee(w.owner,w.company,receipt['id'],BankFeeInput(expected_revision=receipt['revision'],amount=500,reason='입금'))
    assert error.value.code=='BANK_FEE_MISMATCH'
    purchase=w.tx(direction='purchase',deductible=True)
    bank=w.tx(kind='bank',direction='payment',net=1100,tax=0,gross=1100,tax_category='unknown')
    w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=bank['id'],invoice_id=purchase['id'],amount=1100,reason='전액 지급'))
    with w.db.connect() as c: revision=w.db.get(c,w.company,'transaction',bank['id'])['revision']
    with pytest.raises(DomainError) as error: w.svc.record_bank_fee(w.owner,w.company,bank['id'],BankFeeInput(expected_revision=revision,amount=500,reason='이미 전액 배분'))
    assert error.value.code=='OVER_ALLOCATION'
    w.post(purchase)
    w.post(bank)
    with pytest.raises(DomainError) as error: w.svc.record_bank_fee(w.owner,w.company,bank['id'],BankFeeInput(expected_revision=revision,amount=0,reason='확정 후 변경'))
    assert error.value.code=='POSTED_BANK_IMMUTABLE'

def test_reconciliation_wrong_direction(w):
    sale=w.tx(); payment=w.tx(kind='bank',direction='payment',net=1100,tax=0,gross=1100)
    with pytest.raises(DomainError): w.svc.allocate(w.owner,w.company,AllocationInput(bank_id=payment['id'],invoice_id=sale['id'],amount=100,reason='wrong'))

def test_empty_unverified_period_is_not_ready(w):
    p=w.period(); r=w.svc.readiness(w.owner,w.company,p['id'])
    assert not r['ready'] and not r['official_tax_ready']
    with pytest.raises(DomainError): w.svc.period_action(w.owner,w.company,p['id'],'close',p['revision'],'attempt')

def test_unsupported_transaction_blocks_complete_period(w):
    w.analyze(w.tx(currency='USD'))
    p=w.period(); p=w.svc.coverage(w.owner,w.company,p['id'],CoverageInput(expected_revision=p['revision'],opening_reviewed=True,sources_confirmed=['manual'],evidence_note='기초 확인'))
    r=w.svc.readiness(w.owner,w.company,p['id'])
    assert any(x['code']=='OPEN_CASE' for x in r['blockers']) and not r['ready']

def test_closed_period_prevents_new_entry_and_coverage_edit(w):
    p=w.closed_period()
    with pytest.raises(DomainError) as e: w.tx()
    assert e.value.code=='PERIOD_LOCKED'
    with pytest.raises(DomainError): w.svc.coverage(w.owner,w.company,p['id'],CoverageInput(expected_revision=p['revision'],opening_reviewed=True,sources_confirmed=['manual'],evidence_note='attempt'))

def test_vat_only_posted_and_trace_not_official_return(w):
    w.post(w.tx()); w.post(w.tx(direction='purchase',net=300,tax=30,gross=330,deductible=True))
    pending=w.tx(net=9000,tax=900,gross=9900);w.analyze(pending)
    p=w.period(); calc=w.svc.calculate(w.owner,w.company,CalculationInput(period_id=p['id']))
    assert calc['totals']=={'sales_net':1000,'output_vat':100,'input_vat':30,'net_vat':70}
    assert calc['trace'] and calc['blockers'] and calc['review_only'] and not calc['official_form']

@pytest.mark.parametrize('tax_type',['CORPORATE','WITHHOLDING'])
def test_unsupported_tax_does_not_return_invented_calculation(w,tax_type):
    with pytest.raises(DomainError) as e: w.svc.calculate(w.owner,w.company,CalculationInput(period_id='x',tax_type=tax_type))
    assert e.value.code=='TAX_RULEPACK_NOT_VERIFIED'

def test_live_submission_always_blocked(w):
    engine,f,_=w.ready_filing()
    with pytest.raises(DomainError) as e: engine.submit(w.reviewer,w.company,f['id'],SubmitInput(expected_revision=f['revision'],environment='production'))
    assert e.value.code=='LIVE_CHANNEL_UNCONFIGURED'
    assert not w.svc.list_objects(w.owner,w.company,'submission')

def test_filing_timeout_query_first_and_receipt_distinct_from_payment(w):
    engine,f,_=w.ready_filing(); revision=f['revision']
    r=engine.submit(w.reviewer,w.company,f['id'],SubmitInput(expected_revision=revision,scenario='timeout_after_accept'))
    assert r['filing']['state']=='SUBMISSION_UNKNOWN' and r['external_requests']==0
    with pytest.raises(DomainError) as e: engine.submit(w.reviewer,w.company,f['id'],SubmitInput(expected_revision=revision))
    assert e.value.code=='RECONCILE_REQUIRED'
    f=engine.reconcile(w.reviewer,w.company,f['id'])['filing']
    assert f['state']=='SIMULATED_RECEIVED' and f['receipt']['receipt_no'].startswith('SIM-') and not f['receipt']['is_real_filing']
    payment=engine.record_payment(w.owner,w.company,f['id'],PaymentInput(amount=100,evidence_id=w.evidence,note='모의 납부 기록'))
    assert not payment['bank_verified']
    assert w.svc.get_object(w.owner,w.company,'filing',f['id'])['payment_status']=='UNCONFIRMED'
    with pytest.raises(DomainError): engine.record_payment(w.owner,w.company,f['id'],PaymentInput(amount=100,evidence_id=w.evidence,note='duplicate'))
    replay=engine.submit(w.reviewer,w.company,f['id'],SubmitInput(expected_revision=revision))
    assert replay['replayed'] and len(w.svc.list_objects(w.owner,w.company,'submission'))==1

def test_sandbox_rejection_is_not_received(w):
    engine,f,_=w.ready_filing();r=engine.submit(w.reviewer,w.company,f['id'],SubmitInput(expected_revision=f['revision'],scenario='reject'))
    assert r['filing']['state']=='SIMULATED_REJECTED'
    with pytest.raises(DomainError): engine.record_payment(w.owner,w.company,f['id'],PaymentInput(amount=1,evidence_id=w.evidence,note='attempt'))

def test_reopened_period_invalidates_filing_approval(w):
    engine,f,p=w.ready_filing()
    w.svc.period_action(w.owner,w.company,p['id'],'reopen',p['revision'],'원본 재검토')
    with pytest.raises(DomainError) as e: engine.submit(w.reviewer,w.company,f['id'],SubmitInput(expected_revision=f['revision']))
    assert e.value.code=='FILING_BASIS_CHANGED'

def test_concurrent_submissions_never_create_duplicate_attempt(w):
    engine,f,_=w.ready_filing()
    def call():
        try: return engine.submit(w.reviewer,w.company,f['id'],SubmitInput(expected_revision=f['revision']))
        except DomainError as e:return {'blocked':e.code}
    with ThreadPoolExecutor(max_workers=4) as pool: results=list(pool.map(lambda _:call(),range(4)))
    assert len(w.svc.list_objects(w.owner,w.company,'submission'))==1
    assert any(r.get('filing',{}).get('state')=='SIMULATED_RECEIVED' for r in results)

def test_worker_proposes_once_never_posts(w):
    tx=w.tx();q=Queue(w.svc)
    a=q.enqueue(w.owner,w.company,tx['id']);b=q.enqueue(w.owner,w.company,tx['id']);assert a['id']==b['id']
    r=q.run_once(w.company);assert r['state']=='SUCCEEDED' and r['result']['journal']['state']=='VALIDATED'
    assert not q.run_once(w.company)['processed']
    j=r['result']['journal']
    with pytest.raises(DomainError): w.svc.transition_journal(Actor('system:price','price',worker=True),w.company,j['id'],'approve',j['revision'])

def test_worker_atomic_input_revision_guard(w):
    tx=w.tx();q=Queue(w.svc);q.enqueue(w.owner,w.company,tx['id'])
    w.svc.update_facts(w.owner,w.company,tx['id'],FactsInput(expected_revision=tx['revision'],business_purpose='변경',tax_category='standard',evidence_ids=[w.evidence],reason='changed'))
    r=q.run_once(w.company);assert r['state']=='BLOCKED' and r['error']=='STALE_JOB'
    with pytest.raises(DomainError):w.svc.analyze(w.owner,w.company,tx['id'],expected_revision=tx['revision'])
    assert not w.svc.list_objects(w.owner,w.company,'journal')

def test_exhausted_worker_lease_becomes_failed(w):
    tx=w.tx();q=Queue(w.svc);job=q.enqueue(w.owner,w.company,tx['id'])
    with w.db.transaction() as c:c.execute("UPDATE jobs SET state='RUNNING',lease_until=1,attempts=3 WHERE id=?",(job['id'],))
    assert not q.run_once(w.company)['processed']
    assert q.list(w.owner,w.company)[0]['state']=='FAILED'

def test_fact_history_retains_old_values_and_is_company_scoped(w):
    tx=w.tx(business_purpose='최초 확인 사실')
    w.svc.update_facts(w.owner,w.company,tx['id'],FactsInput(expected_revision=tx['revision'],business_purpose='수정 확인 사실',tax_category='standard',evidence_ids=[w.evidence],reason='원본 확인 정정'))
    r=w.svc.object_history(w.owner,w.company,'transaction',tx['id'])
    assert [x['business_purpose'] for x in r['revisions']]==['최초 확인 사실','수정 확인 사실']
    assert r['current_revision']==2
    with pytest.raises(DomainError):w.svc.object_history(w.other_owner,w.other_company,'transaction',tx['id'])
    with pytest.raises(sqlite3.IntegrityError):
        with w.db.transaction() as c:c.execute('DELETE FROM object_history')

def test_unreviewed_bank_source_exposes_scope_blocker(w):
    p=w.period();w.tx(source='unconfirmed-bank')
    r=w.svc.readiness(w.owner,w.company,p['id'])
    assert 'UNDECLARED_SOURCES' in {x['code'] for x in r['blockers']}

def test_approved_journal_digest_detects_tampering(w):
    j=w.analyze(w.tx())['journal'];j=w.svc.transition_journal(w.reviewer,w.company,j['id'],'approve',j['revision'])
    with w.db.transaction() as c:j=w.db.replace(c,w.company,'journal',j['id'],j|{'description':'tampered'},j['revision'])
    with pytest.raises(DomainError) as e:w.svc.transition_journal(w.owner,w.company,j['id'],'post',j['revision'])
    assert e.value.code=='INVALID_APPROVAL'

def test_concurrent_analysis_has_one_proposal(w):
    tx=w.tx()
    with ThreadPoolExecutor(max_workers=4) as pool:results=list(pool.map(lambda _:w.analyze(tx),range(4)))
    assert len({r['journal']['id'] for r in results})==1
    assert len(w.svc.list_objects(w.owner,w.company,'journal'))==1
