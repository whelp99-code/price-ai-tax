"""One set of tables for offline review and spreadsheet reconciliation."""
import csv
import io
import json
from collections import defaultdict
from collections.abc import Sequence
from html import escape
from zipfile import ZIP_DEFLATED, ZipFile

from .monthly_close import monthly


STYLE = """
body{max-width:1120px;margin:auto;padding:4vw;color:#203b3a;font:16px/1.6 system-ui;
overflow-wrap:anywhere;word-break:keep-all}strong{color:#904400}h1{font-size:1.6rem}
h2{font-size:1.2rem;margin:2em 0 .5em}table{border-collapse:collapse;width:100%;font-size:14px}
th,td{padding:9px;text-align:left;border-bottom:1px solid #ceddd2;font-variant-numeric:tabular-nums}
th{background:#e8f2ed}tr{break-inside:avoid}td{max-width:18em}td.num{text-align:right}td.num,td.cur{white-space:nowrap}
@media(max-width:760px){thead{display:none}table,tbody,tr{display:block}tr{margin-bottom:16px}
td,td.num{max-width:none;display:grid;grid-template-columns:6em minmax(0,1fr);text-align:left}
td:before{content:attr(data-label);font-weight:bold;color:#36604e}}
"""


def _cell(value):
    if type(value) is int:
        return value
    text = '' if value is None else str(value)
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text


def _archive(intro, tables):
    output = io.BytesIO()
    html = ['<!doctype html><html lang="ko"><meta charset="utf-8">',
            '<meta name="viewport" content="width=device-width,initial-scale=1">',
            '<title>월별 장부 검토 자료</title><style>', STYLE, '</style><body>', intro]
    with ZipFile(output, 'w', ZIP_DEFLATED) as pack:
        for filename, title, headers, rows in tables:
            stream = io.StringIO(newline='')
            writer = csv.writer(stream)
            writer.writerow(headers)
            html.append(f'<h2>{title} · {len(rows):,}건</h2>')
            if rows:
                html.append('<table><thead><tr>' + ''.join(f'<th>{h}</th>' for h in headers)
                            + '</tr></thead><tbody>')
                for row in rows:
                    writer.writerow(map(_cell, row))
                    html.append('<tr>')
                    for label, value in zip(headers, row, strict=True):
                        number = type(value) is int
                        text = f'{value:,}' if number else '미확인' if value is None else escape(str(value))
                        html.append(f'<td data-label="{label}" class="{"num" if number else "cur" if label == "통화" else ""}">{text}</td>')
                    html.append('</tr>')
                html.append('</tbody></table>')
            pack.writestr(filename + '.csv', stream.getvalue().encode('utf-8-sig'))
        pack.writestr('index.html', ''.join(html) + '</body></html>')
    return output.getvalue()


