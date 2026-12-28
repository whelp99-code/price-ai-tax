from price.morning_brief import brief, text
from tests.test_balances import row
from tests.test_cash_forecast import CUT, books


def test_duplicate_and_first_large_payee_use_printed_identity() -> None:
    data = books(*(row(k, 1_500_000, "payment", k, "2026-03-31", bank_nature=None) for k in ("공사갑", "공사을")))
    data["identities"] = {k: {"names": ["새솔상회"]} for k in ("공사갑", "공사을")}
    report = brief(data, CUT)
    assert [(a["kind"], a["party"]) for a in report["unusual"]] == [
        ("duplicate", "새솔상회"), ("first_large", "새솔상회")]
    assert report["change"] == -3_000_000 and len(report["questions"]) == 2
    assert report["unusual"][0]["ids"] == ["공사갑", "공사을"]


def test_outlier_compares_only_earlier_payments() -> None:
    data = books(*(row(str(n), 100, "payment", day=f"2026-03-0{n}") for n in range(1, 4)),
                 row("odd", 450, "payment", day="2026-03-31"))
    alert, = brief(data, CUT)["unusual"]
    assert (alert["kind"], alert["usual"], alert["amount"]) == ("outlier", 100, 450)


def test_quiet_day_ignores_tomorrow() -> None:
    future = row("future", 9_000_000, "payment", day="2026-04-02")
    report = brief(books(future), CUT)
    # Without any bank record up to today, yesterday's change is unknown; with one, a day without moves is zero.
    assert (report["balance"], report["change"]) == (10_000, None) and "증감 확인 필요" in text(report)
    assert brief(books(future, row("old", 10, "payment", day="2026-03-02")), CUT)["change"] == 0
    assert not any(report[k] for k in ("yesterday", "unusual", "overdue", "due_soon", "questions", "shortfall"))
    assert "10,000원" in text(report)


def test_busy_text_keeps_shortfall_and_fits_twelve_lines() -> None:
    data = books(*(row(str(n), 50, "payment", "가람\n상사", "2026-03-31", bank_nature=None) for n in range(15)))
    taxes = [dict(date="2026-04-03", label="예상 세금", amount=20_000, ids=["tax"], status="estimated")]
    report = brief(data, CUT, taxes)
    message = text(report)
    assert len(message.splitlines()) <= 12
    assert "10,750원" in message and "2026-04-03" in message and "가람 상사" in message
