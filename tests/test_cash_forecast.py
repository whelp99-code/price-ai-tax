from datetime import date

import pytest

from price.cash_forecast import HORIZONS, _chance, _spread, backtest, forecast, outlook
from price.parties import Row
from tests.test_balances import row

CUT = date(2026, 4, 1)


def books(*transactions: Row) -> Row:
    opening = dict(id="cash", type="opening_balance", balance_type="cash", date="2026-01-01", amount=10_000)
    return dict(transactions=list(transactions), facts=[opening], allocations=[], identities={}, card_uses=[])


def test_party_delay_then_direction_median_from_settlements() -> None:
    data = books(row("new", 200, day="2026-04-01"), row("other", 300, party="다온공방", day="2026-04-01"))
    for n, lag in enumerate([2, 4, 18, 10, 12]):
        name = "한빛상사" if n < 3 else "솔빛물산"
        data["transactions"].extend([row(f"i{n}", 100+n, party=name),
                                     row(f"b{n}", 100+n, "receipt", name, f"2026-01-{lag+1:02}")])
    items = forecast(data, None, CUT, 20)["items"]
    assert [(i["date"], i["amount"]) for i in items] == [("2026-04-05", 200), ("2026-04-11", 300)]
    assert set(items[0]["ids"]) == {"new", "i0", "i1", "i2", "b0", "b1", "b2"}


def rent(month: int) -> Row:
    return row(str(month), month*100, "payment", day=f"2026-{month:02}-10", bank_nature={"value": "expense"})


@pytest.mark.parametrize("count,expected", [(2, []), (3, [-200])])
def test_monthly_threshold_and_observed_band(count: int, expected: list[int]) -> None:
    data = books(*(rent(m) for m in range(4-count, 4)))
    result = forecast(data, None, CUT, 10)
    assert [i["amount"] for i in result["items"]] == expected
    if count == 3:
        day = result["days"][8]
        assert (day["low"], day["balance"], day["high"]) == (9100, 9200, 9300)


def test_plan_replaces_one_occurrence_not_the_following_month() -> None:
    data = books(rent(1), rent(2), rent(3))
    data["facts"].append(dict(id="plan", type="planned_payment", date="2026-04-12", party="한빛상사", supply=180, tax=20))
    items = forecast(data, None, CUT, 45)["items"]
    assert [(i["basis"], i["date"], i["amount"]) for i in items] == [
        ("owner", "2026-04-12", -200), ("recurring", "2026-05-10", -200)]


def test_tax_and_first_shortfall_are_not_clipped() -> None:
    taxes = [dict(date=f"2026-04-0{n}", amount=amount, label="부가세", ids=[str(n)], status="estimated")
             for n, amount in [(3, 11_000), (4, 500)]]
    result = forecast(books(), None, CUT, 3, taxes=taxes)
    assert [d["balance"] for d in result["days"]] == [10_000, -1000, -1500]
    assert result["shortfall"] == dict(date="2026-04-03", amount=1000, ids=["cash", "3"])


def test_overdue_receivable_stays_out_of_cash() -> None:
    data = books(row("old", 100), row("paid", 100, "receipt", day="2026-01-05"),
                 row("late", 300, day="2026-02-01"))
    result = forecast(data, None, CUT, 30)
    assert result["overdue"][0]["date"] == "2026-02-05"
    assert result["items"] == [] and result["days"][-1]["balance"] == 10_100


def test_replay_freezes_training_but_scores_later_cash() -> None:
    data = books(rent(1), rent(2), rent(3), row("end", 50, "receipt", day="2026-04-11"))
    before = backtest(data, [CUT], [10])["rows"][0]
    data["transactions"].append(row("later", 220, "payment", day="2026-04-09", bank_nature={"value": "expense"}))
    data["facts"].append(dict(id="late", type="planned_payment", date="2026-04-05", party="새봄", supply=400,
                              said_at="2026-04-03"))
    result = backtest(data, [CUT], [10, 11])
    after, unknown = result["rows"]
    assert before["forecast"] == after["forecast"] == 9333 and before["actual"] == 9450
    assert (after["actual"], after["forecast_error"], after["baseline_error"], after["closer"]) == (9230, 103, 170, "forecast")
    sources = result["ids"][CUT.isoformat()]
    assert "later" not in sources["forecast"] and "later" in sources["actual"]
    assert unknown["actual"] is None and unknown["reason"]
    assert result["totals"]["forecast_error"] == 103 and result["totals"]["forecast"] == 1


