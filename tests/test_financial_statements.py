from datetime import date
import csv
import io
from zipfile import ZipFile
import pytest
from price.financial_statements import FinancialStatements
from price.db import DomainError
from tests.test_opening_books import proposed
from price.opening_books import OpeningReview
from tests.test_inventory_books import receipt,issue
from tests.test_owner_upload_api import web


def test_statements_balance_opening_period_and_accumulated_profit(w):
    openings,plan,_=proposed(w)
    openings.approve(w.reviewer,w.company,plan['id'],OpeningReview(expected_revision=plan['revision'],reason='기초 확인'))
    openings.post(w.owner,w.company,plan['id'])
    w.post(w.tx(net=1000,tax=100,gross=1100,event_date=date(2026,9,10)))
    r=FinancialStatements(w.svc).build(w.owner,w.company,date(2026,9,1),date(2026,9,30))
    assert r['balance_sheet']['assets']==12201
    assert r['balance_sheet']['liabilities']==1201
    assert r['balance_sheet']['equity_including_profit']==11000
    assert r['balance_sheet']['difference']==0 and r['trial_balance']['difference']==0
    assert r['income_statement']['net_profit']==1000
    assert r['cash']['opening']==10000 and r['cash']['closing']==10000 and r['cash']['reconciles']
    assert r['official_tax_return'] is False


def test_cash_without_opening_stays_unknown_not_zero(w):
    w.post(w.tx())
    r=FinancialStatements(w.svc).build(w.owner,w.company,date(2026,9,1),date(2026,9,30))
    assert r['cash']['opening'] is None and r['cash']['closing'] is None
    assert any(x['code']=='OPENING_BALANCE_NOT_VERIFIED' for x in r['blockers'])


def test_cogs_is_included_in_profit_and_balance_sheet(w):
    stock,lot,_=receipt(w,cost=1001)
    order,_=issue(w,stock,quantity=3);stock.post_issue(w.owner,w.company,order['id'])
    r=FinancialStatements(w.svc).build(w.owner,w.company,date(2026,9,1),date(2026,9,30))
    assert r['income_statement']['income']==1000 and r['income_statement']['expenses']==1001
    assert r['income_statement']['net_profit']==-1
    assert r['balance_sheet']['difference']==0


def test_statement_cross_company_and_invalid_period_denied(w):
    engine=FinancialStatements(w.svc)
    with pytest.raises(DomainError):engine.build(w.other_owner,w.company,date(2026,9,1),date(2026,9,30))
    with pytest.raises(DomainError):engine.build(w.owner,w.company,date(2026,9,30),date(2026,9,1))


def test_unposted_cost_schedule_keeps_financial_report_provisional(w):
    from tests.test_book_schedules import approved
    service,plan,_=approved(w)
    r=FinancialStatements(w.svc).build(w.owner,w.company,date(2026,9,1),date(2026,9,30))
    assert any(x['code']=='SCHEDULE_NOT_POSTED' for x in r['blockers'])
    assert r['book_values_verified'] is False and r['period_closed'] is False


def test_monthly_close_groups_only_this_month_and_keeps_gate_reasons(web, w):
    _, client, path = web
    period = w.period()
    w.tx()
    w.tx()
    w.tx(kind='bank', direction='payment', tax=0, gross=1000, business_purpose='')
    w.tx(event_date='2026-10-01')
    result = client.get(path+'/owner/monthly-close?month=2026-09').json()
    assert not result['finished'] and result['total'] == 3 and result['recorded'] == 0
    groups = {g['label']: (g['count'], g['amount'], g['who']) for g in result['groups']}
    assert groups['용도를 확인할 통장 거래'] == (1, 1000, '대표')
    assert groups['장부에 반영하지 않은 계산서'] == (2, 2200, '외부 검토자')
    assert groups['수집을 확인하지 않은 자료'][0] == len(period['required_sources'])
    assert all(g['step'] for g in result['groups'])


def test_monthly_close_separates_foreign_amounts(web, w):
    _, client, path = web
    w.tx()
    w.tx(currency='USD', net=29, tax=0, gross=29)
    result = client.get(path+'/owner/monthly-close?month=2026-09').json()
    assert {(g['currency'], g['amount']) for g in result['groups'] if g['amount'] is not None} == {
        ('KRW', 1100), ('USD', 29)}