def handover(svc, actor, company, month):
    with svc.db.transaction() as c:
        svc.auth.guard(c, actor, company, ('owner', 'reviewer', 'preparer'))
        summary, report, items, txs, journals = monthly(svc, c, actor, company, month)
        name = json.loads(c.execute('SELECT body FROM companies WHERE id=?', (company,)).fetchone()[0])['name']
        reviewers = {r[0] for r in c.execute(
            "SELECT user_id FROM memberships WHERE company_id=? AND role='reviewer'", (company,))}
        reviewed = bool(journals) and all(
            j.get('approved_by') in reviewers and j['approved_by'] != j.get('author')
            and j.get('approval_hash') == svc.journal_hash(j) for j in journals)
        span = report['period']
        sources = [s for s in svc.db.list(c, company, 'source_record')
                   if s.get('lifecycle', 'CURRENT') == 'CURRENT'
                   and span['start'] <= str(s['values'].get('date'))[:10] <= span['end']]
        ids = {i for row in txs + journals for i in row.get('evidence_ids', [])}
        ids.update(s.get('evidence_id') for s in sources)
        evidence = [tuple(row) for row in c.execute(
            'SELECT id,filename,sha256 FROM blobs WHERE company_id=? ORDER BY id', (company,))
                    if row[0] in ids]
        svc.db.audit(c, company, actor.id, 'handover.exported', company, span)

    approval = '모든 확정 전표를 작성자가 아닌 검토자 계정이 승인했습니다.' if reviewed else '검토자 계정이 승인하지 않은 확정 전표가 있거나 확정 전표가 없습니다.'
    intro = f"""<strong>외부 전문가의 독립 검토가 확인되지 않았습니다</strong><h1>{escape(name)} · {summary['month']} 장부 검토 자료</h1>
    <p>{approval}</p>
    <p>{span['start']} ~ {span['end']} · 세금 신고서가 아닙니다. 세무 조정과 신고는 별도입니다.</p>
    <p>시산표와 재무상태는 월말까지 확정한 전표 누계입니다. 손익과 입출금은 이달 활동만 집계하며
    회사 계좌 간 이동은 외부 입출금에서 제외합니다. 단위는 원이며 외화 거래는 원래 통화를 표시합니다.</p>
    <p>거래와 업로드 원본은 대조용으로 서로 겹칠 수 있습니다. 미해결 사유별 금액도 합산하지 마세요.
    증빙은 집계 전표와 이달 거래·원본에 연결된 파일 목록입니다. 전표 묶음 해시: {report['source_hash']}</p>"""
    totals = defaultdict(lambda: {'debit': 0, 'credit': 0})
    for journal in journals:
        for line in journal['lines']:
            totals[line['account']][line['side']] += line['amount']
    trial = [(a['name'], totals[a['account']]['debit'], totals[a['account']]['credit'], a['debit_minus_credit'])
             for a in report['accounts']]
    statements = []
    for section, title, fields in (
        ('balance_sheet', '재무상태', {'assets':'자산', 'liabilities':'부채', 'capital':'자본금 등',
                                  'accumulated_profit_in_ledger':'누적 손익', 'equity_including_profit':'자본 합계', 'difference':'차이'}),
        ('income_statement', '손익', {'income':'수익', 'expenses':'비용', 'net_profit':'순이익'}),
        ('cash', '현금', {'opening':'시작 잔액', 'received':'입금', 'paid':'출금', 'net_movement':'순변동', 'closing':'마지막 잔액'}),
    ):
        statements.extend((title, label, report[section][key]) for key, label in fields.items())
    directions = {'receipt':'입금', 'payment':'출금', 'sale':'매출', 'purchase':'매입'}
    tables: list[tuple[str, str, tuple[str, ...], Sequence[tuple[object, ...]]]] = [
        ('open', '미해결 항목', ('사유','담당','다음 단계','대상 ID','상세','통화','금액'), items),
        ('statements', '재무제표', ('구분','항목','금액(원)'), statements),
        ('trial', '합계잔액시산표', ('계정','차변','대변','차변−대변'), trial),
    ]
    for kind, title in [('invoice','계산서'), ('bank','통장 거래')]:
        rows = [(t['event_date'], directions[t['direction']], t['counterparty'], t['currency'],
                 t['net'], t['tax'], t['gross'], t['id'], ', '.join(t['evidence_ids']))
                for t in txs if t['kind'] == kind]
        tables.append((kind, title, ('날짜','구분','거래처','통화','세전 금액','세액','합계','거래 ID','증빙 ID'), rows))
    originals = [(s['values']['date'], s['kind'], s['values'].get('description', ''),
                  s['values'].get('gross'), s['id'], s.get('evidence_id')) for s in sources]
    tables.append(('sources','업로드 원본 내역',('날짜','종류','내용','금액','원본 ID','증빙 ID'), originals))
    tables.append(('evidence','증빙 목록',('증빙 ID','파일명','SHA-256'), evidence))
    return _archive(intro, tables)
