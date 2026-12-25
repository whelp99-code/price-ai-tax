"""Delimited payroll registers only. Verified with synthetic rows, not issuer files."""
import csv
import io
import re
import unicodedata
from decimal import Decimal

from .db import DomainError
from .source_tables import MAX_COLUMNS, MAX_ROWS, amount, date_value, header_key

HEADERS = {
    'paid_on': ('지급일', '지급일자', '급여지급일', 'paid_date'),
    'person_key': ('사번', '직원번호', '성명', '이름', 'person'),
    'gross': ('총급여', '지급총액', '급여총액'),
    'income_tax': ('소득세', '근로소득세'),
    'local_income_tax': ('지방소득세', 'local_tax'),
    'employee_insurance': ('근로자부담보험료', '직원부담보험료', '4대보험본인부담', '본인부담보험료'),
    'net': ('실수령액', '차인지급액', '실지급액'),
}
LABELS = {header_key(label): key for key, labels in HEADERS.items() for label in (*labels, key)}


def payroll_header(text):
    for delimiter in (',', '\t', ';', '|'):
        reader = csv.reader(io.StringIO(text), delimiter=delimiter, strict=True)
        try:
            for index, row in enumerate(reader):
                if index >= 60:
                    break
                keys = [LABELS.get(header_key(label)) for label in row]
                if HEADERS.keys() <= set(keys):
                    if re.search(r'(?<!\d)\d{6}[ \t-]*\d{7}(?!\d)', unicodedata.normalize('NFKC', text)):
                        raise DomainError('PAYROLL_RESIDENT_NUMBER', '주민등록번호를 모두 지우고 사번을 사용해 주세요.', 422)
                    return keys, reader
        except csv.Error:
            continue
    return None


def parse_payroll(text):
    header = payroll_header(text)
    if not header:
        return None
    keys, reader = header
    records, issues = [], []
    if len(keys) > MAX_COLUMNS or any(keys.count(key) != 1 for key in HEADERS):
        issues.append({'code': 'PAYROLL_HEADER_REVIEW'})
    try:
        for row in reader:
            if not row:
                continue
            if issues or reader.line_num > MAX_ROWS + 60 or len(row) != len(keys):
                issues.append({'row': reader.line_num, 'code': 'PAYROLL_ROW_INVALID'})
                break
            fields = {key: value.strip() for key, value in zip(keys, row) if key}
            person = fields['person_key']
            if not person or len(person) > 100 or person.startswith(('=', '@', '+', '-')):
                raise ValueError('PAYROLL_PERSON_INVALID')
            amounts = {}
            for key in HEADERS.keys() - {'paid_on', 'person_key'}:
                number = Decimal(amount(fields[key]) or '-1')
                if number < 0 or number != number.to_integral_value():
                    raise ValueError('PAYROLL_AMOUNT_INVALID')
                amounts[key] = int(number)
            if amounts['gross'] - amounts['income_tax'] - amounts['local_income_tax'] - amounts['employee_insurance'] != amounts['net']:
                raise ValueError('PAYROLL_NET_MISMATCH')
            values = {'paid_on': date_value(fields['paid_on'])[:10], 'person_key': person, **amounts}
            records.append({'kind': 'payroll_record', 'row': reader.line_num, 'values': values})
    except ValueError as exc:
        issues.append({'row': reader.line_num, 'code': str(exc)})
    except csv.Error:
        issues.append({'row': reader.line_num, 'code': 'CSV_SYNTAX'})
    if not records and not issues:
        issues.append({'code': 'NO_VALID_RECORDS'})
    return {'document_kind': 'payroll_register', 'parser_version': 'payroll/1', 'verification': 'synthetic_only',
            'records': [] if issues else records, 'issues': issues, 'accounting_complete': False,
            'state': 'VALIDATION_REQUIRED' if issues else 'NORMALIZED'}