def test_missing_anchor_is_unknown_not_zero() -> None:
    result = forecast({"transactions": []}, None, CUT, 1)
    assert result["days"][0]["balance"] is None and result["days"][0]["reason"]


def test_printed_time_orders_balances_and_unprinted_tail() -> None:
    data = books(row("a", 40, "receipt"), row("tail", 30, "payment"), row("z", 90, "receipt"),
                 row("next", 120, "receipt", day="2026-04-02"))
    data["identities"] = {k: dict(at=f"2026-01-01T{hour}:00:00", balance=b)
                          for k, hour, b in [("a", 12, 700), ("tail", 15, None), ("z", 10, 660)]}
    data["identities"]["next"] = dict(at="2026-04-02T09:00:00", balance=790)
    start = forecast(data, None, CUT, 1)["start"]
    assert (start["balance"], start["ids"]) == (670, ["a", "tail"])
    data["facts"] = []
    point, = backtest(data, [CUT], [1])["rows"]
    assert (point["baseline"], point["actual"], point["baseline_error"]) == (670, 790, 120)


def test_replay_relabels_from_printed_memos_not_late_owner_answers_or_hints() -> None:
    data = books(row("end", 10, "receipt", day="2026-04-12"))
    for m in range(1, 4):
        for prefix, names in [("pay", ["가람기획", "급여"]), ("ask", ["바다상회"])]:
            key = f"{prefix}{m}"
            data["transactions"].append(dict(rent(m), id=key, counterparty=key,
                                             bank_nature=dict(value="card_bill", answered_at="2026-05-01")))
            data["identities"][key] = dict(names=names, label="급여")
    point, = backtest(data, [CUT], [11])["rows"]
    assert (point["baseline"], point["forecast"]) == (8800, 8727)


@pytest.mark.parametrize("nature", ["wage", "card_bill", "social_insurance"])
def test_split_month_and_few_days_of_drift_preserve_remaining_bill(nature: str) -> None:
    data = books(*(row(f"{m}-{n}", amount, "payment", day=f"2026-{m:02}-{day:02}",
                       bank_nature={"value": nature}) for m, day in enumerate([9, 12, 10], 1)
                   for n, amount in enumerate([400, 600])),
                 row("part", 400, "payment", day="2026-04-09", bank_nature={"value": nature}))
    items = forecast(data, None, date(2026, 4, 11), 5)["items"]
    assert [(i["date"], i["amount"]) for i in items] == [("2026-04-12", -600)]


def test_no_history_uses_explained_thirty_day_fallback() -> None:
    item, = forecast(books(row("first", 250, day="2026-04-01")), None, CUT, 30)["items"]
    assert (item["date"], item["amount"]) == ("2026-05-01", 250)
    assert "30일" in item["why"]


def test_daily_debit_rate_uses_complete_months_and_preserves_won() -> None:
    data = books(*(row(str(m), amount, "payment", f"가게{m}", f"2026-{m:02}-01",
                       bank_nature={"value": "debit_card"}) for m, amount in enumerate([301, 600, 150, 900], 1)))
    result = forecast(data, None, CUT, 29)
    assert len(result["items"]) == 29 and {i["basis"] for i in result["items"]} == {"recurring"}
    assert set(result["items"][0]["ids"]) == {"1", "2", "3"}
    end = result["days"][-1]
    assert (end["low"], end["balance"], end["high"]) == (7469, 7758, 7904)


def test_backtest_evidence_once_per_cut_and_horizon_breakdown() -> None:
    data = books(rent(1), rent(2), rent(3), row("end", 150, "payment", day="2026-04-11"))
    result = backtest(data, [CUT], [1, 10])
    assert all("ids" not in r and "actual_ids" not in r for r in result["rows"])
    assert result["ids"][CUT.isoformat()]["forecast"] == ["cash", "1", "2", "3"]
    assert result["by_horizon"][1]["baseline"] == 1
    assert result["by_horizon"][10]["forecast_error"] == 83
    assert result["totals"]["baseline_error"] == 150


