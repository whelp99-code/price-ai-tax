from __future__ import annotations
import re
"""S2 scratch path: dry-run, optional /tmp load, hometax reconciliation.

Does not open the demo database or the company database.
"""

import hashlib
import csv
import io
import argparse
import json
from datetime import date
import secrets
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

from price.auth import Actor
from price.db import Database, digest
from price.models import CompanyInput
from price.notion_finance_map import MapReport, Mapped, Hold, is_exempt, map_snapshot, purchase_match_verdict
from price.owner_decisions import load_decisions
from price.ingest_safety import text_decode
from price.service import Service

FORBIDDEN = {
    Path("/home/jm/orca/projects/price/.data/demo.sqlite3").resolve(),
    Path("/home/jm/.local/share/price/company.sqlite3").resolve(),
}
NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
APPROVAL_DIGITS = 24
CSV_PURCHASE_NAME_MARKERS = ("매입", "buyhometax", "hometax_purchase")
CSV_SALES_NAME_MARKERS = ("매출", "sellhometax")
_APPROVAL_COMPACT = re.compile(r"^[0-9]{24}$")
_KRW_EXACT = re.compile(r"^[+-]?(?:0|[1-9]\d{0,2}(?:,\d{3})+|[1-9]\d*)$")
_EXPORT_PERIOD = re.compile(r"_(\d{8})_(\d{8})(?:\.[^.]+)?$")
_ISSUE_DATE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
_PERIOD_NAME = re.compile(
    r"^(?:hometax_purchase_etax|hometax_purchase)_(\d{8})_(\d{8})\.csv$",
    re.IGNORECASE,
)


def assert_scratch(path: Path) -> Path:
    resolved = path.resolve()
    if resolved in FORBIDDEN or resolved.name in {"demo.sqlite3", "company.sqlite3"}:
        raise SystemExit("refusing demo or company database")
    if not str(resolved).startswith("/tmp/"):
        raise SystemExit("scratch database must live under /tmp")
    return resolved


def _cell_ref(ref: str) -> tuple[int, int]:
    col = "".join(ch for ch in ref if ch.isalpha())
    row = int("".join(ch for ch in ref if ch.isdigit()))
    n = 0
    for ch in col:
        n = n * 26 + ord(ch) - 64
    return n, row


def _store_approval(
    found: dict[str, tuple[int, int, int]],
    approval: str,
    amounts: tuple[int, int, int],
) -> None:
    if approval in found and found[approval] != amounts:
        raise SystemExit("duplicate hometax approval with different amounts")
    found[approval] = amounts


def _try_exact_krw(raw: str) -> int | None:
    try:
        return _exact_krw(raw, "금액")
    except SystemExit:
        return None


def _exact_krw(raw: str, label: str) -> int:
    text = raw.strip()
    if text in {"", "-", "+"}:
        raise SystemExit(f"hometax {label} is empty")
    if not _KRW_EXACT.fullmatch(text):
        raise SystemExit(f"hometax {label} is not an exact integer")
    negative = text.startswith("-")
    digits = text[1:] if text[0] in "+-" else text
    value = int(digits.replace(",", ""))
    return -value if negative else value


def _decode_hometax_text(raw: bytes) -> str:
    """Reuse the shared decoder so sniff and body use one encoding."""
    try:
        text, _encoding = text_decode(raw)
    except ValueError as exc:
        raise SystemExit(f"hometax csv encoding rejected: {exc}") from exc
    return text


def _csv_is_hometax_purchase(path: Path) -> bool:
    """True only for an explicitly marked purchase export.

    Shared amount columns, or a generic hometax name, are not a purchase
    marker. SellHomeTax/매출 is never a purchase source. A selected file
    whose header lacks 승인번호/합계금액/공급가액/세액 fails closed.
    """
    folded = path.name.casefold()
    if any(marker in folded for marker in CSV_SALES_NAME_MARKERS):
        return False
    if not any(marker in folded for marker in CSV_PURCHASE_NAME_MARKERS):
        return False
    return True


def _iso_day(raw: str) -> str:
    text = (raw or "").strip()
    if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", text):
        return text
    compact = text.replace("-", "")
    if re.fullmatch(r"20\d{6}", compact):
        return f"{compact[0:4]}-{compact[4:6]}-{compact[6:8]}"
    return ""


