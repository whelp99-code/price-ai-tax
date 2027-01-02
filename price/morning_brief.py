"""A read-only Korean morning summary. Nothing is sent."""
from collections import defaultdict
from datetime import date, timedelta
from typing import Sequence

from .bank_entries import trade_name
from .card_uses import debit_links
from .cash_forecast import EVERYDAY, _median, _snapshot, debts_said, forecast, outlook
from .labels import Row as LabelRow, propose
from .parties import Row


def _alerts(bank: list[Row], yesterday: str) -> list[Row]:
    history = defaultdict(list)
    groups = defaultdict(list)
    for t in bank:
        if t["amount"] >= 0 or t["event_date"] > yesterday:
            continue
        key = trade_name(t["party"])
        if t["event_date"] < yesterday:
            history[key].append(t)
        else:
            groups[key, t["gross"]].append(t)
    alerts = []
    for (party, amount), group in groups.items():
        prior = history[party]
        ids = [t["id"] for t in group]
        payment = dict(date=yesterday, party=group[0]["party"], amount=amount, ids=ids, status="estimated")
        if len(group) > 1:
            alerts.append(dict(payment, kind="duplicate", why="같은 금액을 여러 번 보냈어요"))
        if not prior and amount >= 1_000_000:
            alerts.append(dict(payment, kind="first_large", why="처음으로 큰돈을 보낸 곳이에요"))
        if len(prior) >= 3:
            usual = _median([t["gross"] for t in prior])
            if amount >= 3 * usual or 3 * amount <= usual:
                alerts.append(dict(payment, kind="outlier", why="평소와 금액 차이가 커요", usual=usual,
                                   ids=ids + [t["id"] for t in prior]))
    return alerts


def brief(books: Row, as_of: date, taxes: Sequence[Row] = (), misses: dict[int, list[int]] | None = None) -> Row:
    """Yesterday's net change, next week’s movements and first 30-day shortage."""
    snapshot = _snapshot(books, as_of)
    ahead = outlook(books, as_of, 30, taxes, misses)
    schedule = forecast(books, None, as_of, 30, taxes)
    start = schedule["start"]
    yesterday = (as_of - timedelta(1)).isoformat()
    bank = snapshot["bank"]
    cards = debit_links(books.get("card_uses", []), bank, as_of)
    moves: list[Row] = [dict(date=yesterday, party=t["party"], amount=t["amount"], status="confirmed",
                  ids=[t["id"]] + ([cards[t["id"]]] if t["id"] in cards else []))
             for t in bank if t["event_date"] == yesterday]
    unanswered = [t for t in bank
                  if (t.get("bank_nature") or {}).get("value") in (None, "unknown")]
    prompts = [LabelRow(id=t["id"], event_date=t["event_date"], direction=t["direction"],
                        counterparty=t["party"], gross=t["gross"], memo=t.get("memo") or "") for t in unanswered]
    questions = [dict(date=t["event_date"], party=t["party"], amount=t["amount"], ids=[t["id"]],
                      reason=p["reason"] if p["decision"] == "ask" else "입출금 용도를 확인해 주세요.")
                 for t, p in zip(unanswered, propose([], prompts, []), strict=True)]
    questions.extend(schedule["undated"])
    unusual = _alerts(bank, yesterday)
    questions.sort(key=lambda q: -abs(q["amount"] or 0))
    soon = [i for i in schedule["items"] if i["date"] <= (as_of + timedelta(7)).isoformat() and i["party"] != EVERYDAY]
    soon.sort(key=lambda i: -abs(i["amount"] or 0))
    shortage = ahead["shortfall"]
    headline = "오늘 확인할 특이사항이 없어요."
    if shortage:
        headline = f"{shortage['date']}에 {shortage['amount']:,}원이 부족할 것으로 보여요."
    elif start["reason"]:
        headline = start["reason"]
    elif ahead["unplanned"] and ahead["unplanned"]["left_now"] < 0:
        headline = "지급일을 모르는 줄 돈까지 모두 내면 통장이 모자라요."
    elif unusual or schedule["overdue"] or questions:
        headline = "확인이 필요한 거래가 있어요."
    elif soon:
        headline = "일주일 안에 예정된 입출금이 있어요."
    return dict(date=as_of.isoformat(), balance=start["balance"], ids=start["ids"], reason=start["reason"],
                status=start["status"], change=sum(m["amount"] for m in moves) if any(t["event_date"] <= yesterday for t in bank) else None,
                change_ids=[i for m in moves for i in m["ids"]], yesterday=moves, overdue=schedule["overdue"],
                due_soon=soon, unplanned=ahead["unplanned"], unusual=unusual, questions=questions, shortfall=shortage,
                expected=ahead["points"][-1] if ahead["points"] else None, headline=headline)


def text(brief: Row) -> str:
    """Keep each category visible even on busy days."""
    balance = brief["balance"]
    shown = "확인 필요" if balance is None else f"{balance:,}원"
    change = "확인 필요" if brief["change"] is None else f"{brief['change']:+,}원"
    lines = [f"{brief['date']} 잠정 잔액 {shown} · 어제 증감 {change}", brief["headline"]]
    if (point := brief["expected"]) and point["likely"] is None:
        lines.append(f"{point['days']}일 뒤 예상 잔액은 {point['reason']}")
    elif point:
        width = "" if point["low"] is None else f" (보통 {point['low']:,}원에서 {point['high']:,}원 사이)"
        lines.append(f"{point['days']}일 뒤 예상 잔액 {point['likely']:,}원{width}")
    if debts := debts_said(brief["unplanned"]):
        lines.append(debts)
    for key, title in (("unusual", "주의"), ("overdue", "예정일 지남"), ("due_soon", "일주일 내"),
                       ("questions", "확인 필요"), ("yesterday", "어제")):
        rows = brief[key]
        for index, row in enumerate(rows[:2]):
            signed = -row["amount"] if key == "unusual" else row["amount"]
            amount = "금액 미정" if signed is None else f"{signed:+,}원"
            note = row.get("why", row.get("reason", "")) if key in ("questions", "unusual") else ""
            more = f" 외 {len(rows)-2}건" if index == 1 and len(rows) > 2 else ""
            lines.append(f"{title} {row['date'] or '날짜 미정'} {row['party']} {amount} {note}{more}")
    return "\n".join(" ".join(line.split()) for line in lines[:12])  # What matters most stands first.