def test_chance_uses_only_bills_that_waited_as_long() -> None:
    usual = 1 - 2.718281828459045 ** (-10 / 30)
    assert _chance([5, 20, 25, 60], 10, 10) == pytest.approx((1 + 2 * usual) / 5)
    assert _chance([], 0, 10) == pytest.approx(usual)


def settled(share: int) -> list[Row]:
    """Four paid sales and one paid purchase that cost the given share of them."""
    rows = []
    for n in range(4):
        rows += [row(f"s{n}", 1000, day=f"2026-01-{n+1:02}"), row(f"r{n}", 1000, "receipt", day=f"2026-02-{n+1:02}")]
    return rows + [row("p", 40 * share, "purchase", "솔빛물산", "2026-01-05"), row("q", 40 * share, "payment", "솔빛물산", "2026-02-05")]


def test_money_in_brings_its_usual_supplier_cost_and_only_after_two_weeks() -> None:
    data = books(*settled(60), row("open", 9000, day="2026-03-31"))
    none = {h: [] for h in HORIZONS}
    points = {p["days"]: p["likely"] for p in outlook(data, CUT, 60, misses=none)["points"]}
    start = 10_000 + 4000 - 2400
    assert points[7] == points[14] == start
    # All four sales took 31 days; this one is a day old: 4 of 4 paid by day 60, pulled toward the usual.
    chance = (4 + 2 * (1 - 2.718281828459045 ** -2)) / 6
    assert points[60] == round(start + 9000 * chance * 0.4)


def test_a_plan_replaces_its_bill_but_a_tax_does_not_remove_the_bills_it_cites() -> None:
    data = books(*settled(60), row("open", 9000, day="2026-03-31"))
    none = {h: [] for h in HORIZONS}
    alone = outlook(data, CUT, 60, misses=none)["points"][-1]["likely"]
    tax = dict(date="2026-04-27", label="부가세", amount=500, ids=["open"], status="estimated")
    assert outlook(data, CUT, 60, [tax], none)["points"][-1]["likely"] == alone - 500
    data["facts"].append(dict(id="plan", type="planned_receipt", date="2026-04-10", party="한빛상사", supply=9000, state="ACTIVE"))
    assert outlook(data, CUT, 60, misses=none)["points"][-1]["likely"] == 10_000 + 4000 - 2400 + 9000


def test_known_plans_alone_name_the_first_short_day() -> None:
    data = books(row("a", 1000, "receipt"))
    for ident, day, kind, amount in (("x", "2026-04-03", "planned_payment", 8000), ("y", "2026-04-05", "planned_payment", 4500),
                                     ("z", "2026-04-06", "planned_receipt", 90000)):
        data["facts"].append(dict(id=ident, type=kind, date=day, party=ident, supply=amount, state="ACTIVE"))
    gap = outlook(data, CUT, 30, misses={h: [] for h in HORIZONS})["shortfall"]
    assert (gap["date"], gap["amount"]) == ("2026-04-05", 1500)


def test_spread_holds_the_wanted_share_and_never_narrows_with_distance() -> None:
    misses = {7: list(range(10, 110, 10)), 14: [1] * 10, 30: [5] * 7, 60: [500] * 10}
    assert _spread(misses, 7) == 90       # ceil(11 * 0.8) = the ninth of ten.
    assert _spread(misses, 14) == 90
    assert _spread(misses, 60) == 500
    assert _spread({h: [1] * 7 for h in HORIZONS}, 7) is None


def test_a_plan_stands_until_the_bank_shows_it() -> None:
    plan = dict(id="plan", type="planned_payment", date="2026-04-01", party="솔빛물산", supply=700, state="ACTIVE")
    data = books(row("a", 10, "receipt", day="2026-03-30"))
    data["facts"].append(plan)
    planned = lambda: [(i["date"], i["amount"]) for i in outlook(data, CUT, 7, misses={h: [] for h in HORIZONS})["known"]]
    assert planned() == [("2026-04-02", -700)]
    data["transactions"].append(row("paid", 1200, "payment", "다른 표기", "2026-04-01"))
    assert planned() == []
    data["transactions"].pop()
    plan["date"] = "2026-02-25"
    assert planned() == []