def _biz_digits(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    return digits if len(digits) == 10 else ""


def _aux_key(biz: str, issue: str, gross: str) -> str:
    day = _iso_day(issue)
    number = _biz_digits(biz)
    if not day or not number or not str(gross).lstrip("-").isdigit():
        return ""
    return f"{number}|{day}|{int(gross)}"


def apply_auxiliary_matches(report: MapReport) -> int:
    """Pair non-24 Hometax rows by supplier number, issue date, and gross.

    A 24-digit approval is never rewritten onto this key. An unpaired row stays
    out of holds and out of the pass gate; the caller counts it as a warning.
    """
    keys: set[str] = set()
    for item in (*report.loaded, *report.holds):
        if getattr(item, "classification", "") != "매입":
            continue
        if _APPROVAL_COMPACT.fullmatch(getattr(item, "approval", None) or ""):
            continue
        issue = getattr(item, "issue_date", None)
        gross = getattr(item, "gross", None)
        if not isinstance(issue, date) or isinstance(gross, bool) or not isinstance(gross, int):
            continue
        key = _aux_key(getattr(item, "supplier_biz", ""), issue.isoformat(), str(gross))
        if key:
            keys.add(key)
    warnings = 0
    for item in report.hometax_separate:
        key = _aux_key(item.get("supplier_biz", ""), item.get("issue_date", ""), item.get("gross", ""))
        if key and key in keys:
            item["auxiliary_matched"] = "1"
        else:
            item["auxiliary_matched"] = "0"
            warnings += 1
    return warnings


def _separate_non_digit_approval(
    path: Path,
    row: str,
    approval: str,
    net: int,
    tax: int,
    gross: int,
    separate: list[dict[str, str]],
    found_held: dict[str, tuple[int, int, int]],
    supplier_biz: str = "",
    issue_date: str = "",
) -> None:
    identity = _approval_identity(approval)
    amounts = (net, tax, gross)
    _store_held_approval(found_held, identity, amounts)
    _append_separate(
        separate,
        {
            "file": path.name,
            "row": row,
            "approval_id": identity,
            "approval_tail": approval[-4:],
            "net": str(net),
            "tax": str(tax),
            "gross": str(gross),
            "supplier_biz": _biz_digits(supplier_biz),
            "issue_date": _iso_day(issue_date),
            "reason": "approval is not exactly 24 digits after hyphen removal; not coerced",
        },
    )


def _read_hometax_xlsx(
    path: Path,
    found: dict[str, tuple[int, int, int]],
    separate: list[dict[str, str]],
    found_held: dict[str, tuple[int, int, int]],
) -> None:
    with zipfile.ZipFile(path) as book:
        shared: list[str] = []
        if "xl/sharedStrings.xml" in book.namelist():
            root = ET.fromstring(book.read("xl/sharedStrings.xml"))
            for node in root.findall("m:si", NS):
                shared.append("".join(t.text or "" for t in node.findall(".//m:t", NS)))
        sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
        rows: dict[int, dict[int, str]] = {}
        for cell in sheet.findall(".//m:c", NS):
            col, row = _cell_ref(cell.get("r"))
            value_node = cell.find("m:v", NS)
            value = value_node.text if value_node is not None else ""
            if cell.get("t") == "s" and value != "":
                value = shared[int(value)]
            rows.setdefault(row, {})[col] = value
    for row_no, cols in rows.items():
        approval = cols.get(2, "").strip()
        net_raw = cols.get(9, "")
        tax_raw = cols.get(10, "")
        gross_raw = cols.get(11, "")
        if (approval, net_raw.strip(), tax_raw.strip(), gross_raw.strip()) == (
            "승인번호", "공급가액", "세액", "합계금액"
        ):
            continue
        amounts_blank = not any(value.strip() for value in (net_raw, tax_raw, gross_raw))
        if amounts_blank and approval in {"", "매입 전자세금계산서", "전자세금계산서 매입내역"}:
            continue
        if not approval:
            raise SystemExit(f"hometax xlsx row {row_no} has amounts but a blank approval")
        compact = approval.replace("-", "").replace(" ", "")
        exact_approval = bool(_APPROVAL_COMPACT.fullmatch(compact))
        net = _try_exact_krw(net_raw)
        tax = _try_exact_krw(tax_raw)
        gross = _try_exact_krw(gross_raw)
        amounts_exact = net is not None and tax is not None and gross is not None
        if not amounts_exact:
            raise SystemExit(f"hometax xlsx row {row_no} amount is not an exact integer")
        if not exact_approval:
            assert net is not None and tax is not None and gross is not None
            if net + tax != gross:
                raise SystemExit(f"hometax xlsx row {row_no} supply+tax!=gross")
            _separate_non_digit_approval(path, str(row_no), approval, net, tax, gross, separate, found_held)
            continue
        assert net is not None and tax is not None and gross is not None
        if net + tax != gross:
            raise SystemExit(f"hometax xlsx row {row_no} supply+tax!=gross")
        _store_approval(found, compact, (net, tax, gross))


def _approval_identity(raw: str) -> str:
    compact = raw.strip().replace("-", "").replace(" ", "").casefold()
    return hashlib.sha256(compact.encode("utf-8")).hexdigest()


def _separate_key(item: dict[str, str]) -> tuple[str, str, str, str, str]:
    return (
        item.get("approval_id", ""),
        item.get("net", ""),
        item.get("tax", ""),
        item.get("gross", ""),
        item.get("reason", ""),
    )


def _append_separate(separate: list[dict[str, str]], item: dict[str, str]) -> None:
    key = _separate_key(item)
    if any(_separate_key(existing) == key for existing in separate):
        return
    separate.append(item)

def _store_held_approval(
    found_held: dict[str, tuple[int, int, int]],
    approval: str,
    amounts: tuple[int, int, int],
) -> None:
    """Same non-digit approval, same amounts: once. Different amounts: reject."""
    if approval in found_held and found_held[approval] != amounts:
        raise SystemExit("duplicate hometax approval with different amounts")
    found_held[approval] = amounts



def _read_hometax_csv(
    path: Path,
    found: dict[str, tuple[int, int, int]],
    separate: list[dict[str, str]],
    found_held: dict[str, tuple[int, int, int]],
) -> None:
    raw = path.read_bytes()
    text = _decode_hometax_text(raw)
    reader = csv.DictReader(io.StringIO(text))
    fields = reader.fieldnames or []
    required = ("승인번호", "합계금액", "공급가액", "세액")
    missing = [name for name in required if name not in fields]
    if missing:
        raise SystemExit("hometax csv missing columns: " + ",".join(missing))
    for index, row in enumerate(reader, start=2):
        approval_raw = (row.get("승인번호") or "").strip()
        gross_raw = row.get("합계금액") or ""
        net_raw = row.get("공급가액") or ""
        tax_raw = row.get("세액") or ""
        amount_blank = not any(part.strip() for part in (gross_raw, net_raw, tax_raw))
        zero_placeholder = all(
            (not part.strip()) or part.strip() in {"0", "+0", "-0"}
            for part in (gross_raw, net_raw, tax_raw)
        )
        if not approval_raw and (amount_blank or zero_placeholder):
            continue
        gross = _exact_krw(gross_raw, "합계금액")
        net = _exact_krw(net_raw, "공급가액")
        tax = _exact_krw(tax_raw, "세액")
        if net + tax != gross:
            raise SystemExit(f"hometax csv row {index} supply+tax!=gross")
        if not approval_raw:
            raise SystemExit(f"hometax csv row {index} has amounts but a blank approval")
        compact = approval_raw.replace("-", "").replace(" ", "")
        if not _APPROVAL_COMPACT.fullmatch(compact):
            _separate_non_digit_approval(
                path,
                str(index),
                approval_raw,
                net,
                tax,
                gross,
                separate,
                found_held,
                supplier_biz=row.get("공급자사업자등록번호") or "",
                issue_date=row.get("작성일자") or "",
            )
            continue
        _store_approval(found, compact, (net, tax, gross))


def read_hometax_purchases(directory: Path) -> dict[str, tuple[int, int, int]]:
    found, _separate = read_hometax_purchase_sources(directory)
    return found


def read_hometax_purchase_sources(
    directory: Path,
    period: tuple[date, date] | None = None,
) -> tuple[dict[str, tuple[int, int, int]], list[dict[str, str]]]:
    """Read xlsx (current dir only) and explicitly marked purchase CSV files.

    A CSV is read only when its name marks a purchase export
    (매입/BuyHomeTax/hometax_purchase). Generic hometax names and shared
    amount columns are not enough. SellHomeTax/매출 is excluded.
    A selected file missing one of 승인번호/합계금액/공급가액/세액 fails closed.
    Only approvals that are exactly 24 digits after hyphen removal are matched.
    Non-24 approvals are held individually, never digit-coerced. XLSX blank
    rows and explicit headers/titles are skipped; malformed data amounts
    fail closed regardless of approval length. CSV amounts must be integers,
    and a blank CSV approval with nonzero amounts fails closed.
    A 24-digit approval with a blank or non-integer amount fails closed.
    Every parsed amount tuple must satisfy 공급가액+세액=합계금액.
    The same held approval and amounts from overlapping files is listed once.
    The same held approval with different amounts is rejected, not summed.
    Negatives stay.
    Amounts are (net, tax, gross) = CSV 공급가액/세액/합계금액.
    UTF-8/CP949 decoding reuses price.ingest_safety.text_decode for the whole file.
    Identical approval+amounts across xlsx and CSV are stored once.
    When a period is resolved, only files whose filename period is that window
    are read. An extra purchase CSV or XLSX is rejected, not merged.
    """
    if period is not None:
        _reject_unverified_period_sources(directory, period)
    found: dict[str, tuple[int, int, int]] = {}
    separate: list[dict[str, str]] = []
    found_held: dict[str, tuple[int, int, int]] = {}
    for path in sorted(directory.glob("TAX_*BuyHomeTax.xlsx")):
        if not path.is_file():
            continue
        if period is not None and _source_issue_period(path) != period:
            raise SystemExit("unverified purchase file outside the resolved export period: " + path.name)
        _read_hometax_xlsx(path, found, separate, found_held)
    for path in sorted(directory.rglob("*")):
        if path.suffix.casefold() != ".csv" or not _csv_is_hometax_purchase(path) or not path.is_file():
            continue
        if period is not None and _source_issue_period(path) != period:
            raise SystemExit("unverified purchase file outside the resolved export period: " + path.name)
        _read_hometax_csv(path, found, separate, found_held)
    return found, separate


def tail(value: str) -> str:
    return value[-4:] if value else ""


def _strict_purchase_amounts(item: object) -> tuple[int, int, int] | None:
    values = []
    for name in ("net", "tax", "gross"):
        value = getattr(item, name, None)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        values.append(value)
    return values[0], values[1], values[2]


def _matched_purchase_approvals(report: MapReport, hometax: dict[str, tuple[int, int, int]]) -> set[str]:
    """Intersect purchase approvals with Hometax original amounts.

    A complete strict integer triple must equal the source row. A hold is not
    promoted when net, tax, and gross are all absent or any of them is not a strict int.
    """
    matched: set[str] = set()
    for item in (*report.loaded, *report.holds):
        approval = getattr(item, "approval", None)
        if getattr(item, "classification", "") != "매입" or not approval or approval not in hometax:
            continue
        if getattr(item, "held", False) is True:
            continue
        amounts = _strict_purchase_amounts(item)
        if amounts is None or hometax[approval] != amounts:
            continue
        matched.add(approval)
    return matched


def dry_run_text(report: MapReport, hometax: dict[str, tuple[int, int, int]]) -> str:
    apply_auxiliary_matches(report)
    matched = _matched_purchase_approvals(report, hometax)
    warnings = sum(1 for item in report.hometax_separate if item.get("auxiliary_matched") != "1")
    lines = [
        f"rows {report.rows}",
        f"class {json.dumps(report.by_class, ensure_ascii=False)}",
        f"purchase_notion_gross {report.purchase_notion_gross()}",
        f"purchase_count {report.by_class.get('매입', 0)}",
        f"sale_count {report.by_class.get('매출', 0)}",
        f"other {report.by_class.get('기타입금', 0) + report.by_class.get('기타출금', 0)}",
        f"holds {len(report.holds)}",
        f"loadable {len(report.loaded)}",
        f"loadable_purchase_gross {report.purchase_loaded_gross()}",
        f"hometax_purchase_count {len(hometax)}",
        f"hometax_purchase_gross {sum(item[2] for item in hometax.values())}",
        f"hometax_matched_gross {sum(hometax[key][2] for key in matched)}",
        f"hometax_separate_count {len(report.hometax_separate)}",
        f"hometax_separate_gross {sum(int(item.get('gross') or 0) for item in report.hometax_separate)}",
        f"hometax_separate_non_digit {len(report.hometax_separate)}",
        f"hometax_only_warning {warnings}",
    ]
    for hold in report.holds:
        lines.append(
            "HOLD "
            + " ".join(
                [
                    f"page…{tail(hold.page_id)}",
                    hold.classification,
                    f"gross={hold.gross}",
                    f"approval…{hold.approval_tail}",
                    hold.reason,
                ]
            )
        )
    return "\n".join(lines)


def load_twice(path: Path, report: MapReport) -> dict:
    path = assert_scratch(path)
    if path.exists():
        path.unlink()
    db = Database(path)
    svc = Service(db)
    company, actor = svc.auth.bootstrap(
        CompanyInput(name="scratch-s2"),
        "scratch-s2",
        secrets.token_urlsafe(18),
    )
    assert str(db.path.resolve()) == str(path)
    first = _insert_all(svc, db, actor, company, report.loaded)
    second = _insert_all(svc, db, actor, company, report.loaded)
    with db.connect() as c:
        gross = c.execute(
            "SELECT coalesce(sum(json_extract(body,'$.gross')),0) FROM objects WHERE company_id=? AND kind='transaction' AND json_extract(body,'$.direction')='purchase'",
            (company,),
        ).fetchone()[0]
        count = c.execute(
            "SELECT count(*) FROM objects WHERE company_id=? AND kind='transaction'",
            (company,),
        ).fetchone()[0]
    return {
        "db": str(path),
        "first_inserted": first["inserted"],
        "first_deduplicated": first["deduplicated"],
        "second_inserted": second["inserted"],
        "second_deduplicated": second["deduplicated"],
        "purchase_gross": int(gross),
        "transactions": int(count),
    }


def _insert_all(svc: Service, db: Database, actor: Actor, company: str, rows: list[Mapped]) -> dict:
    inserted = deduplicated = 0
    for item in rows:
        rec = svc.create_transaction(actor, company, item.draft)
        if rec["deduplicated"]:
            deduplicated += 1
        else:
            inserted += 1
        _link_approval(db, company, item, rec["id"])
    return {"inserted": inserted, "deduplicated": deduplicated}


def _link_approval(db: Database, company: str, item: Mapped, object_id: str) -> None:
    approval = item.keys.get("hometax-approval")
    if not approval:
        return
    body_hash = digest(item.draft.model_dump(mode="json"))
    namespace = "hometax-approval"
    with db.transaction() as c:
        old = c.execute(
            "SELECT object_id, body_hash FROM external_ids WHERE company_id=? AND namespace=? AND external_id=?",
            (company, namespace, approval),
        ).fetchone()
        if old:
            if old["object_id"] != object_id or old["body_hash"] != body_hash:
                raise SystemExit("hometax approval key conflict; not overwritten")
            return
        c.execute(
            "INSERT INTO external_ids VALUES(?,?,?,?,?)",
            (company, namespace, approval, body_hash, object_id),
        )


def _purchase_hold(item) -> bool:
    return getattr(item, "classification", "") == "매입"

def _calendar_stamp(raw: str, label: str) -> date:
    if len(raw) != 8 or not raw.isdigit():
        raise SystemExit(f"{label} is not YYYYMMDD")
    try:
        parsed = date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError as exc:
        raise SystemExit(f"{label} is not a calendar date") from exc
    if parsed.isoformat().replace("-", "") != raw:
        raise SystemExit(f"{label} is not a calendar date")
    return parsed


def parse_period_arg(raw: str, label: str) -> date:
    text = raw.strip()
    if len(text) == 8 and text.isdigit():
        return _calendar_stamp(text, label)
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        return _calendar_stamp(text.replace("-", ""), label)
    raise SystemExit(f"{label} must be YYYY-MM-DD or YYYYMMDD")


def period_from_export_name(name: str) -> tuple[date, date] | None:
    """Verified purchase-export filename only. A generic dated name is not a query window."""
    match = _PERIOD_NAME.fullmatch(name)
    if not match:
        return None
    start = _calendar_stamp(match.group(1), "filename period start")
    end = _calendar_stamp(match.group(2), "filename period end")
    if start > end:
        raise SystemExit("filename period start is after end")
    return start, end


def resolve_purchase_period(
    directory: Path,
    start: date | None = None,
    end: date | None = None,
) -> tuple[date, date]:
    """Explicit dates, or exactly one verified export filename. Never min/max row dates."""
    files = [
        path
        for path in sorted(directory.rglob("*"))
        if path.is_file() and path.suffix.casefold() == ".csv" and _csv_is_hometax_purchase(path)
    ]
    named = [(path, parsed) for path in files if (parsed := period_from_export_name(path.name))]
    if start is None and end is None:
        if len(named) != 1:
            raise SystemExit(
                "purchase period missing: pass --period-start and --period-end, "
                "or provide exactly one hometax_purchase_etax_YYYYMMDD_YYYYMMDD.csv"
            )
        period = named[0][1]
        _reject_unverified_period_sources(directory, period)
        return period
    if start is None or end is None:
        raise SystemExit("period start and end must both be set")
    if start > end:
        raise SystemExit("period start is after end")
    conflicts = [path.name for path, parsed in named if parsed != (start, end)]
    if conflicts:
        raise SystemExit("explicit period disagrees with filename period: " + ",".join(conflicts))
    period = (start, end)
    _reject_unverified_period_sources(directory, period)
    return period


def _source_issue_period(path: Path) -> tuple[date, date] | None:
    """Verified purchase-export filename period. A generic dated name is not verified."""
    if path.suffix.casefold() != ".csv":
        return None
    return period_from_export_name(path.name)


def _reject_unverified_period_sources(directory: Path, period: tuple[date, date]) -> None:
    """Filename validation and ingestion reject the same unverified purchase files.

    Unrelated CSV files stay excluded. Explicit dates do not waive an extra file.
    """
    extras: list[str] = []
    for path in sorted(directory.glob("TAX_*BuyHomeTax.xlsx")):
        if path.is_file() and _source_issue_period(path) != period:
            extras.append(path.name)
    for path in sorted(directory.rglob("*")):
        if not path.is_file() or path.suffix.casefold() != ".csv" or not _csv_is_hometax_purchase(path):
            continue
        if _source_issue_period(path) != period:
            extras.append(path.name)
    if extras:
        raise SystemExit("unverified purchase file outside the resolved export period: " + ",".join(extras))


def purchase_period_report(
    report: MapReport,
    period: tuple[date, date],
    evidence: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """Bucket Notion purchases by original issue date. Amount is not identity."""
    start, end = period
    if start > end:
        raise SystemExit("period start is after end")
    notion = {
        item.approval: (item.net, item.tax, item.gross)
        for item in (*report.loaded, *report.holds)
        if getattr(item, "classification", "") == "매입"
        and _APPROVAL_COMPACT.fullmatch(getattr(item, "approval", None) or "")
        and item.net is not None
        and item.tax is not None
        and item.gross is not None
    }
    in_count = out_count = missing_count = 0
    in_gross = out_gross = 0
    missing_rows: list[str] = []
    blocked = False
    for item in (*report.loaded, *report.holds):
        if getattr(item, "classification", "") != "매입":
            continue
        issued = getattr(item, "issue_date", None)
        if not isinstance(issued, date):
            missing_count += 1
            blocked = True
            missing_rows.append(
                f"page…{tail(getattr(item, 'page_id', ''))} "
                f"approval…{getattr(item, 'approval_tail', '') or tail(getattr(item, 'approval', '') or '')} "
                "issue date missing or unparseable; not a snapshot timestamp"
            )
            continue
        gross = item.gross or 0
        if start <= issued <= end:
            in_count += 1
            in_gross += gross
        else:
            out_count += 1
            out_gross += gross
    links: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in evidence or []:
        approval = str(item.get("approval") or "")
        if not _APPROVAL_COMPACT.fullmatch(approval) or approval in seen:
            continue
        seen.add(approval)
        observed = notion.get(approval)
        held = any(
            getattr(row, "approval", None) == approval and getattr(row, "held", False)
            for row in (*report.loaded, *report.holds)
        )
        gross = int(item["gross"])
        if observed is None:
            same = [
                row
                for row in (*report.loaded, *report.holds)
                if getattr(row, "classification", "") == "매입" and row.gross == gross
            ]
            state = "candidate" if same else "no-evidence"
            detail = (
                "same gross only; not the same transaction"
                if same
                else "no notion approval or amount evidence"
            )
        elif observed == (int(item["net"]), int(item["tax"]), gross) and not held:
            state = "match"
            detail = "complete approval key and original amounts agree"
        elif held and observed == (int(item["net"]), int(item["tax"]), gross):
            state = "held-amount-agree"
            detail = "complete approval key and original amounts agree, but the notion row is held; not a loaded match"
        else:
            state = "conflict"
            detail = "complete approval key with different original amounts"
        links.append(
            {
                "state": state,
                "approval_tail": approval[-4:],
                "gross": gross,
                "issue_date": str(item.get("issue_date") or ""),
                "detail": detail,
            }
        )
    return {
        "period_start": start.isoformat(),
        "period_end": end.isoformat(),
        "in_count": in_count,
        "in_gross": in_gross,
        "out_count": out_count,
        "out_gross": out_gross,
        "missing_issue_date_count": missing_count,
        "missing_rows": missing_rows,
        "blocked": blocked,
        "links": links,
    }


def scope_purchase_report(report: MapReport, period: tuple[date, date]) -> MapReport:
    """Keep non-purchases unchanged; only dated, in-window purchases may load or match."""
    start, end = period

    def included(item: Mapped | Hold) -> bool:
        return item.classification != "매입" or (
            isinstance(item.issue_date, date) and start <= item.issue_date <= end
        )

    scoped = MapReport(
        loaded=[item for item in report.loaded if included(item)],
        holds=[item for item in report.holds if included(item)],
        hometax_separate=list(report.hometax_separate),
    )
    for item in scoped.loaded:
        scoped.rows += 1
        scoped.by_class[item.classification] = scoped.by_class.get(item.classification, 0) + 1
    scoped.rows += len(scoped.holds)
    return scoped


def _append_period(lines: list[str], period_report: dict[str, object] | None) -> None:
    if not period_report:
        lines.append("| purchase issue period |  | NOT_RUN; unscoped gross is not a period match |")
        return
    lines.append(
        "| purchase issue period | "
        + f"{period_report['period_start']}..{period_report['period_end']} inclusive | "
        + "query window, not min/max dates |"
    )
    lines.append(
        f"| notion purchases inside period | {period_report['in_count']} | gross {period_report['in_gross']} |"
    )
    lines.append(
        "| notion purchases outside period | "
        + f"{period_report['out_count']} | gross {period_report['out_gross']}; excluded from period match |"
    )
    lines.append(
        "| notion purchases missing issue date | "
        + f"{period_report['missing_issue_date_count']} | "
        + ("FAIL; PASS blocked" if period_report["blocked"] else "none")
    )
    for row in period_report["missing_rows"]:
        lines.append(f"- ISSUE_DATE_MISSING {row}")
    for link in period_report["links"]:
        lines.append(
            f"- PERIOD_LINK {link['state']} approval…{link['approval_tail']} "
            + f"gross={link['gross']} issue={link['issue_date']} {link['detail']}"
        )

def reconciliation(
    report: MapReport,
    hometax: dict[str, tuple[int, int, int]],
    load: dict | None,
    period_report: dict[str, object] | None = None,
) -> str:
    if period_report:
        report = scope_purchase_report(report, (
            date.fromisoformat(str(period_report["period_start"])),
            date.fromisoformat(str(period_report["period_end"])),
        ))
    apply_auxiliary_matches(report)
    hometax_gross = sum(item[2] for item in hometax.values())
    held_gross = sum(item.gross or 0 for item in report.holds if _purchase_hold(item))
    loaded_gross = report.purchase_loaded_gross()
    verdict = purchase_match_verdict(report.purchase_taxable_gross(), hometax_gross, report.holds)
    separate = report.hometax_separate
    warnings = [item for item in separate if item.get("auxiliary_matched") != "1"]
    purchase_holds = [item for item in report.holds if _purchase_hold(item)]
    unmatched = {
        item.approval
        for item in (*report.loaded, *report.holds)
        if getattr(item, "classification", "") == "매입"
        and _APPROVAL_COMPACT.fullmatch(getattr(item, "approval", None) or "")
        and item.approval not in hometax
        and not is_exempt(item)
    }
    if purchase_holds or unmatched or (period_report and period_report.get("blocked")):
        verdict = {
            "status": "FAIL",
            "gap": verdict["gap"],
            "hold_explains": verdict["hold_explains"],
        }
    lines = [
        "| item | value | status |",
        "|---|---:|---|",
        f"| notion purchase rows | {report.by_class.get('매입', 0)} | counted |",
        f"| notion purchase gross | {report.purchase_notion_gross()} | source sum, includes hold |",
        f"| hold purchase gross | {held_gross} | excluded from load; not fixed |",
        f"| loadable purchase gross | {loaded_gross} | notion gross minus hold |",
        f"| hometax purchase rows | {len(hometax)} | numeric approvals; letters listed separately |",
        f"| hometax purchase gross | {hometax_gross} | target |",
        f"| unmatched notion purchase approvals | {len(unmatched)} | excluded from match |",
        f"| hometax only warning | {len(warnings)} | 홈택스에만 있음 |",
        "| hometax target vs loaded | "
        + f"{hometax_gross} vs {loaded_gross} | {verdict['status']} gap={verdict['gap']} |",
        f"| hold_explains |  | {verdict['hold_explains']} |",
        "| sales external match | "
        + f"{report.by_class.get('매출', 0)} rows | NOT_RUN |",
        "| core5 8-row OUT 96536000 | not used | not the purchase total |",
        "| bank 60/67 | cited from RECON-20260930 | NOT_RUN |",
    ]
    if load:
        lines.append(f"| scratch second inserts | {load['second_inserted']} | {'ok' if load['second_inserted']==0 else 'FAIL'} |")
        lines.append(f"| scratch purchase gross | {load['purchase_gross']} | scratch only |")
        lines.append(f"| scratch path | {load['db']} | not demo, not company |")
    lines.append("")
    lines.append("Holds:")
    for hold in report.holds:
        lines.append(
            f"- page…{tail(hold.page_id)} {hold.classification} gross={hold.gross} "
            f"approval…{getattr(hold, 'approval_tail', '') or tail(getattr(hold, 'approval', '') or '')} "
            f"{getattr(hold, 'reason', '')}"
        )
    lines.append("")
    lines.append("Draft only. Not a filed return. Sales per-invoice files were not compared.")
    separate = getattr(report, "hometax_separate", [])
    separate_gross = sum(int(item.get("gross") or 0) for item in separate)
    matched = _matched_purchase_approvals(report, hometax)
    matched_gross = sum(hometax[key][2] for key in matched)
    lines.append(f"| hometax matched approvals | {len(matched)} | purchase intersection only |")
    lines.append(f"| hometax matched gross | {matched_gross} | purchase intersection only |")
    lines.append(f"| hometax separate approvals | {len(separate)} | not coerced |")
    lines.append(f"| hometax separate gross | {separate_gross} | excluded from match target |")
    lines.append(f"| hometax all-row gross | {hometax_gross + separate_gross} | matched plus separate |")
    if period_report:
        notion_gross = report.purchase_notion_gross()
        all_gross = hometax_gross + separate_gross
        lines.append(
            "| hometax all-row target vs period notion | "
            + f"{all_gross} vs {notion_gross} | gap={all_gross - notion_gross}; "
            + f"separate {separate_gross} + numeric-target-minus-notion {hometax_gross - notion_gross} |"
        )
    for item in warnings:
        lines.append(
            "- 홈택스에만 있음 approval…"
            + f"{item.get('approval_tail', '')} file={item.get('file', '')} "
            + f"row={item.get('row', '')} net={item.get('net', '')} "
            + f"tax={item.get('tax', '')} gross={item.get('gross', '')} {item.get('reason', '')}"
        )
    _append_period(lines, period_report)
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--hometax-dir", type=Path, required=True)
    parser.add_argument("--load", type=Path)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--decisions", type=Path)
    parser.add_argument("--period-start")
    parser.add_argument("--period-end")
    args = parser.parse_args()
    payload = json.loads(args.snapshot.read_text())
    period = resolve_purchase_period(
        args.hometax_dir,
        parse_period_arg(args.period_start, "period start") if args.period_start else None,
        parse_period_arg(args.period_end, "period end") if args.period_end else None,
    )
    hometax, separate = read_hometax_purchase_sources(args.hometax_dir, period)
    report = map_snapshot(payload["finance"], hometax, load_decisions(args.decisions))
    report.hometax_separate = separate
    period_report = purchase_period_report(report, period)
    report = scope_purchase_report(report, period)
    text = dry_run_text(report, hometax)
    print(text)
    load = load_twice(args.load, report) if args.load else None
    if load:
        print(json.dumps({k: v for k, v in load.items()}, ensure_ascii=False))
    table = reconciliation(report, hometax, load, period_report)
    print(table)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(text + "\n" + (json.dumps(load, ensure_ascii=False) if load else "") + "\n" + table + "\n")


if __name__ == "__main__":
    main()