def test_closed_period_with_unverified_opening_is_not_finished(web, w):
    w.closed_period()
    _, client, path = web
    result = client.get(path+'/owner/monthly-close?month=2026-09').json()
    assert not result['finished'] and result['groups'][0]['label'] == '이전 장부 잔액 미반영'


def test_monthly_close_complete_after_posted_opening_and_close(web, w):
    openings,plan,_=proposed(w)
    openings.approve(w.reviewer,w.company,plan['id'],OpeningReview(expected_revision=plan['revision'],reason='기초 확인'))
    openings.post(w.owner,w.company,plan['id'])
    w.closed_period()
    _, client, path = web
    result = client.get(path+'/owner/monthly-close?month=2026-09').json()
    assert result['finished'] and result['groups'] == []


def test_an_answered_bank_row_is_no_longer_waiting_for_the_owner(web, w):
    from price.bank_entries import NatureAnswer
    _, client, path = web
    tx = w.tx(kind='bank', direction='payment', net=1100, tax=0, business_purpose='')
    labels = lambda: {g['label']: g['who'] for g in client.get(path+'/owner/monthly-close?month=2026-09').json()['groups']}
    assert labels()['용도를 확인할 통장 거래'] == '대표'
    w.svc.record_bank_nature(w.owner, w.company, tx['id'], NatureAnswer(expected_revision=1, value='card_bill'))
    assert '용도를 확인할 통장 거래' not in labels() and labels()['장부에 반영하지 않은 통장 거래'] == '외부 검토자'


def test_handover_neutralizes_cells_and_escapes_html(web, w):
    _, client, path = web
    for prefix in '=+-@':
        w.tx(counterparty=prefix+'<script>alert(1)</script>')
    response = client.get(path+'/owner/handover.zip?month=2026-09')
    assert response.headers['content-type'] == 'application/zip'
    with ZipFile(io.BytesIO(response.content)) as z:
        html = z.read('index.html').decode()
        assert '외부 전문가의 독립 검토가 확인되지 않았습니다' in html and '세금 신고서가 아닙니다' in html
        assert '<script>' not in html and '&lt;script&gt;' in html
        for name in z.namelist():
            if name.endswith('.csv'):
                rows = list(csv.reader(io.StringIO(z.read(name).decode('utf-8-sig')), strict=True))
                assert all(len(row) == len(rows[0]) for row in rows)
                assert all(not cell.startswith(tuple('=+-@')) for row in rows for cell in row)
        assert w.evidence in z.read('evidence.csv').decode()


def test_handover_reviewer_required_for_every_cumulative_journal(web, w):
    _, client, path = web
    w.post(w.tx(event_date='2026-08-31'))
    w.post(w.tx())
    w.post(w.tx(event_date='2026-10-01'))
    url = path+'/owner/handover.zip?month=2026-09'
    with ZipFile(io.BytesIO(client.get(url).content)) as z:
        html = z.read('index.html').decode()
        # A reviewer account is not proof of an outside person, so the notice stays.
        assert '외부 전문가의 독립 검토가 확인되지 않았습니다' in html and '작성자가 아닌 검토자 계정이 승인했습니다' in html
        rows = list(csv.reader(io.StringIO(z.read('trial.csv').decode('utf-8-sig'))))
        assert sum(int(row[1]) for row in rows[1:]) == 2200
        assert min(int(row[3]) for row in rows[1:]) < 0
        assert len(z.read('invoice.csv').decode().splitlines()) == 2
    with w.db.transaction() as c:
        c.execute("UPDATE memberships SET role='owner' WHERE user_id=?", (w.reviewer.id,))
    with ZipFile(io.BytesIO(client.get(url).content)) as z:
        html = z.read('index.html').decode()
        assert '외부 전문가의 독립 검토가 확인되지 않았습니다' in html and '작성자가 아닌 검토자 계정이 승인했습니다' not in html


@pytest.mark.parametrize('route', ['monthly-close', 'handover.zip'])
def test_monthly_reads_are_company_scoped_and_validate_month(web, w, route):
    _, client, path = web
    assert client.get(f'/api/companies/{w.other_company}/owner/{route}?month=2026-09').status_code == 404
    assert client.get(f'{path}/owner/{route}?month=2026-13').status_code == 422
