"""Failures an outside review reproduced once. Each test names what went wrong."""
import json
import shutil
import subprocess
import sys
from calendar import monthrange
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from price import card_uses, cash_forecast, clobe_ledger, insight_routes, labels, owner_facts, parties, provisional
from price.api import create_app
from price.ask import answer, tax_schedule
from price.balances import open_balances
from price.bank_entries import NatureAnswer
from price.db import DomainError
from price.models import AllocationInput
from price.owner_facts import OwnerFacts
from price.parties import identify
from tests.conftest import PASSWORD, World
from tests.test_card_uses import ITEM
from tests.test_owner_decisions_and_clobe import _decision, _tx
from price.clobe_ledger import unique_transactions

ROOT = Path(__file__).resolve().parents[1]
DAY = date(2026, 9, 20)
YEAR = (date(2026, 1, 1), date(2026, 12, 31))


def row(ident: str, direction: str, net: int, when: str = "2026-09-01", party: str = "가상상사", use: str = "", tax: int = 0, **more) -> dict:
    kind = "bank" if direction in ("payment", "receipt") else "invoice"
    return dict(id=ident, kind=kind, direction=direction, event_date=when, counterparty=party, gross=net + tax, net=net, tax=tax,
                **(dict(bank_nature=dict(value=use, origin="owner")) if use else {}), **more)


def books(*rows: dict, facts=(), links=(), who=None, cards=()) -> dict:
    return dict(transactions=list(rows), identities=who or {}, allocations=list(links), card_uses=list(cards), facts=list(facts))


def plan(ident: str, when: str, amount: int, party: str) -> dict:
    return dict(id=ident, type="planned_payment", party=party, date=when, supply=amount, state="ACTIVE")


CASH = dict(id="cash", type="opening_balance", balance_type="cash", party="가상은행", date="2026-01-01", amount=10_000, state="ACTIVE")


# A page small enough to run the real scripts of the owner screen in node.
BROWSER = """
const fs = require('node:fs'), vm = require('node:vm'), nodes = {};
class Node { constructor() { this.children = []; this.dataset = {}; this.hidden = false; this.textContent = ''; }
  append(...x) { this.children.push(...x); } replaceChildren(...x) { this.children = x; } get childElementCount() { return this.children.length; }
  addEventListener(name, run) { (this.on ??= {})[name] = run; } setAttribute() {} remove() {} text() { return this.textContent + this.children.map(x => x.text()).join(' '); } }
const el = q => nodes[q] ??= new Node();
const ctx = { Headers, console, document: { querySelector: el, createElement: () => new Node(), querySelectorAll: q => q === '.owner-view' ? [el('#view-money')] : [] }, setInterval() {}, fetch: () => new Promise(() => {}) };
ctx.window = ctx; vm.createContext(ctx);
for (const f of ['step_up', 'owner', 'discrepancies', 'money']) vm.runInContext(fs.readFileSync(process.argv[1] + '/' + f + '.js', 'utf8'), ctx);
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node is needed to run the page's own scripts")
def test_the_next_login_never_sees_the_last_company_while_loading() -> None:
    script = BROWSER + """
const money = el('#view-money'); money.id = 'view-money';
const page = { as_of: '2026-09-20', balance: 12345, balance_on: '2026-09-20', points: [], known: [], receivable: { total: 5000, parties: [{ party: '첫회사고객', total: 5000, invoices: [] }], told: { amount: 0 } }, payable: { total: 0, parties: [], told: { amount: 0 } }, year: { profit: 77, lines: [], questions: [], assumptions: [] }, corporate_tax: { total: 0 }, vat: { due: 0, later: [] }, taxes: { paid: 0, due: 0, rows: [], payments: [], refunded: 0, insurance: 0 }, plans: [], to_confirm: [], unplanned: null, closing: null };
const session = id => ({ csrf: id, companies: [{ id, name: id }] });
(async () => {
  ctx.refresh = async () => {};
  ctx.fetch = async () => ({ ok: true, status: 200, json: async () => page });
  await ctx.acceptSession(session('A')); await new Promise(setImmediate);
  const before = money.text().includes('첫회사고객');
  const box = (node = money) => node.placeholder ? node : node.children.map(box).find(Boolean);
  box().value = '적던 질문';
  await ctx.refreshMoney();
  const typed = box().value;
  let late; ctx.fetch = () => new Promise(done => { late = done; }); ctx.refreshMoney();
  ctx.fetch = async () => ({ ok: false, status: 401, json: async () => ({}) });
  await ctx.request('/api/companies/A/owner/home').catch(() => {});
  const expired = money.text().includes('첫회사고객');
  late({ ok: true, status: 200, json: async () => page }); await new Promise(setImmediate); await new Promise(setImmediate);
  const afterLateReply = money.text().includes('첫회사고객');
  ctx.fetch = () => new Promise(() => {});
  await ctx.acceptSession(session('B'));
  const nextCompany = money.text().includes('첫회사고객');
  ctx.fetch = async () => ({ ok: true, status: 200, json: async () => page });
  await ctx.refreshMoney();
  console.log(JSON.stringify({ before, typed, expired, afterLateReply, nextCompany, nextTyped: box().value ?? '' }));
})();
"""
    done = subprocess.run(["node", "-e", script, str(ROOT / "price/static")], capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(done.stdout) == {"before": True, "typed": "적던 질문", "expired": False, "afterLateReply": False, "nextCompany": False, "nextTyped": ""}


@pytest.mark.parametrize("field,text", [("cardNumber", "* 4000001234567899"), ("cardNumber", "4000-0012-3456*7899"),
                                        ("note", "4000 0012 3456 7899"), ("note", "4000.0012.3456.7899"), ("note", "카드4000/0012/3456/7899 결제"), ("businessItems", "4000 - 0012 - 3456 - 7899"), ("memberStoreName", "상점 4000001234567899")])
def test_a_whole_card_number_is_hidden_wherever_it_stands(w: World, field: str, text: str) -> None:
    card_uses.import_card_uses(w.svc, w.owner, w.company, [dict(ITEM, **{field: text})])
    kept, = card_uses.load_card_uses(w.svc, w.owner, w.company)
    digits = "".join(c for c in kept[field] if c.isdigit())
    assert "123456" not in digits and len(digits) <= 10


def test_a_sale_written_while_the_page_is_read_is_in_the_next_page(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(insight_routes, "today", lambda: DAY)
    w.tx()
    load = provisional.load

    def interrupted(*args):
        read = load(*args)
        w.tx(counterparty="둘째 고객", net=2000, tax=200, gross=2200)
        return read
    with TestClient(create_app(w.db.path)) as client:
        client.headers["x-csrf-token"] = client.post("/api/login", json=dict(username=w.owner.username, password=PASSWORD)).json()["csrf"]
        path = f"/api/companies/{w.company}/owner/money"
        monkeypatch.setattr(provisional, "load", interrupted)
        client.get(path)
        monkeypatch.setattr(provisional, "load", load)
        assert client.get(path).json()["year"]["revenue"] == 3000


def test_a_changed_bank_original_is_a_conflict_and_not_a_new_balance(w: World, tmp_path: Path) -> None:
    with w.db.transaction() as c:
        c.execute("UPDATE memberships SET role='viewer' WHERE user_id=?", (w.other_owner.id,))
    bank = _tx(1, "2026-11-18", 9000, out=1000, name="가상임원")
    (tmp_path / "inv-1.json").write_text('{"content":[]}')
    (tmp_path / "decisions.json").write_text("[" + _decision("2026-11-18", 1000, "가상임원", "advance").model_dump_json() + "]")
    seen = []
    for changed in ({}, dict(afterBalance=50000), dict(transactionAt="2026-12-25T09:00:00", outAmount=700, afterBalance=50000)):
        (tmp_path / "tx-1.json").write_text(json.dumps(dict(content=[dict(bank, **changed)])))
        done = json.loads(subprocess.check_output([sys.executable, str(ROOT / "scripts/clobe_ledger_import.py"), "--db", str(w.db.path), "--after", "2026-11-19" if changed else "2026-11-01",
                                                   "--export-dir", str(tmp_path), "--apply", "--backup-dir", str(tmp_path / "b"), "--decisions", str(tmp_path / "decisions.json")]
                                                  if not changed else [sys.executable, str(ROOT / "scripts/clobe_ledger_import.py"), "--db", str(w.db.path), "--after", "2026-12-31",
                                                   "--export-dir", str(tmp_path), "--apply", "--backup-dir", str(tmp_path / "b")], timeout=60))
        kept = provisional.load(w.svc, w.owner, w.company)
        paid, = [t for t in kept["transactions"] if t["kind"] == "bank"]
        seen.append((done["identified"], done["identity_conflicts"] == ([paid["id"]] if changed else []), kept["identities"][paid["id"]]["balance"]))
        # The advance the owner declared is a claim on him, not a cost.
        assert provisional.statement(kept, *YEAR)["profit"] == 0
    assert seen == [(1, True, 9000), (0, True, 9000), (0, True, 9000)]


def test_money_set_aside_for_a_later_bill_does_not_pay_another(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    w.tx(net=100000, tax=0, gross=100000, tax_category="exempt")
    cash = w.tx(kind="bank", direction="receipt", net=100000, tax=0, gross=100000)
    later = w.tx(net=100000, tax=0, gross=100000, tax_category="exempt", counterparty="다른 고객", event_date="2026-10-05")
    w.svc.allocate(w.owner, w.company, AllocationInput(bank_id=cash["id"], invoice_id=later["id"], amount=100000, reason="배분"))
    known = provisional.load(w.svc, w.owner, w.company)
    assert insight_routes.money(known, DAY)["receivable"]["total"] == 100000
    assert answer("받을 돈 얼마야?", known, DAY)["figures"][0]["amount"] == 100000


def test_an_allocation_stands_when_the_invoice_is_cancelled_later() -> None:
    link = dict(id="l", bank_id="r", invoice_id="i", amount=1000)
    result = open_balances([row("i", "sale", 1000), row("r", "receipt", 1000), row("a", "sale", -1000, "2026-09-11")], [link], DAY, [])
    assert result["receivable"]["total"] == -1000  # The customer paid for a cancelled sale.


def test_a_small_transfer_is_not_cut_below_zero_by_a_fee() -> None:
    rows = [row("p", "purchase", 10000), row("pay", "payment", 10500, use="invoice_settlement"),
            row("small", "payment", 300, "2026-09-12", use="invoice_settlement"), row("p2", "purchase", 5000)]
    who = {k: dict(transfer="타행송금") for k in ("pay", "small")}
    assert open_balances(rows, [], DAY, [], who)["payable"]["total"] == 4700


def test_a_replayed_cancellation_takes_the_purchase_away(w: World) -> None:
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=0, cancelType="NONE",
                    usedAt="2026-03-01T21:00:00", memberStoreName="가상문구", memberStoreCorpNo="1", memberStoreType="문구")
    profits = []
    for kind, back in (("NONE", 0), ("PARTIAL_CANCEL", 1000), ("NONE", 0), ("FULL_CANCEL", 11000), ("PARTIAL_CANCEL", 1000)):
        card_uses.import_card_uses(w.svc, w.owner, w.company, [dict(approval, cancelType=kind, canceledKrwAmount=back)])
        profits.append(provisional.statement(provisional.load(w.svc, w.owner, w.company), *YEAR)["profit"])
    assert profits == [-11000, -10000, -10000, 0, 0]  # An older export never brings the money back.


@pytest.mark.parametrize("amount", ["123.90", True, "abc"])
def test_a_card_amount_that_is_not_whole_won_is_refused(amount: object) -> None:
    with pytest.raises(DomainError):
        card_uses.purchases([dict(approvalNo="1", cardNo="4*7", usedKrwAmount=amount, usedAt="2026-03-01")])


def test_two_cards_at_one_shop_are_two_purchases() -> None:
    filed, = card_uses.purchases([dict(ITEM, cardNumber="5000****1234", usedDate="2026-03-01", memberStoreRegNumber="1")])
    seen, = card_uses.purchases([dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=1100, usedAt="2026-03-01", memberStoreCorpNo="1")])
    assert len(card_uses.expense_rows([filed, seen], [], DAY)) == 2


def test_an_automatic_label_cannot_replace_a_persons_answer(w: World) -> None:
    paid = w.tx(kind="bank", direction="payment", tax=0, net=1100, counterparty="급여이체")
    said = w.svc.record_bank_nature(w.owner, w.company, paid["id"], NatureAnswer(expected_revision=1, value="owner_related"))
    guess, = labels.propose([], [said], [])
    with w.db.transaction() as c, pytest.raises(DomainError) as refused:
        labels.save(w.svc, c, w.owner, w.company, [(guess, said["revision"])])
    assert refused.value.code == "ANSWERED_BY_PERSON"


def test_paying_last_months_bill_is_not_this_months_cost() -> None:
    known = books(row("i", "purchase", 10000, "2026-08-25", expense_kind="supplies_expense"), row("p", "payment", 10000, use="invoice_settlement"))
    months = [provisional.statement(known, date(2026, m, 1), date(2026, m, 28))["profit"] for m in (8, 9)]
    assert months == [-10000, 0] and provisional.statement(known, *YEAR)["profit"] == -10000


def test_the_months_of_depreciation_add_up_to_the_year() -> None:
    fact = dict(id="f", date="2026-03-10", type="asset_in_use", party="가상상사", supply=100000, life=5, method="straight", state="ACTIVE",
                link="i", start_date="2026-03-10")
    known = books(row("i", "purchase", 100000, "2026-03-10"), facts=[fact])
    whole = provisional.statement(known, *YEAR)["profit"]
    months = [provisional.statement(known, date(2026, m, 1), date(2026, m, 28))["profit"] for m in range(1, 13)]
    assert months[:2] == [0, 0] and all(m < 0 for m in months[2:]) and sum(months) == whole


def test_one_payment_is_not_two_costs() -> None:
    fact = dict(id="f", type="accrued_cost", date="2026-09-02", party="가상상사", supply=1000, tax=0, state="ACTIVE", note="supplies_expense", link="b")
    known = books(row("s", "sale", 5000), row("p", "purchase", 1000), row("b", "payment", 1000), facts=[fact],
                  links=[dict(id="l", bank_id="b", invoice_id="p", amount=1000)])
    result = provisional.statement(known, *YEAR)
    # Counting it twice once hid behind an 'unknown' line of minus the same amount.
    assert {line["code"]: line["amount"] for line in result["lines"]} == {"revenue": 5000, "cost_of_sales": 1000}
    assert result["profit"] == 4000 and result["range"] == {"low": 4000, "high": 4000}


def test_an_untyped_purchase_is_named_as_an_assumption() -> None:
    assert "1건 120,000원" in provisional.statement(books(row("i", "purchase", 120000)), *YEAR)["assumptions"][0]


def test_the_next_vat_is_one_quarter_and_a_paid_year_end_is_not_due_again() -> None:
    known = books(row("a", "sale", 10000, "2026-02-01", tax=1000), row("b", "sale", 20000, "2026-05-01", tax=2000))
    vat = insight_routes.money(known, date(2026, 6, 10))["vat"]
    assert (vat["due"], vat["due_on"], [v["due"] for v in vat["later"]]) == (1000, "2026-04-27", [2000])
    for day, more in ((date(2026, 4, 27), []), (date(2026, 5, 10), [2000])):
        late = insight_routes.money(known, day)["vat"]  # Unpaid on its day and some weeks after: still first.
        assert (late["due"], late["due_on"], [v["due"] for v in late["later"]]) == (1000, "2026-04-27", more)
    april = insight_routes.money(known, date(2026, 4, 10))["vat"]
    assert (april["due"], april["due_on"]) == (1000, "2026-04-27")
    assert [answer(f"{n}분기 부가세 얼마야?", known, date(2026, 5, 10))["figures"][0]["amount"] for n in (1, 2)] == [1000, 2000]
    paid = books(row("s", "sale", 10000, "2026-12-01", tax=1000), row("p", "payment", 1000, "2027-01-11", party="세무서", use="vat"))
    assert not [t for t in tax_schedule(paid, date(2027, 1, 15)) if t["label"] == "부가세"]


def test_a_smaller_vat_payment_closes_the_quarter_without_a_card_credit() -> None:
    use = dict(ITEM, id="card", usedDate="2026-03-10", deductionStatus="NON_DEDUCTIBLE")
    known = books(row("s", "sale", 10000, "2026-02-01", tax=1000), row("p", "payment", 900, "2026-04-27", "세무서", "vat"), cards=[use])
    result = provisional.statement(known, *YEAR)
    less, = [line for line in result["lines"] if line["code"] == "vat_settled_less"]
    assert result["vat"]["quarters"][0]["card_input"] == 0 and (less["amount"], less["confirmed"], less["estimated"]) == (-100, 0, -100)


@pytest.mark.parametrize("question,word", [("점심에 얼마 썼어?", "점심"), ("커피에 얼마 썼어?", "커피"), ("이번 달에 점심으로 쓴 돈 얼마야?", "점심"),
                                           ("재료비 얼마 나갔어?", "재료비"), ("금요일에 나간 돈 얼마야?", "금요일"), ("올해 머나먼상사 매출 합계가 얼마야?", "머나먼상사"),
                                           ("푸른돌포장에서 올해 우리 계좌로 보내 온 돈이 다 얼마죠", "푸른돌포장"), ("올해푸른돌기획에송금한돈얼마", "푸른돌기획"),
                                           ("푸른빗장 이름으로 올해 통장에 들어온 돈 좀 더해 봐", "푸른빗장")])
def test_a_part_that_cannot_be_cut_out_is_offered_as_the_whole(question: str, word: str) -> None:
    known = books(row("w", "payment", 1000, party="가상직원", use="wage"), row("c", "payment", 7000, party="가상카드", use="card_bill"), row("s", "sale", 9000))
    asked = answer(question, known, DAY)
    assert (asked["status"], asked["figures"]) == ("unsure", []) and word in asked["text"]
    whole = answer(question, known, DAY, asked["options"][0]["intent"])
    assert whole["status"] == "answered" and "따로 본 금액이 아닙니다" in whole["text"]


def test_plain_words_about_money_are_not_mistaken_for_a_part() -> None:
    known = books(row("w", "payment", 1000, party="가상직원", use="wage"))
    for question in ("9월엔 통장에서 얼마 나갔어?", "올해 통장에서 나간 돈 얼마야?", "이번 달에 은행 계좌에서 나간 돈"):
        assert answer(question, known, DAY)["figures"][0]["amount"] == 1000, question


def test_one_name_under_two_business_numbers_is_asked_back() -> None:
    known = books(row("a", "sale", 1000), row("b", "sale", 2000), who={k: dict(party="가상상사", party_id=n) for k, n in (("a", "1112223333"), ("b", "4445556666"))})
    asked = answer("가상상사 매출 얼마야?", known, DAY)
    assert asked["figures"] == [] and "3333" in asked["text"] and "6666" in asked["text"]


def test_a_customers_sales_include_work_without_an_invoice() -> None:
    known = books(row("s", "sale", 1000), facts=[dict(id="f", type="unbilled_sale", party="가상상사", date="2026-09-02", supply=3000, tax=0, state="ACTIVE")])
    figures = [answer(q, known, DAY)["figures"][0]["amount"] for q in ("올해 매출 얼마야?", "가상상사 매출 얼마야?", "가상상사 매출 계산서 얼마야?")]
    assert figures == [4000, 4000, 1000]


def test_two_years_are_added_and_an_empty_ledger_is_not_zero() -> None:
    known = books(row("a", "sale", 1000, "2025-12-01"), row("b", "sale", 2000))
    assert answer("작년부터 지금까지 매출 얼마야?", known, DAY)["figures"][0]["amount"] == 3000
    assert answer("올해 이익 얼마야?", books(), DAY)["figures"] == []


def test_a_shortage_that_is_already_here_or_unknown_is_never_zero() -> None:
    minus = books(row("b", "payment", 100, use="wage", balance=-500))
    assert answer("돈 모자라는 날 있어?", minus, DAY)["figures"][0]["amount"] == 500
    tax = dict(date="2026-09-22", label="부가세", amount=None, ids=["t"], status="unknown")
    blind = cash_forecast.outlook(books(facts=[CASH]), DAY, 7, [tax])
    assert blind["uncertain"] and blind["points"][-1]["likely"] is None and blind["shortfall"] is None


def test_another_payees_money_does_not_carry_out_a_plan() -> None:
    other = books(row("o", "payment", 6000, "2026-09-20", use="wage"), facts=[CASH, plan("p", "2026-09-20", 6000, "가상금속")])
    assert cash_forecast.outlook(other, DAY, 30)["shortfall"]["amount"] == 2000
    twice = [CASH, plan("p1", "2026-09-19", 3000, "가상금속"), plan("p2", "2026-09-20", 3000, "가상금속")]
    once = books(row("o", "payment", 3000, "2026-09-20", "가상금속"), facts=twice)
    assert [i["ids"] for i in cash_forecast.outlook(once, DAY, 30)["known"]] == [["p2"]]


def test_the_latest_anchor_wins_whether_printed_or_stated() -> None:
    known = books(row("b", "receipt", 100, "2026-03-01", balance=2000), facts=[dict(CASH, date="2026-06-01", amount=11000)])
    assert cash_forecast.outlook(known, DAY, 7)["start"]["balance"] == 11000


def test_a_replay_learns_nothing_from_later_answers_or_withdrawals() -> None:
    def known(answered: bool, **state) -> dict:
        rows = [row(str(m), "payment", 300, f"2026-0{m}-10", "가상직원", memo="급여") for m in (6, 7, 8, 9)]
        if answered:
            for t in rows:
                t["bank_nature"] = dict(value="owner_related", origin="owner", answered_at="2026-10-10")
        return books(*rows, row("end", "receipt", 1, "2026-10-01"), facts=[dict(CASH, **state)])
    results = [cash_forecast.backtest(k, [DAY], [7])["rows"] for k in (known(False), known(True), known(True, state="WITHDRAWN", updated_at="2026-11-01"))]
    assert results[0][0]["forecast"] is not None and results[0] == results[1] == results[2]


def test_every_forecast_figure_names_all_the_rows_it_rests_on() -> None:
    known = books(row("i", "sale", 100000), facts=[CASH, plan("p1", "2026-09-21", 6000, "가상금속"), plan("p2", "2026-09-22", 6000, "가상문구")])
    view = cash_forecast.outlook(known, DAY, 30)
    assert view["shortfall"]["ids"] == ["cash", "p1", "p2"] and {"cash", "i", "p1", "p2"} <= set(view["points"][-1]["ids"])
    assert "i" in cash_forecast.backtest(known, [DAY], [30])["ids"][DAY.isoformat()]["forecast"]
    page = insight_routes.money(known, DAY)
    assert page["balance_ids"] == ["cash"] and all(page[k]["ids"] for k in ("shortfall", "vat", "corporate_tax")) and all(p["ids"] for p in page["points"])


@pytest.mark.parametrize("changed", [dict(transactionAt="2026-12-25T09:00:00"), dict(outAmount=700), dict(outAmount=0, inAmount=1000)])
def test_a_known_number_with_another_movement_identifies_nothing(changed: dict) -> None:
    paid = row("t", "payment", 1000, "2026-11-18", "가상임원")
    item = dict(transactionId=1, transactionAt="2026-11-18T09:00:00", transactionName="가상임원", inAmount=0, outAmount=1000, afterBalance=9000)
    assert "t" in identify([paid], {}, {"t": "clobe-tx:1"}, [], [item])
    assert identify([paid], {}, {"t": "clobe-tx:1"}, [], [dict(item, **changed)]) == {}


@pytest.mark.parametrize("question", ["옆집 빵집은 올해 얼마 벌었대?", "친구네 회사는 올해 이익이 얼마래?"])
def test_somebody_elses_money_is_not_ours(question: str) -> None:
    assert answer(question, books(row("s", "sale", 9000)), DAY)["status"] == "refused"


def unbilled(ident: str, amount: int, party: str = "가상고객", when: str = "2026-12-20", kind: str = "unbilled_sale") -> dict:
    return dict(id=ident, type=kind, party=party, date=when, supply=amount, tax=amount // 10, state="ACTIVE", status="estimated",
                link=None, note="", said_at="2026-12-21T00:00:00")


def later(ident: str, net: int, when: str = "2026-12-31", arrived: str = "2026-12-31T09:00:00", direction: str = "sale", party: str = "가상고객") -> dict:
    return row(ident, direction, net, when, party, tax=net // 10, created_at=arrived)


@pytest.mark.parametrize("bills,revenue,told", [
    ([], 1000, 0),
    ([later("i", 1000)], 1000, 0),
    ([later("i", 400), later("j", 600)], 1000, 0),
    ([later("i", 400)], 1000, 1),
    ([later("small", 300, "2026-12-22"), later("i", 1000)], 1300, 0),
    ([later("old", 1000, "2026-12-01", "2026-12-02T09:00:00")], 2000, 0),
    ([later("i", 1000, party="다른고객")], 1000, 1),  # Asked about, and counted once until the owner says.
    ([later("old", 500, "2026-12-01", "2026-12-02T09:00:00"), later("i", 1000, party="다른고객")], 2500, 0),  # The company told is known, and this is another one.
])
def test_an_invoice_that_arrives_later_replaces_what_the_owner_told(bills: list, revenue: int, told: int) -> None:
    known, today = books(*bills, facts=[unbilled("f", 1000)]), date(2026, 12, 31)
    result = provisional.statement(known, *YEAR)
    assert (result["revenue"], result["profit"], len(result["assumptions"] + result["to_confirm"]), result["balance_check"]["difference"]) == (revenue, revenue, told, 0)
    assert answer("올해 매출 얼마야?", known, today)["figures"][0]["amount"] == revenue
    own = revenue - sum(b["net"] for b in bills if b["counterparty"] != "가상고객")
    assert sum(f["amount"] for f in answer("가상고객 올해 매출 얼마야?", known, today)["figures"]) == own


def test_a_later_supplier_bill_is_one_cost_and_its_vat_counts() -> None:
    known = books(later("b", 600, direction="purchase", party="가상공급"), facts=[unbilled("c", 600, "가상공급", kind="unbilled_cost")])
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], result["vat"]["due"], result["balance_check"]["difference"]) == (-600, -60, 0)


def test_work_of_one_year_billed_in_the_next_is_sold_once() -> None:
    known = books(later("i", 1000, "2027-01-05", "2027-01-05T09:00:00"), facts=[unbilled("f", 1000)])
    this_year = provisional.statement(known, *YEAR)
    # 2027 has no tax schedule yet, but its revenue and VAT are plain sums.
    next_year = provisional.statement(known, date(2027, 1, 1), date(2027, 1, 31))
    assert (this_year["revenue"], next_year["revenue"], next_year["vat"]["due"]) == (1000, 0, 100)


def test_a_plan_without_a_known_company_is_the_only_open_bill_of_that_amount() -> None:
    bill = later("i", 100_000)
    known = books(bill, facts=[CASH, dict(id="p", type="planned_receipt", party="연말 공사 잔금", date="2027-01-10", supply=110_000, state="ACTIVE")])
    view = cash_forecast.outlook(known, date(2026, 12, 31), 30)
    assert view["points"][-1]["likely"] == 10_000 + 110_000


def test_a_card_bill_of_next_january_is_not_a_cost_of_march() -> None:
    bill = dict(plan("b", "2027-01-15", 5000, "가상카드"), note="card_bill")
    use = dict(ITEM, id="u", cardCompany="가상카드", usedDate="2026-12-20", totalAmount=3000, supplyAmount=3000, taxAmount=0, deductionStatus="NON_DEDUCTIBLE")
    known = books(row("s", "sale", 9000, "2026-03-05"), facts=[bill], cards=[use])
    months = [provisional.statement(known, date(2026, m, 1), date(2026, m, monthrange(2026, m)[1]))["profit"] for m in range(1, 13)]
    assert months[2] == 9000 and months[11] == -5000 and sum(months) == provisional.statement(known, *YEAR)["profit"] == 4000


def test_the_months_add_up_to_the_year_with_cards_and_a_filed_quarter() -> None:
    def use(ident: str, when: str, amount: int) -> dict:
        return dict(ITEM, id=ident, cardCompany="가상카드", usedDate=when, totalAmount=amount * 11, supplyAmount=amount * 10, taxAmount=amount,
                    deductionStatus="DEDUCTIBLE")
    known = books(row("s", "sale", 100000, "2026-02-05", tax=10000), row("v", "payment", 10000, "2026-04-27", "세무서", "vat"),
                  *[row(f"b{m}", "payment", paid, f"2026-{m:02}-15", "가상카드", "card_bill") for m, paid in ((2, 5000), (3, 900), (5, 4000), (9, 7000))],
                  cards=[use("u1", "2026-01-10", 100), use("u2", "2026-03-20", 300), use("u3", "2026-04-02", 200), use("u4", "2026-08-20", 400)])
    months = [provisional.statement(known, date(2026, m, 1), date(2026, m, monthrange(2026, m)[1]), YEAR[1])["profit"] for m in range(1, 13)]
    assert sum(months) == provisional.statement(known, *YEAR)["profit"]


def test_a_purchase_at_the_end_of_a_month_is_not_a_cost_of_two_months() -> None:
    use = dict(ITEM, id="u", usedDate="2026-03-31", memberStoreName="가상문구", totalAmount=1100, supplyAmount=1100, taxAmount=0, deductionStatus="NON_DEDUCTIBLE")
    known = books(row("b", "payment", 1100, "2026-04-01", "가상문구", "debit_card"), cards=[use])
    months = [provisional.statement(known, date(2026, m, 1), date(2026, m, monthrange(2026, m)[1]), YEAR[1])["profit"] for m in (3, 4)]
    assert sum(months) == -1100 == provisional.statement(known, *YEAR)["profit"]


def test_a_quarter_closed_together_with_the_next_is_closed_in_its_own_months_too() -> None:
    use = dict(ITEM, id="u", usedDate="2026-02-10", totalAmount=1100, supplyAmount=1000, taxAmount=100, deductionStatus="DEDUCTIBLE")
    known = books(row("s", "sale", 50000, "2026-02-01", tax=5000), row("t", "sale", 50000, "2026-05-01", tax=5000),
                  row("v", "payment", 10000, "2026-07-25", "세무서", "vat"), cards=[use])
    months = [provisional.statement(known, date(2026, m, 1), date(2026, m, monthrange(2026, m)[1]), YEAR[1])["profit"] for m in range(1, 13)]
    assert months[1] == 50000 - 1100 and sum(months) == provisional.statement(known, *YEAR)["profit"]


def test_money_sent_before_its_bill_is_one_cost() -> None:
    known = books(row("p", "payment", 5000, "2026-07-30", "가상공급"), row("b", "purchase", 5000, "2026-08-03", "가상공급"))
    months = [provisional.statement(known, date(2026, m, 1), date(2026, m, 31), YEAR[1])["profit"] for m in (7, 8)]
    assert sum(months) == -5000 == provisional.statement(known, *YEAR)["profit"]


def test_a_named_card_company_is_not_every_card() -> None:
    known = books(row("a", "payment", 700, party="롯데카드", use="card_bill"), row("b", "payment", 300, party="신한카드", use="card_bill"))
    assert [answer(q, known, DAY)["figures"][0]["amount"] for q in ("올해 카드값 얼마 나갔어?", "롯데카드값 올해 얼마 나갔어?", "신한 카드값 올해 얼마 나갔어?")] == [1000, 700, 300]


@pytest.mark.parametrize("question", ["올해 나간 돈은 얼마야?", "9월에 나간 돈은?", "이번 달 지출 얼마 났어?", "이번 달 지츨 얼마야?"])
def test_the_plainest_questions_are_answered_without_a_doubt(question: str) -> None:
    said = answer(question, books(row("w", "payment", 1000, party="가상직원", use="wage")), DAY)
    assert said["figures"][0]["amount"] == 1000 and "따로 본" not in said["text"]


def test_a_person_called_by_a_common_syllable_is_not_everybody() -> None:
    known = books(row("a", "payment", 700, party="김하늘"), row("b", "payment", 300, party="박바다"))
    said = answer("하늘에 송금한 돈 얼마야?", known, DAY)
    assert said["figures"][0]["amount"] == 700 and "김하늘" in said["text"]


@pytest.mark.parametrize("told,billed,net,revenue,words", [
    ("한빛 창고 공사", "한빛에너지서비스 주식회사", 1000, 1000, True), ("한빛 창고 공사", "한빛에너지서비스 주식회사", 1300, 1300, True),
    ("창고 공사", "한빛에너지서비스 주식회사", 1000, 1000, True), ("창고 공사", "한빛에너지서비스 주식회사", 1300, 1300, True),
    ("창고 공사", "한빛에너지서비스 주식회사", 1900, 2900, False),
])
def test_an_invoice_under_the_legal_name_is_one_sale_or_a_question(told: str, billed: str, net: int, revenue: int, words: bool) -> None:
    known = books(later("i", net, party=billed), facts=[unbilled("f", 1000, told)])
    result = provisional.statement(known, *YEAR)
    assert result["revenue"] == revenue and [q["once"] for q in result["to_confirm"]] == [words]


def test_two_jobs_of_one_amount_are_not_paired_by_amount_alone() -> None:
    known = books(later("i", 1000, party="별빛상사"), facts=[unbilled("f", 1000, "창고 공사"), unbilled("g", 1000, "지붕 공사")])
    result = provisional.statement(known, *YEAR)
    assert result["revenue"] == 2000 and [q["once"] for q in result["to_confirm"]] == [True]  # One of them may be billed, never both.


def test_an_old_customers_other_bill_raises_no_doubt() -> None:
    known = books(later("o", 500, "2026-11-01", "2026-11-02T00:00:00", party="별빛상사"), later("i", 700, party="별빛상사"), facts=[unbilled("f", 1000, "창고 공사")])
    assert provisional.statement(known, *YEAR)["assumptions"] == []


def test_the_import_command_takes_a_cancellation_back_too(w: World, tmp_path: Path) -> None:
    with w.db.transaction() as c:
        c.execute("UPDATE memberships SET role='viewer' WHERE user_id=?", (w.other_owner.id,))
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=0, cancelType="NONE", usedAt="2026-03-01T21:00:00", memberStoreName="가상문구")
    seen = []
    for kind, back in (("NONE", 0), ("FULL_CANCEL", 11000), ("NONE", 0)):
        (tmp_path / "cards.json").write_text(json.dumps([dict(approval, cancelType=kind, canceledKrwAmount=back)]))
        done = json.loads(subprocess.check_output([sys.executable, str(ROOT / "scripts/import_card_uses.py"), "--db", str(w.db.path), "--file", str(tmp_path / "cards.json"),
                                                   "--backup-dir", str(tmp_path / "b"), "--apply"], timeout=60))
        seen.append((done["pending"], "backup" in done, provisional.statement(provisional.load(w.svc, w.owner, w.company), *YEAR)["profit"]))
    assert seen == [(1, True, -11000), (1, True, 0), (0, False, 0)]


def test_a_plan_paid_some_days_early_is_not_paid_again() -> None:
    told = dict(plan("p", "2026-09-25", 6000, "가상금속"), said_at="2026-09-10T00:00:00")
    paid = row("b", "payment", 6000, "2026-09-19", "가상금속")
    assert cash_forecast.outlook(books(paid, facts=[CASH, told]), DAY, 30)["known"] == []
    before = dict(told, said_at="2026-09-20T00:00:00")
    assert len(cash_forecast.outlook(books(paid, facts=[CASH, before]), DAY, 30)["known"]) == 1


def test_money_allocated_to_a_bill_does_not_carry_out_a_nameless_plan() -> None:
    known = books(row("i", "purchase", 6000, party="별빛상사"), row("b", "payment", 6000, "2026-09-20", "별빛상사", "invoice_settlement"),
                  facts=[CASH, plan("p", "2026-09-20", 6000, "중고 서버")], links=[dict(id="l", bank_id="b", invoice_id="i", amount=6000)])
    assert [i["ids"][:1] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == [["p"]]


def test_an_opening_balance_alone_has_a_day_to_show() -> None:
    page = insight_routes.money(books(facts=[CASH]), DAY)
    assert (page["balance"], page["balance_on"]) == (10_000, "2026-01-01")


def monthly(known: dict) -> list[int]:
    return [provisional.statement(known, date(2026, m, 1), date(2026, m, monthrange(2026, m)[1]), YEAR[1])["profit"] for m in range(1, 13)]


def card(ident: str, when: str, amount: int, **more) -> dict:
    return dict(ITEM, id=ident, cardCompany="가상카드", usedDate=when, totalAmount=amount, supplyAmount=amount, taxAmount=0, deductionStatus="NON_DEDUCTIBLE", **more)


BILL = dict(plan("f", "2027-01-15", 5000, "가상카드"), note="card_bill")
ASSET = dict(id="asset", date="2026-04-01", type="asset_in_use", party="가상상사", supply=120000, life=5, method="straight", state="ACTIVE", link="p", start_date="2026-04-01")


@pytest.mark.parametrize("known,year", [
    (books(row("p", "purchase", 120000, "2026-03-01"), facts=[ASSET]), -18000),
    (books(row("b", "payment", 2000, "2026-05-01"), facts=[dict(id="c", date="2026-06-02", type="accrued_cost", party="가상상사", supply=2000, state="ACTIVE", link="b")]), -2000),
    (books(facts=[BILL]), -5000),
    (books(facts=[BILL], cards=[card("u", "2026-01-10", 3000)]), -5000),
    (books(facts=[BILL], cards=[card("u", "2026-12-20", 3000)]), -5000),
    (books(facts=[BILL], cards=[card("u", "2026-12-15", 3000)]), -5000),
    (books(facts=[BILL], cards=[card("u", "2026-12-14", 3000)]), -5000),
    (books(row("b", "payment", 4000, "2026-02-15", "가상카드", "card_bill"), facts=[BILL], cards=[card("u", "2026-01-10", 3000), card("v", "2026-12-31", 3000)]), -9000),
    (books(row("b", "payment", 10000, "2026-02-15", "가상카드", "card_bill"), row("d", "payment", 3000, "2026-03-31", "가상 문구점", "debit_card"),
           cards=[card("u", "2026-03-31", 3000), card("v", "2026-03-31", 3000)]), -13000),
    (books(row("d", "payment", 3000, "2026-04-01", "가상 문구점", "debit_card"), cards=[card("u", "2026-03-31", 3000)]), -3000),
])
def test_the_months_add_up_to_the_year_whatever_explains_a_row_later(known: dict, year: int) -> None:
    assert sum(monthly(known)) == year == provisional.statement(known, *YEAR)["profit"]


def test_a_payment_of_december_for_a_bill_of_january_is_one_cost() -> None:
    known = books(row("b", "payment", 7000, "2026-12-31", use="invoice_settlement"), row("i", "purchase", 7000, "2027-01-02"))
    assert [provisional.statement(known, date(y, 1, 1), date(y, 12, 31), date(2027, 12, 31))["profit"] for y in (2026, 2027)] == [0, -7000]
    paid = books(row("b", "payment", 3000, "2027-01-15", "가상카드", "card_bill"), cards=[card("u", "2026-12-20", 3000)])
    assert [provisional.statement(paid, date(y, 1, 1), date(y, 12, 31))["profit"] for y in (2026, 2027)] == [-3000, 0]


@pytest.mark.parametrize("fact,bills,total", [
    (dict(), [later("i", 1000, "2026-03-05", "2026-03-10")], 1000),
    (dict(state="SETTLED", settled_by="i"), [later("i", 1000, "2026-03-05", "2026-03-10")], 1000),
    (dict(state="SETTLED", settled_by="i"), [dict(later("i", 1000, "2026-03-05", "2026-03-10"), state="CANCELLED"), later("j", 200, "2026-01-05", "2026-01-06")], 1200),
    (dict(link="i"), [later("i", 1000, "2026-03-05", "2026-03-10")], 1000),
    (dict(), [later("i", 400, "2026-03-05", "2026-03-10"), later("j", 1000, "2026-04-05", "2026-04-10")], 1400),
])
def test_one_customer_sells_as_much_as_the_company_in_every_month(fact: dict, bills: list, total: int) -> None:
    known, today = books(*bills, facts=[dict(unbilled("f", 1000, when="2026-02-20"), said_at="2026-02-21", **fact)]), date(2026, 12, 31)
    asked = lambda q: answer(q, known, today)["figures"][0]["amount"]
    assert asked("올해 매출 얼마야?") == asked("가상고객 올해 매출 얼마야?") == total
    for month in (2, 3, 4):
        assert asked(f"{month}월 매출 얼마야?") == asked(f"가상고객 {month}월 매출 얼마야?"), month


def test_a_longer_company_name_is_another_company() -> None:
    known = books(later("i", 1000, party="가상고객서비스"), facts=[unbilled("f", 1000)])
    result = provisional.statement(known, *YEAR)
    assert result["revenue"] == 1000 and [q["company"] for q in result["to_confirm"]] == ["가상고객서비스"]
    shop = books(row("a", "sale", 1000, party="가상상사"))
    assert answer("가상상사부산 매출 얼마야?", shop, DAY)["figures"] == []


@pytest.mark.parametrize("name", ["한빛에너지서비스 주식회사", "주식회사 한빛에너지서비스", "(주)한빛에너지서비스", "㈜한빛에너지서비스", "한빛에너지서비스(주)"])
def test_a_company_may_be_asked_for_by_its_legal_name(name: str) -> None:
    known = books(row("a", "sale", 1000, party="한빛에너지서비스 주식회사"), row("b", "sale", 2000))
    assert answer(f"{name} 올해 매출 얼마야?", known, DAY)["figures"][0]["amount"] == 1000


def test_a_ranking_keeps_its_use_and_its_issuer() -> None:
    known = books(row("a", "payment", 700, party="롯데카드", use="card_bill"), row("b", "payment", 300, party="신한카드", use="card_bill"),
                  row("w", "payment", 9000, party="종업원", use="wage"), row("r", "receipt", 58000, party="고객"))
    amounts = [answer(q, known, DAY)["figures"][0]["amount"] for q in ("롯데카드 제일 큰 결제는 얼마야?", "신한카드 제일 큰 결제는 얼마야?", "올해 카드값 제일 큰 거래 얼마야?", "올해 급여 제일 큰 거래 얼마야?")]
    assert amounts == [700, 300, 700, 9000]
    sales = books(row("i", "sale", 100_000, party="하늘물산"), row("j", "sale", 150_000, party="가상유통"), facts=[unbilled("f", 200_000, "하늘물산", "2026-09-10")])
    top = answer("매출이 가장 큰 거래처", sales, DAY)
    assert top["figures"][0]["amount"] == 300_000 and "하늘물산" in top["text"]


def test_a_company_named_like_a_slip_keeps_its_name() -> None:
    known = books(row("a", "payment", 1000, party="월금"), row("b", "payment", 2000, party="가상상사"))
    assert answer("월금에 보낸 돈 얼마야?", known, DAY)["figures"][0]["amount"] == 1000


def test_a_year_named_by_its_number_is_that_year() -> None:
    known = books(row("s", "sale", 10_000, "2025-02-01", tax=1000), row("t", "sale", 20_000, "2026-02-01", tax=2000))
    asked = lambda q: answer(q, known, DAY)
    assert asked("2025년 매출 얼마야?")["figures"][0]["amount"] == 10_000 and asked("2025년 1분기 부가세 얼마야?")["figures"][0]["amount"] == 1000
    assert asked("2026년 1분기 부가세 얼마야?")["figures"][0]["amount"] == 2000
    for question in ("2023년 매출 얼마야?", "2023년 5월 매출 얼마야?", "2024-05-03 매출", "2025년 1월 매출 얼마야?", "12월부터 매출 얼마야?", "2026년 12월부터 이익 얼마야?"):
        assert asked(question)["figures"] == [], question


def test_a_time_without_records_is_not_a_zero() -> None:
    known = books(row("b", "payment", 700, "2025-12-20"), row("s", "sale", 1000, "2026-02-01", tax=100), row("p", "purchase", 400, "2026-03-01"))
    asked = lambda q: answer(q, known, DAY)
    for question in ("작년 매출 얼마야?", "2025년 12월 매입 얼마야?", "작년 이익 얼마야?", "작년 4분기 부가세 얼마야?", "작년 11월에 나간 돈 얼마야?"):
        said = asked(question)
        assert said["figures"] == [] and "부터 있어서" in said["text"], question
    assert asked("작년 12월에 나간 돈 얼마야?")["figures"][0]["amount"] == 700 and asked("1월 매출 얼마야?")["figures"][0]["amount"] == 0
    bought = books(row("p", "purchase", 400, "2025-10-30"), row("s", "sale", 1000, "2026-02-01"), row("b", "payment", 700, "2025-12-31"))
    assert answer("2025년 11월에 나간 돈 얼마야?", bought, DAY)["figures"] == []
    assert answer("작년 매출 얼마야?", bought, DAY)["figures"] == [] and answer("작년 매입 얼마야?", bought, DAY)["figures"][0]["amount"] == 400
    both = asked("작년부터 지금까지 매출 얼마야?")
    assert both["figures"][0]["amount"] == 1000 and "2026-02-01부터" in both["text"]
    assert "기록은" not in asked("올해 매출 얼마야?")["text"]


def test_the_year_word_belongs_to_the_whole_range() -> None:
    known = books(*[row(f"s{y}{m}", "sale", m * (1000 if y == 2026 else 100_000), f"{y}-{m:02}-05") for y in (2025, 2026) for m in range(1, 9)])
    amounts = [answer(q, known, DAY)["figures"][0]["amount"] for q in ("작년 2월부터 3월까지 매출", "2025년 2월부터 3월까지 매출", "올해 2월부터 3월까지 매출")]
    assert amounts == [500_000, 500_000, 5000]
    assert answer("재작년 매출 얼마야?", known, DAY)["figures"] == []


@pytest.mark.parametrize("order", ["abc", "bca", "cab", "cba"])
def test_the_last_balance_of_a_day_does_not_depend_on_row_ids(order: str) -> None:
    moves = [("receipt", 5000, 15000), ("payment", 12000, 3000), ("payment", 1000, 2000)]
    rows = [row(order[k], way, amount, "2026-09-19", balance=left) for k, (way, amount, left) in enumerate(moves)]
    assert cash_forecast.outlook(books(*rows, facts=[CASH]), DAY, 30)["start"]["balance"] == 2000
    rows[1].pop("balance")
    assert cash_forecast.outlook(books(*rows, facts=[CASH]), DAY, 30)["start"]["balance"] == 2000


def test_a_filing_shows_only_in_its_whole_half_year() -> None:
    known = books(row("s", "sale", 50_000, "2026-02-01", tax=5000), row("v", "payment", 4900, "2026-04-27", "세무서", "vat"),
                  cards=[card("u", "2026-02-10", 1100) | dict(supplyAmount=1000, taxAmount=100)])
    shown = [any(line["code"] == "vat_settled_less" for line in provisional.statement(known, date(2026, 1, 1), end, YEAR[1])["lines"])
             for end in (date(2026, 3, 31), date(2026, 5, 30), date(2026, 6, 30))]
    assert shown == [False, False, True]


def test_a_foreign_sale_is_named_and_never_added_as_won() -> None:
    known = books(row("a", "sale", 100, "2024-05-01", currency="USD"), row("b", "sale", 100, currency="USD"), row("c", "sale", 1000))
    page = insight_routes.money(known, DAY)
    assert (page["receivable"]["total"], page["year"]["revenue"]) == (1000, 1000) and "2건" in page["year"]["assumptions"][0]
    assert answer("올해 매출 얼마야?", known, DAY)["figures"] == []


def test_one_bank_number_with_two_stories_tells_nothing_and_is_reported() -> None:
    paid = row("t", "payment", 1000, "2026-11-18", "가상임원")
    item = dict(transactionId=1, transactionAt="2026-11-18T09:00:00", transactionName="가상임원", inAmount=0, outAmount=1000, afterBalance=9000)
    assert "t" in identify([paid], {}, {"t": "clobe-tx:1"}, [], [item, dict(item, category="다른 분류")])
    assert identify([paid], {}, {"t": "clobe-tx:1"}, [], [item, dict(item, afterBalance=50000)]) == {}


def test_a_callers_source_is_not_kept_and_a_cancelled_approval_stays_cancelled(w: World) -> None:
    kept, = card_uses.purchases([dict(ITEM, source="4000001234567899")])
    assert "4000001234567899" not in json.dumps(kept)
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=0, cancelType="FULL_CANCEL", usedAt="2026-03-01", memberStoreName="가상문구")
    for kind in ("FULL_CANCEL", "NONE"):
        card_uses.import_card_uses(w.svc, w.owner, w.company, [dict(approval, cancelType=kind)])
    assert provisional.statement(provisional.load(w.svc, w.owner, w.company), *YEAR)["profit"] == 0


def test_a_bill_replaced_by_a_far_plan_is_gone_on_every_horizon() -> None:
    known = books(row("i", "purchase", 6000), facts=[CASH, plan("p", "2026-10-27", 6000, "가상상사")])
    views = [next(p for p in cash_forecast.outlook(known, DAY, days)["points"] if p["days"] == 30) for days in (30, 60)]
    assert views[0]["likely"] == views[1]["likely"] == 10_000 and "p" in views[0]["ids"]


def test_money_out_never_carries_out_a_receipt() -> None:
    told = dict(plan("p", "2026-09-20", 300, "가상상사"), type="planned_receipt")
    known = books(row("b", "payment", 200, "2026-09-20"), facts=[CASH, told])
    assert [i["ids"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == [["p"]]


def test_the_payment_day_is_not_the_largest_payment() -> None:
    known = books(row("p", "purchase", 5000), row("a", "payment", 700, party="롯데카드", use="card_bill"), row("b", "payment", 300, party="롯데카드", use="card_bill"))
    assert answer("결제일 다가오네. 매입 대금 덜 준 게 얼마야?", known, DAY)["figures"][0]["amount"] == 5000
    assert answer("또 결제일이네. 올해 카드 대금으로 나간 돈이 얼마야?", known, DAY)["figures"][0]["amount"] == 1000


@pytest.mark.parametrize("biller,left", [("가상금속", []), ("별빛상사", [["p"]])])
def test_money_a_person_gave_to_another_companys_bill_is_not_the_plan(biller: str, left: list) -> None:
    told = dict(plan("p", "2026-09-22", 6000, "가상금속"), said_at="2026-09-10T00:00:00")
    known = books(row("i", "purchase", 6000, party=biller), row("b", "payment", 6000, "2026-09-18", "가상금속", "invoice_settlement"),
                  facts=[CASH, told], links=[dict(id="l", bank_id="b", invoice_id="i", amount=6000)])
    assert [i["ids"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == left


@pytest.mark.parametrize("missing", [None, ""])
def test_an_approval_without_its_amount_is_refused_not_zeroed(w: World, missing: str | None) -> None:
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=None, cancelType="NONE", usedAt="2026-03-01", memberStoreName="가상문구")
    card_uses.import_card_uses(w.svc, w.owner, w.company, [approval])
    with pytest.raises(DomainError):
        card_uses.import_card_uses(w.svc, w.owner, w.company, [dict(approval, usedKrwAmount=missing)])
    assert [u["totalAmount"] for u in card_uses.load_card_uses(w.svc, w.owner, w.company)] == [11000]


@pytest.mark.parametrize("text", ["4000    0012    3456    7899", "4000 | 0012 | 3456 | 7899"])
def test_digits_far_apart_are_still_a_card_number(text: str) -> None:
    kept, = card_uses.purchases([dict(ITEM, note=text)])
    assert "0012" not in kept["note"]


def test_a_part_cancelled_later_is_taken_off_once(w: World) -> None:
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=0, cancelType="NONE", usedAt="2026-03-01", memberStoreName="가상문구", memberStoreCorpNo="1")
    filed = dict(ITEM, cardNumber="4000****7890", usedDate="2026-03-01", memberStoreName="가상문구", memberStoreRegNumber="1", totalAmount=11000, supplyAmount=11000, taxAmount=0, deductionStatus="NON_DEDUCTIBLE")
    credit = dict(filed, usedDate="2026-03-09", totalAmount=-1000, supplyAmount=-1000)
    seen = []
    for items in ([approval], [filed], [dict(approval, cancelType="PARTIAL_CANCEL", canceledKrwAmount=1000)], [filed, credit]):
        card_uses.import_card_uses(w.svc, w.owner, w.company, items)
        seen.append(provisional.statement(provisional.load(w.svc, w.owner, w.company), *YEAR)["profit"])
    assert seen == [-11000, -11000, -10000, -10000]


def test_the_same_export_again_changes_nothing(w: World) -> None:
    assert card_uses.import_card_uses(w.svc, w.owner, w.company, [ITEM])["created"] == 1
    assert card_uses.import_card_uses(w.svc, w.owner, w.company, [ITEM]) == {"created": 0, "unchanged": 1}


def test_a_check_card_asset_costs_its_yearly_share_only() -> None:
    asset = dict(ASSET, link="b", date="2026-04-01", start_date="2026-04-01")
    result = provisional.statement(books(row("b", "payment", 120000, "2026-04-01", "가상 전자", "debit_card"), facts=[asset]), *YEAR)
    assert (result["profit"], result["balance_check"]["difference"], [line["code"] for line in result["lines"]]) == (-18000, 0, ["depreciation_expense"])


def test_paying_a_card_bill_changes_no_year() -> None:
    before = books(facts=[BILL], cards=[card("u", "2026-12-20", 3000)])
    after = dict(before, transactions=[row("b", "payment", 5000, "2027-01-15", "가상카드", "card_bill")])
    profits = lambda known: [provisional.statement(known, date(y, 1, 1), date(y, 12, 31), date(2027, 12, 31))["profit"] for y in (2026, 2027)]
    assert profits(before) == profits(after) == [-5000, 0]


def test_a_newer_opening_replaces_the_older_one() -> None:
    opening = lambda ident, kind, day, amount: dict(CASH, id=ident, balance_type=kind, date=day, amount=amount)
    now = [opening("c", "cash", "2026-01-01", 10_000), opening("l", "loss_carryforward", "2026-01-01", 10_000)]
    old = [opening("c0", "cash", "2025-01-01", 25_000), opening("l0", "loss_carryforward", "2025-01-01", 20_000)]
    results = [provisional.statement(books(row("s", "sale", 100_000, "2026-03-01"), facts=facts), *YEAR) for facts in (now, now + old)]
    assert [(r["balance_check"]["assets"], r["corporate_tax"]["total"]) for r in results] == [(110_000, 9000)] * 2


def test_one_invoice_bills_two_jobs_and_never_the_other_side(w: World) -> None:
    bought = w.tx(direction="purchase", counterparty="가상공급", net=1000, tax=0, gross=1000)
    facts = OwnerFacts(w.svc, w.owner, w.company)
    told = lambda kind, amount: facts.create(dict(type=kind, date="2026-02-01", party="가상공급", supply=amount, link=bought["id"], note="cost_of_sales" if kind != "unbilled_sale" else ""), 0)
    told("unbilled_cost", 400), told("unbilled_cost", 600)
    assert provisional.statement(provisional.load(w.svc, w.owner, w.company), *YEAR)["profit"] == -1000
    with pytest.raises(DomainError):
        told("unbilled_sale", 1000)


@pytest.mark.parametrize("job,revenue", [("한빛상사서울 창고", 2500), ("한빛 창고", 3300), ("한빛상사 창고", 2800)])
def test_a_job_belongs_to_the_company_its_words_name(job: str, revenue: int) -> None:
    bills = [later("a", 500, party="한빛상사"), later("b", 800, party="한빛상사서울"), later("c", 1000, party="다른기업")]
    assert provisional.statement(books(*bills, facts=[unbilled("f", 1000, job)]), *YEAR)["revenue"] == revenue


def test_a_shortage_is_judged_at_the_end_of_the_day() -> None:
    moves = [plan("a", "2026-09-25", 12_000, "가상금속"), dict(plan("b", "2026-09-25", 9000, "별빛상사"), type="planned_receipt")]
    for first, second in (("a", "b"), ("b", "a")):
        told = [dict(moves[0], id=first), dict(moves[1], id=second)]
        assert cash_forecast.outlook(books(facts=[CASH, *told]), DAY, 30)["shortfall"] is None


def test_a_plan_of_the_owner_replaces_the_same_tax() -> None:
    known = books(row("s", "sale", 60_000, "2026-08-01", tax=6000), facts=[CASH, plan("p", "2026-10-26", 6000, "부가세")])
    view = cash_forecast.outlook(known, DAY, 60, tax_schedule(known, DAY))
    assert [i["amount"] for i in view["known"]] == [-6000] and view["shortfall"] is None


def test_money_that_moved_before_the_owner_spoke_is_not_the_plan() -> None:
    told = dict(plan("p", "2026-09-22", 6000, "가상공급"), said_at="2026-09-19T17:00:00+00:00")  # The 20th, two in the morning.
    known = books(row("b", "payment", 6000, "2026-09-19", "가상공급"), facts=[CASH, told])
    assert [i["ids"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == [["p"]]


def test_a_day_whose_order_nobody_knows_has_no_balance() -> None:
    rows = [row("a", "receipt", 10_000, "2026-09-19", balance=10_000), row("b", "payment", 1000, "2026-09-19")]
    start = cash_forecast.outlook(books(*rows), DAY, 30)["start"]
    assert start["balance"] is None and "순서" in start["reason"]
    assert cash_forecast.outlook(books(*rows, row("c", "payment", 1, "2026-09-20", balance=8999)), DAY, 30)["start"]["balance"] == 8999


def test_every_reader_leaves_foreign_money_out() -> None:
    known = books(row("s", "sale", 1000, currency="USD"), row("r", "receipt", 200, currency="USD"), facts=[CASH])
    assert open_balances(known["transactions"], [], DAY, [])["receivable"]["total"] == 0
    assert cash_forecast.outlook(known, DAY, 30)["start"]["balance"] == 10_000


@pytest.mark.parametrize("question", ["동부한빛상사 매출 얼마야?", "주식회사 서울한빛상사 매출 얼마야?", "한빛상사와 가상기획 매출 얼마야?", "올해 급여와 카드값 합계 얼마야?",
                                      "신한카드랑 롯데카드 합계 얼마야?", "삼성카드 얼마 나갔어?", "내년 이익 얼마야?", "다음달 매출 얼마야?"])
def test_a_question_about_another_or_more_than_one_thing_gets_no_amount(question: str) -> None:
    known = books(row("a", "sale", 1000, party="한빛상사"), row("b", "sale", 2000, party="가상기획"), row("w", "payment", 9000, party="종업원", use="wage"),
                  row("c", "payment", 700, party="신한카드", use="card_bill"), row("d", "payment", 300, party="롯데카드", use="card_bill"))
    assert answer(question, known, DAY)["figures"] == []


def test_our_cards_are_all_cards_and_woori_card_is_one_issuer() -> None:
    known = books(row("a", "payment", 700, party="롯데카드", use="card_bill"), row("b", "payment", 300, party="우리카드", use="card_bill"))
    assert [answer(q, known, DAY)["figures"][0]["amount"] for q in ("우리 카드값 얼마 나갔어?", "우리카드 얼마 나갔어?")] == [1000, 300]


@pytest.mark.parametrize("name,left", [("중고 서버", [-6000, -6000]), ("부가세 납부", [-6000]), ("부가가치세", [-6000])])
def test_only_a_plan_that_names_a_tax_replaces_it(name: str, left: list) -> None:
    tax = dict(date="2026-10-01", label="부가세", amount=6000, ids=["t"], status="estimated")
    view = cash_forecast.outlook(books(facts=[CASH, plan("p", "2026-09-25", 6000, name)]), DAY, 30, [tax])
    assert [i["amount"] for i in view["known"]] == left and bool(view["shortfall"]) == (len(left) == 2)


@pytest.mark.parametrize("credits,net", [([], 8000), ([-3000], 8000), ([-1000, -2000], 8000), ([-1000], 8000), ([-1000, -1000, -1000], 8000)])
def test_a_cancellation_credited_in_parts_is_taken_off_once(credits: list, net: int) -> None:
    shop = dict(memberStoreRegNumber="1", cardNumber="4000****7890")
    approval = card("a", "2026-03-01", 8000, source="approval", approved=11000, **{k: v for k, v in shop.items() if k == "memberStoreRegNumber"})
    filed = [card("h", "2026-03-01", 11000), *(card(f"c{n}", f"2026-03-{10 + n}", amount) for n, amount in enumerate(credits))]
    uses = [dict(u, **shop) for u in [approval, *filed]]
    assert sum(u["totalAmount"] for u in card_uses.without_repeats(uses)) == net


def test_a_word_beside_a_company_is_never_passed_over_in_silence() -> None:
    known = books(row("a", "sale", 1000, party="한빛상사"), row("b", "sale", 8000, party="대한전기"))
    asked = lambda q: answer(q, known, DAY)
    for question in ("새대한전기 매출 얼마야?", "한빛상사와 머나먼상사 매출 얼마야?", "머나먼상사랑 한빛상사 매출 얼마야?", "한빛상사 및 머나먼상사 매출"):
        assert asked(question)["figures"] == [], question
    other = asked("한빛상사 부산 매출 얼마야?")
    assert other["figures"][0]["amount"] == 1000 and "'부산'은(는) 반영하지 않았습니다" in other["text"]
    for question in ("한빛상사 올해 매출 얼마야?", "올해 한빛상사 매출 총 얼마야?", "우리가 한빛상사에 판 거 얼마야?"):
        said = asked(question)
        assert said["figures"][0]["amount"] == 1000 and "반영하지" not in said["text"], question


@pytest.mark.skipif(not shutil.which("node"), reason="node is needed to run the page's own scripts")
def test_a_late_answer_never_replaces_the_answer_to_a_newer_question() -> None:
    script = BROWSER + """
const money = el('#view-money'); money.id = 'view-money';
const page = { as_of: '2026-09-20', balance: 1, balance_on: '2026-09-20', points: [], known: [], receivable: { total: 0, parties: [], told: { amount: 0 } }, payable: { total: 0, parties: [], told: { amount: 0 } }, year: { profit: 0, lines: [], questions: [], assumptions: [] }, corporate_tax: { total: 0 }, vat: { due: 0, later: [] }, taxes: { paid: 0, due: 0, rows: [], payments: [], refunded: 0, insurance: 0 }, plans: [], to_confirm: [], unplanned: null, closing: null };
const all = n => [n, ...n.children.flatMap(c => c instanceof Node ? all(c) : [])];
(async () => {
  ctx.refresh = async () => {};
  ctx.fetch = async () => ({ ok: true, status: 200, json: async () => page });
  await ctx.acceptSession({ csrf: 'A', companies: [{ id: 'A', name: 'A' }] }); await new Promise(setImmediate);
  const answers = []; ctx.fetch = () => new Promise(done => answers.push(text => done({ ok: true, status: 200, json: async () => ({ status: 'answered', text, options: [], count: 0 }) })));
  const press = label => all(money).find(n => n.textContent === label && n.on?.click).on.click();
  press('받을 돈 총 얼마야?'); press('올해 이익 얼마야?');
  answers[1]('이익 답'); await new Promise(setImmediate); await new Promise(setImmediate);
  const second = money.text().includes('이익 답');
  answers[0]('받을 돈 답'); await new Promise(setImmediate); await new Promise(setImmediate);
  console.log(JSON.stringify({ second, still: money.text().includes('이익 답'), old: money.text().includes('받을 돈 답') }));
})();
"""
    done = subprocess.run(["node", "-e", script, str(ROOT / "price/static")], capture_output=True, text=True, timeout=30, check=True)
    assert json.loads(done.stdout) == {"second": True, "still": True, "old": False}


@pytest.mark.parametrize("at,left", [("2026-09-20T10:04:20", 1), ("2026-09-20T10:05:20", 0), ("2026-09-20T10:05", 0)])
def test_money_that_left_seconds_before_the_plan_was_told_is_something_else(at: str, left: int) -> None:
    told = dict(plan("p", "2026-09-22", 6000, "가상공급"), said_at="2026-09-20T01:05:00+00:00")  # 10:05 in Korea.
    known = books(row("b", "payment", 6000, "2026-09-20", "가상공급"), facts=[CASH, told], who={"b": dict(at=at)})
    assert len(cash_forecast.outlook(known, DAY, 30)["known"]) == left


@pytest.mark.parametrize("question", ["올해 출금 중 받는 분이 김바다인 건 총 얼마죠?", "올해 받는 분이 김바다인 이체 내역 더해 줘"])
def test_an_ending_after_a_name_is_not_another_name(question: str) -> None:
    known = books(row("a", "payment", 700, party="김바다"), row("b", "payment", 300, party="박하늘"))
    assert answer(question, known, DAY)["figures"][0]["amount"] == 700


def opening(ident: str, side: str, when: str, amount: int, party: str = "가상고객") -> dict:
    return dict(CASH, id=ident, balance_type=side, date=when, amount=amount, party=party)


def test_an_opening_of_debts_leaves_what_customers_owe() -> None:
    known = books(row("s", "sale", 15_000, "2026-02-01", "가상고객"), facts=[opening("ar", "receivable", "2026-01-01", 50_000), opening("ap", "payable", "2026-03-01", 10_000, "가상공급")])
    page = insight_routes.money(known, DAY)
    assert (page["receivable"]["total"], page["payable"]["total"]) == (65_000, 10_000)


@pytest.mark.parametrize("link", ["p", "b"])
@pytest.mark.parametrize("by_hand", [False, True])
def test_an_asset_is_one_cost_whichever_paper_it_is_linked_to(link: str, by_hand: bool) -> None:
    known = books(row("p", "purchase", 120_000, "2026-03-01"), row("b", "payment", 120_000, "2026-03-05"), facts=[dict(ASSET, link=link)],
                  links=[dict(id="l", bank_id="b", invoice_id="p", amount=120_000)] * by_hand)
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (-18_000, 0)


@pytest.mark.parametrize("paid", [None, "2026-10-08", "2026-10-09", "2026-10-10", "2026-10-13"])
def test_the_day_a_card_bill_is_paid_changes_no_cost(paid: str | None) -> None:
    bill = dict(plan("f", "2026-10-10", 5000, "가상카드"), note="card_bill")
    known = books(*[row("b", "payment", 5000, paid, "가상카드", "card_bill")] * bool(paid), facts=[bill], cards=[card("u", "2026-09-26", 5000)])
    assert provisional.statement(known, *YEAR)["profit"] == -5000


def test_a_bill_of_january_paid_in_february_stays_in_its_year() -> None:
    bill = dict(plan("f", "2027-01-10", 5000, "가상카드"), note="card_bill")
    years = lambda *rows: [provisional.statement(books(*rows, facts=[bill]), date(y, 1, 1), date(y, 12, 31), date(2027, 3, 1))["profit"] for y in (2026, 2027)]
    assert years() == years(row("b", "payment", 5000, "2027-01-17", "가상카드", "card_bill")) == [-5000, 0]


def test_a_told_tax_changes_nothing_but_its_own_line() -> None:
    known = [books(row("s", "sale", 60_000, "2026-09-01", "가상고객"), facts=[CASH, *told]) for told in ([], [plan("p", "2026-10-01", 6000, "부가세")])]
    tax = dict(date="2026-10-01", label="부가세", amount=6000, ids=["s"], status="estimated")
    views = [cash_forecast.outlook(b, DAY, 60, [tax])["points"] for b in known]
    assert [p["likely"] for p in views[0]] == [p["likely"] for p in views[1]]


def test_two_companies_with_one_beginning_keep_their_own_plans() -> None:
    known = books(row("i", "purchase", 100, "2026-08-01", "가상상사"), row("j", "purchase", 6000, "2026-08-02", "가상상사서울"),
                  row("b", "payment", 6000, "2026-09-20", "가상상사서울"), facts=[CASH, plan("p", "2026-09-22", 6000, "가상상사")])
    assert [i["ids"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == [["p"]]


def test_a_third_company_does_not_undo_a_match_between_two_names() -> None:
    bills = [later("a", 1000, party="한빛상사"), later("b", 800, party="한빛서울")]
    revenue = lambda *more: provisional.statement(books(*bills, *more, facts=[unbilled("f", 1000, "한빛 창고")]), *YEAR)["revenue"]
    assert (revenue(), revenue(later("c", 1000, party="다른기업"))) == (1800, 2800)


def test_a_cost_linked_to_money_that_came_in_is_still_owed() -> None:
    cost = dict(id="f", date="2026-04-01", type="accrued_cost", party="가상상사", supply=1000, state="ACTIVE", link="r")
    result = provisional.statement(books(row("r", "receipt", 1000, "2026-04-01"), facts=[cost]), *YEAR)
    assert (result["profit"], result["balance_check"]["liabilities"]) == (-1000, 1000)


@pytest.mark.parametrize("rows,balance", [([(2000, 12_000), (-1000, None), (-2000, 9000)], 9000), ([(-1000, None), (-2000, 7000)], 7000), ([(5000, 40_000), (-1000, None)], None)])
def test_the_last_balance_of_a_day_is_the_only_one_its_rows_allow(rows: list, balance: int | None) -> None:
    known = books(*[row(f"r{n}", "receipt" if amount > 0 else "payment", abs(amount), "2026-09-19", **({} if printed is None else dict(balance=printed)))
                    for n, (amount, printed) in enumerate(rows)], facts=[CASH])
    assert cash_forecast.outlook(known, DAY)["start"]["balance"] == balance


def test_a_day_that_cannot_be_ordered_does_not_break_a_later_page() -> None:
    old = [row(f"o{n}", "receipt", 100, f"2026-{m:02}-05", balance=1000 + n) for n, m in enumerate(range(3, 8))]
    torn = [row("x", "receipt", 5000, "2026-08-12", balance=40_000), row("y", "payment", 1000, "2026-08-12")]
    page = insight_routes.money(books(*old, *torn, row("z", "receipt", 10, "2026-09-18", balance=9000)), DAY)
    assert page["balance"] == 9000


def test_other_currencies_reach_no_reader() -> None:
    bill = row("b", "payment", 5500, party="가상카드", use="card_bill", currency="USD")
    sale = dict(later("i", 1000), currency="USD")
    assert card_uses.summary([], [bill], DAY) == {} and owner_facts.invoiced([unbilled("f", 1000)], [sale], {}) == {}
    assert owner_facts.settle_candidates([dict(unbilled("f", 1000), revision=1)], [sale]) == []


@pytest.mark.parametrize("missing", [dict(usedKrwAmount=None, cancelType="FULL_CANCEL"), dict(usedKrwAmount="", cancelType="NONE"), dict(canceledKrwAmount=None, cancelType="PARTIAL_CANCEL")])
def test_an_approval_without_its_amounts_is_refused(missing: dict) -> None:
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=0, usedAt="2026-03-01", memberStoreName="가상문구")
    with pytest.raises(DomainError):
        card_uses.purchases([dict(approval, **missing)])


def test_a_card_number_told_in_a_note_is_not_kept(w: World) -> None:
    kept = OwnerFacts(w.svc, w.owner, w.company).create(dict(type="planned_payment", date="2026-10-01", party="가상공급", supply=1000, note="카드 4000001234567899"), 0)
    assert "4000001234567899" not in json.dumps(kept)
    for between in ("<br>", "x", " / ", "    "):
        assert "[번호 지움]" in card_uses.without_card_numbers(between.join(("4000", "0012", "3456", "7899")))


@pytest.mark.parametrize("question", ["입금과 출금 얼마야?", "매출, 매입 얼마야?", "법인세랑 부가세 얼마야?", "받을 돈하고 줄 돈 얼마야?", "오늘 기준 내년 이익 얼마야?", "서울가상상사매출얼마야?", "우리카드 얼마 나갔어?"])
def test_a_question_that_one_figure_cannot_answer_gets_none(question: str) -> None:
    known = books(row("s", "sale", 10_000, tax=1000), row("p", "purchase", 4000), row("r", "receipt", 30_000), row("c", "payment", 700, party="신한카드", use="card_bill"))
    assert answer(question, known, DAY)["figures"] == []


def test_a_card_company_is_asked_about_its_bills_and_two_known_names_are_told_apart() -> None:
    known = books(row("s", "sale", 10_000), row("t", "sale", 500, party="한빛기획"), row("c", "payment", 700, party="신한카드", use="card_bill"))
    paid = answer("올해 신한카드 결제 얼마야?", known, DAY)
    assert paid["figures"][0]["amount"] == 700 and paid["text"].count("신한카드") == 1
    assert "여러 곳" in answer("가상상사랑 한빛기획 매출 얼마야?", known, DAY)["text"]


@pytest.mark.parametrize("question", ["받을 돈 얼마야?", "줄 돈 얼마야?", "지난달 나간 돈은?", "올해 매입 얼마야?"])
def test_no_record_at_all_is_not_a_zero(question: str) -> None:
    for known in (books(), books(facts=[CASH])):
        assert answer(question, known, DAY)["figures"] == []


def test_a_long_overdue_vat_is_not_netted_with_another_quarter() -> None:
    known = books(row("s", "sale", 10_000, "2026-02-01", tax=1000), row("p", "purchase", 3000, "2026-05-01", tax=300))
    late = insight_routes.money(known, date(2026, 6, 20))["vat"]
    assert (late["due"], late["due_on"]) == (1000, "2026-04-27") and answer("부가세 얼마야?", known, date(2026, 6, 20))["figures"][0]["amount"] == 1000


def test_the_order_in_which_facts_were_written_changes_nothing() -> None:
    cost = lambda ident, when: dict(id=ident, date=when, type="accrued_cost", party="가상상사", supply=1000, state="ACTIVE", link="b")
    told = [cost("late", "2026-08-21"), cost("early", "2025-10-07")]
    profit = lambda facts: provisional.statement(books(row("b", "payment", 1000, "2025-11-15"), facts=facts), *YEAR)["profit"]
    assert profit(told) == profit(told[::-1])


@pytest.mark.parametrize("link", ["r", "i"])
def test_work_linked_to_its_receipt_is_the_invoice_that_receipt_paid(link: str) -> None:
    told = dict(unbilled("f", 10_000, "가상고객 창고"), link=link)
    known = books(later("i", 10_000), row("r", "receipt", 11_000, "2026-12-30", "가상고객"), facts=[told], links=[dict(id="l", bank_id="r", invoice_id="i", amount=11_000)])
    result = provisional.statement(known, *YEAR)
    assert (result["revenue"], result["balance_check"]["difference"]) == (10_000, 0)


@pytest.mark.parametrize("links", [("p", "q"), ("b", "b"), ("p", "b"), ("b", "q")])
def test_two_assets_of_one_payment_keep_their_own_costs(links: tuple) -> None:
    own = lambda ident, link, supply, start: dict(ASSET, id=ident, link=link, supply=supply, start_date=start)
    known = books(row("p", "purchase", 120_000, "2026-03-01"), row("q", "purchase", 60_000, "2026-03-02"), row("b", "payment", 180_000, "2026-03-05", use="invoice_settlement"),
                  facts=[own("x", links[0], 120_000, "2026-04-01"), own("y", links[1], 60_000, "2026-04-15")])
    assert provisional.statement(known, *YEAR)["profit"] == -27_000


def test_a_told_cost_that_became_equipment_is_only_its_yearly_share() -> None:
    told = dict(id="c", date="2026-02-20", type="unbilled_cost", party="가상상사", supply=120_000, state="ACTIVE", link="p")
    result = provisional.statement(books(row("p", "purchase", 120_000, "2026-03-01"), facts=[told, ASSET]), *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (-18_000, 0)


@pytest.mark.parametrize("links", [[], [dict(id="l", bank_id="r", invoice_id="old", amount=10_000)]])
def test_money_for_an_invoice_inside_the_opening_pays_the_opening(links: list) -> None:
    known = books(row("old", "sale", 10_000, "2025-12-10", "가상고객"), row("r", "receipt", 10_000, "2026-01-10", "가상고객", "invoice_settlement"),
                  facts=[opening("ar", "receivable", "2026-01-01", 10_000)], links=links)
    assert insight_routes.money(known, DAY)["receivable"]["total"] == 0
    assert provisional.statement(known, *YEAR)["balance_check"]["difference"] == 0


def test_openings_of_different_days_allow_no_balance_check() -> None:
    for when, side in (("2026-03-01", "payable"), ("2025-10-01", "payable"), ("2026-03-01", "receivable")):
        known = books(row("s", "sale", 5000, "2026-04-01", "가상고객"), facts=[opening("a", "receivable", "2026-01-01", 5000), opening("b", side, when, 10_000, "가상상대")])
        assert provisional.statement(known, *YEAR)["balance_check"]["difference"] is None


def test_a_bill_paid_before_the_opening_is_no_debt_after_it() -> None:
    bill = dict(plan("f", "2026-01-05", 5000, "가상카드"), note="card_bill")
    known = books(row("b", "payment", 5000, "2025-12-31", "가상카드", "card_bill"), facts=[bill, *(opening(k, k, "2026-01-01", 0 if k != "cash" else 10_000) for k in ("receivable", "payable", "cash"))])
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], result["balance_check"]["liabilities"]) == (0, 0)


@pytest.mark.parametrize("paid,first,second", [(5000, 7000, 5000), (20_000, 12_000, 0)])
def test_a_part_payment_stays_with_the_company_that_sent_it(paid: int, first: int, second: int) -> None:
    known = books(row("a", "sale", 12_000, "2026-08-01", "한결산업"), row("b", "sale", paid if second == 0 else 5000, "2026-08-02", "한결산업개발"), row("r", "receipt", paid, "2026-08-20", "한결산업"))
    owed = {p["party"]: p["total"] for p in insight_routes.money(known, DAY)["receivable"]["parties"]}
    assert (owed.get("한결산업", 0), owed.get("한결산업개발", 0)) == (first, second)


@pytest.mark.parametrize("stage", ["approvals", "filed", "half", "all", "credits only"])
def test_several_cancellations_at_one_shop_are_each_taken_off_once(stage: str) -> None:
    shop = dict(memberStoreRegNumber="1", cardNumber="4000****7890")
    approvals = [dict(card("a", "2026-03-01", 8000), source="approval", approved=11_000), dict(card("b", "2026-03-02", 8000), source="approval", approved=9000)]
    filed = [card("x", "2026-03-01", 11_000), card("y", "2026-03-02", 9000)]
    credits = [card("c1", "2026-03-05", -1500), card("c2", "2026-03-06", -1500), card("c3", "2026-03-07", -1000)]
    more = {"approvals": [], "filed": filed, "half": filed + credits[:1], "all": filed + credits, "credits only": credits}[stage]
    assert sum(u["totalAmount"] for u in card_uses.without_repeats([dict(u, **shop) for u in approvals + more])) == 16_000


def test_a_job_that_cannot_take_an_invoice_does_not_block_another() -> None:
    known = books(row("old", "sale", 500, "2026-01-05", "다른기업", created_at="2026-01-06"), later("a", 1000, party="한빛상사"), later("b", 800, party="한빛서울"),
                  facts=[unbilled("f", 1000, "한빛 창고"), unbilled("g", 1000, "다른기업")])
    assert provisional.statement(known, *YEAR)["revenue"] == 500 + 1000 + 800 + 1000


def test_work_whose_invoice_was_taken_back_still_stands() -> None:
    known = books(later("i", 10_000, "2026-12-22"), later("minus", -10_000, "2026-12-28"), facts=[unbilled("f", 10_000)])
    assert provisional.statement(known, *YEAR)["revenue"] == 10_000


def test_a_job_title_on_an_invoice_does_not_hide_whose_money_it_was() -> None:
    known = books(row("i", "purchase", 100, "2026-08-01", "시설 공사"), row("j", "purchase", 6000, "2026-08-02", "내부 공사"), row("b", "payment", 6000, "2026-09-20", "가상상사서울"),
                  facts=[CASH, plan("p", "2026-09-22", 6000, "가상상사")], who={"i": dict(party="가상상사", party_id="1"), "j": dict(party="가상상사서울", party_id="2")},
                  links=[dict(id="l", bank_id="b", invoice_id="j", amount=6000)])
    assert [i["ids"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == [["p"]]


def test_vat_of_last_year_stays_on_the_page_after_a_month() -> None:
    known = books(row("s", "sale", 60_000, "2025-11-01", tax=6000))
    for day in (date(2026, 2, 20), date(2026, 2, 26), date(2026, 3, 30)):
        assert insight_routes.money(known, day)["vat"]["due"] == 6000 == answer("부가세 얼마야?", known, day)["figures"][0]["amount"], day


def test_a_page_without_records_says_so_instead_of_zero() -> None:
    page = insight_routes.money(books(), DAY)
    assert [page["receivable"]["total"], page["payable"]["total"], page["year"]["profit"], page["vat"]["due"], page["corporate_tax"]["total"]] == [None] * 5
    assert "+0원" not in page["brief"] and answer("올해 이익 얼마야?", books(facts=[CASH]), DAY)["figures"] == []


@pytest.mark.parametrize("question", ["미수금과 미지급금 얼마야?", "매출과 순이익 얼마야?", "매출 매입 각각 얼마야?", "입금 출금 얼마야?", "2월과 3월 매출 얼마야?", "올해 기준 내년 이익 얼마야?", "가상상사, 한별 매출 얼마야?"])
def test_two_amounts_two_months_or_two_companies_get_no_single_figure(question: str) -> None:
    known = books(row("s", "sale", 10_000, "2026-02-01"), row("t", "sale", 5000, "2026-03-01"), row("p", "purchase", 4000), row("r", "receipt", 3000), row("w", "payment", 2000))
    assert answer(question, known, DAY)["figures"] == []


def test_thirteen_debits_before_one_printed_balance_still_give_it() -> None:
    known = books(*[row(f"d{n}", "payment", n, "2026-09-19") for n in range(1, 14)], row("z", "payment", 500, "2026-09-19", balance=10_000 - 91 - 500), facts=[CASH])
    start = cash_forecast.outlook(known, DAY)["start"]
    assert start["balance"] == 9409 and "cash" in start["ids"]


BY_CARD = {"b": dict(transfer="체크카드", names=["가상문구"])}


@pytest.mark.parametrize("extra", [dict(links=[dict(id="l", bank_id="b", invoice_id="p", amount=11_000)]), dict(told=True), {}])
def test_a_check_card_purchase_is_one_cost_however_it_is_explained(extra: dict) -> None:
    rows = [row("b", "payment", 11_000, "2026-03-02", "가상문구", "debit_card")] + [row("p", "purchase", 11_000, "2026-03-01", "가상문구")] * bool(extra.get("links"))
    told = [dict(id="f", date="2026-03-02", type="accrued_cost", party="가상문구", supply=11_000, state="ACTIVE", link="b", note="supplies_expense")] * bool(extra.get("told"))
    used = card("u", "2026-03-02", 11_000, memberStoreName="가상문구")
    result = provisional.statement(books(*rows, facts=told, cards=[used], who=BY_CARD, links=extra.get("links", [])), *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (-11_000, 0)


def test_equipment_told_twice_for_one_payment_costs_its_yearly_share() -> None:
    told = dict(id="c", date="2026-02-20", type="unbilled_cost", party="가상상사", supply=120_000, state="ACTIVE", link="b")
    result = provisional.statement(books(row("b", "payment", 120_000, "2026-03-01"), facts=[told, dict(ASSET, link="b")]), *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (-18_000, 0)


@pytest.mark.parametrize("who", [{}, {"s": dict(party="가상고객", party_id="1234567890")}])
def test_a_business_number_does_not_make_a_second_customer(who: dict) -> None:
    known = books(row("s", "sale", 4000, "2026-03-01", "가상고객"), row("r", "receipt", 6000, "2026-04-01", "가상고객", "invoice_settlement"),
                  facts=[opening("ar", "receivable", "2026-01-01", 10_000)], who=who)
    page = insight_routes.money(known, DAY)["receivable"]
    assert (page["total"], len(page["parties"])) == (8000, 1)


def test_an_old_invoice_with_a_job_title_still_closes_its_opening() -> None:
    known = books(row("old", "sale", 10_000, "2025-12-10", "창고 공사"), row("r", "receipt", 10_000, "2026-01-10", "누군가", "invoice_settlement"),
                  facts=[opening("ar", "receivable", "2026-01-01", 10_000)], who={"old": dict(party="가상고객", party_id="1")}, links=[dict(id="l", bank_id="r", invoice_id="old", amount=10_000)])
    said = answer("받을 돈 얼마야?", known, DAY)
    assert said["figures"][0]["amount"] == 0 and "old" in said["figures"][0]["ids"]


def test_a_stranger_payment_does_not_close_the_plan_of_a_known_supplier() -> None:
    known = books(row("i", "purchase", 100, "2026-08-01", "시설 공사"), row("b", "payment", 6000, "2026-09-20", "전혀다른곳"),
                  facts=[CASH, plan("p", "2026-09-22", 6000, "가상공급")], who={"i": dict(party="가상공급", party_id="1")})
    assert [i["ids"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == [["p"]]


def test_whose_money_it_was_does_not_change_with_the_month_asked_about() -> None:
    known = books(row("a", "sale", 1000, "2026-01-02", "가상상사"), row("b", "sale", 5000, "2026-07-01", "가상상사서울"), row("r", "receipt", 5000, "2026-01-20", "가상상사서울"))
    amounts = [answer(q, known, DAY)["figures"][0]["amount"] for q in ("가상상사 1월 입금 얼마야?", "가상상사 올해 입금 얼마야?", "가상상사서울 1월 입금 얼마야?")]
    assert amounts == [0, 0, 5000]


def test_the_tax_on_the_schedule_is_the_tax_on_the_page() -> None:
    known = books(row("s", "sale", 100_000, "2026-03-01"), row("p", "purchase", 120_000, "2026-03-01"), facts=[CASH, ASSET, unbilled("f", 900_000, "가상고객 창고", "2026-12-20")])
    page = insight_routes.money(known, DAY)["corporate_tax"]["total"]
    assert page == sum(t["amount"] for t in tax_schedule(provisional.as_known(known, DAY), DAY) if "법인" in t["label"]) > 0


@pytest.mark.parametrize("order", [1, -1])
def test_a_job_linked_to_a_joint_receipt_takes_the_invoice_of_its_amount(order: int) -> None:
    links = [dict(id="l1", bank_id="r", invoice_id="i", amount=10_000), dict(id="l2", bank_id="r", invoice_id="j", amount=6000)][::order]
    known = books(row("i", "sale", 10_000, "2026-02-10"), row("j", "sale", 6000, "2026-03-10"), row("r", "receipt", 16_000, "2026-04-01"),
                  facts=[dict(unbilled("f", 10_000, "가상상사", "2026-01-15"), link="r")], links=links)
    months = [provisional.statement(known, date(2026, m, 1), date(2026, m, 28), DAY)["revenue"] for m in (1, 2, 3)]
    assert months == [10_000, 0, 6000]


@pytest.mark.parametrize("at", ["2026-09-19T17:00:55", "2026-09-19T08:00:55Z", "2026-09-19T17:00:55+09:00", "2026-09-19T17:00+09:00"])
def test_the_later_of_two_moments_holds_the_balance_in_any_clock(at: str) -> None:
    known = books(row("a", "payment", 1000, "2026-09-19", balance=10_000), row("b", "payment", 6000, "2026-09-19", balance=4000), who={"a": dict(at="2026-09-19T16:00:00", balance=10_000), "b": dict(at=at, balance=4000)})
    assert cash_forecast.outlook(known, DAY)["start"]["balance"] == 4000


def test_one_payment_before_the_opening_closes_one_announced_bill() -> None:
    bills = [dict(plan(k, day, amount, "가상카드"), note="card_bill") for k, day, amount in (("f", "2026-01-03", 5000), ("g", "2026-01-05", 6000))]
    known = books(row("b", "payment", 5000, "2025-12-31", "가상카드", "card_bill"), facts=[*bills, *(opening(k, k, "2026-01-01", 0 if k != "cash" else 10_000) for k in ("receivable", "payable", "cash"))])
    assert provisional.statement(known, *YEAR)["balance_check"]["liabilities"] == 6000


def test_what_was_paid_before_a_later_opening_is_inside_it() -> None:
    known = books(row("b", "payment", 5000, "2026-02-10", "가상카드", "card_bill"), facts=[opening(k, k, "2026-03-01", 10_000) for k in ("receivable", "payable", "cash")])
    assert provisional.statement(known, *YEAR)["profit"] == 0


def test_three_cancellations_with_credits_still_coming_are_taken_off_once() -> None:
    shop = dict(memberStoreRegNumber="1", cardNumber="4000****7890")
    approvals = [dict(card(f"a{n}", f"2026-03-0{n}", 11_000 - cut), source="approval", approved=11_000) for n, cut in ((1, 2000), (2, 6000), (3, 5000))]
    filed = [card(f"x{n}", f"2026-03-0{n}", 11_000) for n in (1, 2, 3)]
    credits = [card(f"c{n}", f"2026-03-1{n}", -amount) for n, amount in enumerate((1000, 3000, 3000, 5000, 1000))]
    for seen in range(len(credits) + 1):
        uses = [dict(u, **shop) for u in approvals + filed + credits[:seen]]
        assert sum(u["totalAmount"] for u in card_uses.without_repeats(uses)) == 20_000, seen


def test_the_equipment_of_a_joint_payment_is_known_by_net_and_tax() -> None:
    known = books(row("o", "purchase", 109_091, "2026-02-01", tax=10_909), row("e", "purchase", 120_000, "2026-03-01", tax=12_000), row("b", "payment", 252_000, "2026-03-05"),
                  facts=[dict(ASSET, link="b", tax=12_000)], links=[dict(id="l", bank_id="b", invoice_id="o", amount=120_000), dict(id="m", bank_id="b", invoice_id="e", amount=132_000)])
    assert provisional.statement(known, *YEAR)["profit"] == -109_091 - 18_000


def test_fifteen_debits_after_one_printed_balance_still_give_the_last() -> None:
    known = books(row("z", "payment", 500, "2026-09-19", balance=9500), *[row(f"d{n}", "payment", n, "2026-09-19") for n in range(1, 16)], facts=[CASH])
    assert cash_forecast.outlook(known, DAY)["start"]["balance"] == 9380


def test_two_overdue_quarters_are_both_shown() -> None:
    known = books(row("s", "sale", 10_000, "2026-02-01", tax=1000), row("t", "sale", 20_000, "2026-05-01", tax=2000))
    vat = insight_routes.money(known, DAY)["vat"]
    assert (vat["due"], [v["due"] for v in vat["later"]]) == (1000, [2000])
    assert [f["amount"] for f in answer("부가세 얼마야?", known, DAY)["figures"]] == [1000, 2000]


def test_the_first_day_of_the_bank_has_no_yesterday() -> None:
    assert "+0원" not in insight_routes.money(books(row("b", "receipt", 3000, "2026-09-20", balance=3000)), DAY)["brief"]


@pytest.mark.parametrize("item", [dict(ITEM, currency="USD"), dict(id="1", usedDateTime="2026-03-01T10:00:00", totalAmount=1100, supplyAmount=1000, vatAmount=100, currency="USD")])
def test_a_foreign_item_is_refused_before_it_is_read_as_won(item: dict) -> None:
    with pytest.raises(DomainError):
        card_uses.purchases([item])


@pytest.mark.parametrize("question", ["올해 매출하고 작년 매출 얼마야?", "2025년과 2026년 매출 얼마야?", "2월 10일과 3월 1일 매출 얼마야?", "2월 매출과 3월 매출 얼마야?", "부가세 법인세 얼마야?", "한별, 가상상사 매출 얼마야?", "내년 자금 부족해?"])
def test_more_joined_questions_get_no_single_figure(question: str) -> None:
    known = books(row("l", "sale", 90_000, "2025-02-01", tax=9000), row("s", "sale", 10_000, "2026-02-10", tax=1000), row("t", "sale", 5000, "2026-03-01", party="한별물산"), row("p", "purchase", 4000, "2025-03-01"), row("r", "receipt", 3000, "2025-01-05"), row("w", "payment", 2000), facts=[CASH])
    assert answer(question, known, DAY)["figures"] == []


def test_a_cancelled_invoice_names_what_cancelled_it() -> None:
    known = books(row("s", "sale", 10_000, "2026-02-01", "가상고객"), row("minus", "sale", -10_000, "2026-03-01", "가상고객"), facts=[dict(unbilled("f", 10_000, "가상고객", "2026-01-15"), link="s")])
    january = provisional.statement(known, date(2026, 1, 1), date(2026, 2, 28), DAY)
    assert "minus" in january["ids"]


@pytest.mark.parametrize("name", ["매입", "창고 설비 대금"])
@pytest.mark.parametrize("came,left", [("2026-09-19T00:00:00+00:00", 0), ("2026-08-01T00:00:00+00:00", 1)])
def test_a_plan_without_a_company_is_done_by_paying_a_bill_that_came_after_it(name: str, came: str, left: int) -> None:
    told = dict(plan("p", "2026-09-18", 6000, name), said_at="2026-09-10T00:00:00+00:00")
    known = books(row("i", "purchase", 6000, "2026-09-18", "새공급", created_at=came), row("b", "payment", 6000, "2026-09-18", "새공급"), facts=[CASH, told])
    assert len(cash_forecast.outlook(known, DAY, 30)["known"]) == left


def test_only_a_bill_of_like_size_is_asked_about_as_told_work() -> None:
    told = [unbilled("f", 1000, "지붕 공사"), dict(id="w", type="accrued_cost", party="직원", date="2026-12-31", supply=1000, state="ACTIVE", note="payroll_expense", said_at="2026-09-15T00:00:00")]
    said = lambda *bills: provisional.statement(books(*bills, facts=told), *YEAR)["to_confirm"]
    assert said(later("i", 1300, party="새고객"))
    assert not (said(later("i", 40_000, party="새고객")) + said(dict(later("p", 1300, party="새공급"), direction="purchase")))


def test_what_a_bill_holds_beyond_the_told_work_is_said() -> None:
    said = provisional.statement(books(later("i", 1300, party="한빛에너지서비스"), facts=[unbilled("f", 1000, "한빛 창고")]), *YEAR)["to_confirm"]
    assert [(q["net"], q["supply"]) for q in said] == [(1300, 1000)]


def test_an_overdue_vat_is_not_hidden_by_the_next_one() -> None:
    known = books(row("s", "sale", 10_000, "2026-02-01", tax=1000), row("t", "sale", 20_000, "2026-05-01", tax=2000), row("u", "sale", 5000, "2026-08-01", tax=500))
    vat = insight_routes.money(known, DAY)["vat"]
    assert [vat["due"], *(v["due"] for v in vat["later"])] == [1000, 2000, 500] == [f["amount"] for f in answer("부가세 얼마야?", known, DAY)["figures"]]


@pytest.mark.parametrize("question", ["어제와 오늘 매출 얼마야?", "2026-09-19와 2026-09-20 매출 얼마야?", "이번 주와 지난 주 매출 얼마야?", "2025년 2026년 매출 얼마야?", "매출 순익 얼마야?", "매출액과 영업이익 얼마야?", "잔액 이익 얼마야?"])
def test_two_days_or_two_measures_get_no_single_figure(question: str) -> None:
    known = books(row("l", "sale", 90_000, "2025-02-01"), row("s", "sale", 10_000, "2026-09-19"), row("t", "sale", 50_000, "2026-09-20"), row("p", "purchase", 100, "2025-02-01"), row("r", "receipt", 100, "2025-02-01"), facts=[CASH])
    assert answer(question, known, DAY)["figures"] == []


def test_money_sent_before_the_opening_pays_the_bill_that_came_after_it() -> None:
    known = books(row("b", "payment", 10_000, "2025-12-28", "가상공급"), row("i", "purchase", 10_000, "2026-01-05", "가상공급"),
                  facts=[opening("ap", "payable", "2026-01-01", 0, "가상공급")], links=[dict(id="l", bank_id="b", invoice_id="i", amount=10_000)])
    assert insight_routes.money(known, DAY)["payable"]["total"] == 0


def test_a_supplier_known_from_the_opening_keeps_its_plan() -> None:
    known = books(row("b", "payment", 6000, "2026-09-20", "전혀다른곳"), facts=[CASH, opening("ap", "payable", "2026-01-01", 6000, "담장상사"), plan("p", "2026-09-22", 6000, "담장상사")])
    assert ["p"] in [i["ids"][:1] for i in cash_forecast.outlook(known, DAY, 30)["known"]]


@pytest.mark.parametrize("tax,supply", [(1000, 10_000), (0, 11_000)])
def test_a_told_check_card_cost_keeps_the_tax_on_its_slip(tax: int, supply: int) -> None:
    told = dict(id="f", date="2026-08-02", type="accrued_cost", party="가상문구", supply=supply, tax=tax, state="ACTIVE", link="b", note="supplies_expense")
    used = dict(card("u", "2026-08-02", 11_000, memberStoreName="가상문구"), supplyAmount=10_000, taxAmount=1000, deductionStatus="DEDUCTIBLE")
    result = provisional.statement(books(row("b", "payment", 11_000, "2026-08-02", "가상문구", "debit_card"), row("s", "sale", 10_000, "2026-08-03", tax=1000), facts=[told], cards=[used], who=BY_CARD), *YEAR)
    assert (result["vat"]["due"], result["profit"], result["balance_check"]["difference"]) == (0, 0, 0)


def test_debts_before_their_first_record_are_unknown() -> None:
    known = books(row("w", "payment", 500, "2026-01-05", use="wage"), facts=[opening("ar", "receivable", "2026-09-01", 7000)])
    assert answer("3월 받을 돈 얼마야?", known, DAY)["figures"] == []
    later_ = insight_routes.money(books(facts=[unbilled("f", 1000, when="2026-12-20")]), DAY)
    assert (later_["receivable"]["total"], later_["vat"]["due"]) == (None, None)


def test_a_past_balance_knows_the_company_that_came_later() -> None:
    known = books(row("a", "sale", 10_000, "2026-01-02", "가상상사"), row("r", "receipt", 5000, "2026-01-20", "가상상사서울"), row("b", "sale", 5000, "2026-07-01", "가상상사서울"))
    assert answer("1월 가상상사 받을 돈 얼마야?", known, DAY)["figures"][0]["amount"] == 10_000


def test_an_old_bill_pays_only_the_opening_of_its_own_company() -> None:
    who = {"old": dict(party="가상상사", party_id="1"), "other": dict(party="가상상사서울", party_id="2")}
    known = books(row("old", "sale", 6000, "2025-11-01", "가상상사"), row("other", "sale", 4000, "2025-11-02", "가상상사서울"), row("r", "receipt", 6000, "2026-01-10", "가상상사"),
                  facts=[opening("ar", "receivable", "2026-01-01", 4000, "가상상사서울")], links=[dict(id="l", bank_id="r", invoice_id="old", amount=6000)], who=who)
    assert insight_routes.money(known, DAY)["receivable"]["total"] == 4000


def test_money_to_a_shared_representative_is_read_alike_on_the_page_and_in_answers() -> None:
    who = {"a": dict(party="소나무설비", party_id="1", person="김하늘"), "b": dict(party="소나무상사", party_id="2", person="김하늘"), "q": dict(names=["김하늘"])}
    known = books(row("a", "purchase", 5000, "2026-08-01", "소나무설비"), row("b", "purchase", 7000, "2026-08-01", "소나무상사"), row("q", "payment", 5000, "2026-08-20", "김하늘"), who=who)
    lines = {p["party"]: p for p in insight_routes.money(known, DAY)["payable"]["parties"]}
    assert list(lines) == ["소나무상사"] and answer("소나무설비에 보낸 돈 얼마야?", known, DAY)["figures"][0]["amount"] == 5000


def test_an_approval_is_one_record_however_its_card_is_written() -> None:
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=0, cancelType="NONE", usedAt="2026-03-01", memberStoreName="가상문구")
    ids = {card_uses.purchases([dict(approval, cardNo=number)])[0]["id"] for number in ("4000*****7890", "4000-*****-7890", "4000●●●●●7890")}
    assert len(ids) == 1


def test_a_bill_announced_before_the_opening_and_paid_after_it_is_inside_it() -> None:
    bill = dict(plan("f", "2026-03-30", 5000, "가상카드"), note="card_bill")
    known = books(row("b", "payment", 5000, "2026-04-02", "가상카드", "card_bill"), facts=[bill, *(opening(k, k, "2026-04-01", 10_000) for k in ("receivable", "payable", "cash"))])
    assert provisional.statement(known, *YEAR)["profit"] == 0


def test_a_joint_job_belongs_to_each_company_that_was_billed() -> None:
    links = [dict(id="l", bank_id="r", invoice_id="i", amount=10_000), dict(id="m", bank_id="r", invoice_id="j", amount=6000)]
    known = books(row("i", "sale", 10_000, "2026-02-10", "가상상사"), row("j", "sale", 6000, "2026-02-11", "별빛유통"), row("r", "receipt", 16_000, "2026-04-01", "가상상사"),
                  facts=[dict(unbilled("f", 16_000, "합동 공사", "2026-02-01"), link="r")], links=links)
    assert [answer(f"{who} 매출 얼마야?", known, DAY)["figures"][0]["amount"] for who in ("가상상사", "별빛유통")] == [10_000, 6000]


def test_two_issuers_may_share_the_last_digits() -> None:
    known = books(row("b", "payment", 1100, "2026-03-02", "가상문구", "debit_card"), who=BY_CARD,
                  cards=[dict(card("u", "2026-03-02", 1100, memberStoreName="가상문구"), cardCompany="가나카드", cardNumber="****7890"), dict(card("v", "2026-05-02", 7000), cardCompany="다라카드", cardNumber="****7890")])
    assert provisional.statement(known, *YEAR)["profit"] == -8100


@pytest.mark.parametrize("order", [1, -1])
def test_a_printed_balance_after_one_silent_debit_is_found_in_any_input_order(order: int) -> None:
    rows = [row("z", "payment", 500, "2026-09-19", balance=9499), *[row(f"d{n}", "payment", n, "2026-09-19") for n in range(1, 17)]][::order]
    assert cash_forecast.outlook(books(*rows, facts=[CASH]), DAY)["start"]["balance"] == 10_000 - 500 - 136


def test_a_bank_export_is_read_in_won_and_on_the_korean_day() -> None:
    moved = dict(transactionId=1, inAmount=1000, outAmount=0, afterBalance=1000, transactionAt="2026-11-30T16:00:00Z", transactionName="고객")
    assert clobe_ledger._bank_facts(moved)[2] == date(2026, 12, 1)
    with pytest.raises(ValueError):
        clobe_ledger._bank_facts(dict(moved, currency="USD"))


def test_no_card_number_stays_in_the_name_on_an_invoice() -> None:
    kept = parties.invoice_identity(dict(type="SALES", contractorRegNumber="1", contractorCompanyName="가상 4000001234567899", contractorName="김 4000-0012-3456-7899"))
    assert "4567899" not in json.dumps(kept) and "7899" not in kept["person"]


@pytest.mark.parametrize("question,amount", [("외상매입금 잔액 얼마야?", 4000), ("매출처 미수 잔액 합계 알려줘", 10_000), ("가상상사 매출 미수 잔액", 10_000)])
def test_the_balance_of_a_debt_is_one_figure(question: str, amount: int) -> None:
    known = books(row("s", "sale", 10_000), row("p", "purchase", 4000, party="가상공급"))
    assert answer(question, known, DAY)["figures"][0]["amount"] == amount


@pytest.mark.parametrize("name", ["창고 설비 대금", "새고객"])
@pytest.mark.parametrize("receipts,left", [([("2026-09-19", 6000)], []), ([("2026-09-05", 2000), ("2026-09-19", 4000)], []), ([("2026-09-05", 2000)], [4000]), ([], [6000])])
def test_a_plan_that_became_an_invoice_is_what_is_open_on_it(name: str, receipts: list, left: list) -> None:
    told = dict(id="p", type="planned_receipt", party=name, date="2026-09-03", supply=6000, state="ACTIVE", said_at="2026-08-20T00:00:00+00:00")
    known = books(row("i", "sale", 6000, "2026-09-02", "새고객", created_at="2026-09-02T00:00:00+00:00"), *(row(f"r{n}", "receipt", amount, day, "새고객") for n, (day, amount) in enumerate(receipts)), facts=[CASH, told])
    assert [i["amount"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == left


@pytest.mark.parametrize("paid,asked", [(5800, True), (3000, False)])
def test_a_plan_paid_with_another_amount_is_asked_about(paid: int, asked: bool) -> None:
    told = dict(plan("p", "2026-09-18", 6000, "창고 설비 대금"), said_at="2026-09-10T00:00:00+00:00")
    known = books(row("i", "purchase", paid, "2026-09-18", "새공급", created_at="2026-09-18T00:00:00+00:00"), row("b", "payment", paid, "2026-09-18", "새공급"), facts=[CASH, told])
    item, = insight_routes.money(known, DAY)["known"]
    assert item["amount"] == -6000 and (item["maybe"] and item["maybe"]["id"]) == ("b" if asked else None)


def told_cost(ident: str, supply: int, party: str, **more: object) -> dict:
    return dict(dict(id=ident, date="2026-08-31", type="accrued_cost", party=party, supply=supply, state="ACTIVE", said_at="2026-08-01T00:00:00+00:00"), **more)


@pytest.mark.parametrize("fact,payee,use", [(told_cost("w", 5000, "김직원 8월 급여", note="payroll_expense"), "김직원", "wage"), (told_cost("w", 5000, "사회보험 8월분", note="social_insurance_expense"), "공단", "social_insurance"),
                                            (told_cost("w", 5000, "가상공급 자재", type="unbilled_cost", tax=500), "가상공급", None)])
def test_a_told_cost_and_its_own_payment_are_one_cost(fact: dict, payee: str, use: str | None) -> None:
    known = books(row("b", "payment", 5000 + fact.get("tax", 0), "2026-08-25", payee, use), facts=[fact])
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (-5000, 0)
    billed = dict(known, transactions=[*known["transactions"], later("i", 5000, "2026-09-10", party="가상공급")])
    billed["transactions"][-1]["direction"] = "purchase"
    assert provisional.statement(billed, *YEAR)["profit"] == (-5000 if use is None else -10_000)


def test_debts_say_what_told_work_they_leave_out() -> None:
    known = books(row("s", "sale", 4000, "2026-08-01", tax=400), facts=[dict(unbilled("f", 10_000, "지붕 공사", "2026-08-31"), tax=1000)])
    page = insight_routes.money(known, DAY)["receivable"]
    assert (page["total"], page["told"]) == (4400, dict(amount=11_000, ids=["f"])) and "11,000원" in answer("받을 돈 얼마야?", known, DAY)["text"]


def test_a_check_card_slip_newer_than_the_bank_counts() -> None:
    shop = dict(memberStoreName="가상문구")
    known = books(row("b", "payment", 1100, "2026-08-02", "가상문구", "debit_card"), who=BY_CARD, cards=[card("u", "2026-08-02", 1100, **shop), card("v", "2026-08-11", 20_000, **shop)])
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (-21_100, 0)


@pytest.mark.parametrize("name,payee,use,paid", [("부가세", "세무서", "vat", 10_000), ("부가세", "세무서", "vat", 9900)])
def test_a_tax_plan_is_done_when_the_tax_is_paid(name: str, payee: str, use: str, paid: int) -> None:
    known = books(row("b", "payment", paid, "2026-09-19", payee, use), facts=[CASH, dict(plan("p", "2026-09-21", 10_000, name), said_at="2026-09-01T00:00:00+00:00")])
    assert cash_forecast.outlook(known, DAY, 30)["known"] == []


@pytest.mark.parametrize("paid,left", [([], 1.0), (["all"], 0), (["half"], 0.5)])
def test_corporate_tax_paid_early_leaves_the_schedule(paid: list, left: float) -> None:
    base = [row("s", "sale", 1_000_000, "2026-02-01")]
    day, due = date(2027, 3, 26), lambda known: sum(t["amount"] for t in tax_schedule(known, date(2027, 3, 26)) if t["label"] == "법인세")
    whole = due(books(*base))
    money = [row("b", "payment", whole if k == "all" else whole // 2, "2027-03-20", "국세청 법인세", "other_tax") for k in paid]
    assert whole > 0 and abs(due(books(*base, *money)) - whole * left) <= 1


def test_a_cancelled_invoice_of_equipment_makes_no_income() -> None:
    known = books(row("s", "sale", 200_000, "2026-02-01", "가상고객"), row("p", "purchase", 120_000, "2026-03-01"), row("minus", "purchase", -120_000, "2026-08-01"), facts=[ASSET])
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (182_000, 0)
    again = dict(known, transactions=[*known["transactions"], row("new", "purchase", 120_000, "2026-08-02")])
    result = provisional.statement(again, *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (182_000, 0)


def test_a_shared_representative_pays_what_is_still_open() -> None:
    who = {"a": dict(party="소나무설비", party_id="1", person="김하늘"), "b": dict(party="소나무상사", party_id="2", person="김하늘"), "r": dict(names=["소나무설비"]), "q": dict(names=["김하늘"])}
    known = books(row("a", "sale", 5000, "2026-08-01", "소나무설비"), row("b", "sale", 5000, "2026-08-01", "소나무상사"), row("r", "receipt", 5000, "2026-08-10", "소나무설비"), row("q", "receipt", 5000, "2026-08-20", "김하늘"), who=who)
    assert insight_routes.money(known, DAY)["receivable"]["total"] == 0


@pytest.mark.parametrize("question", ["작년 올해 매출 얼마야?", "작년 매출 올해 매출 얼마야?", "2025 2026 매출 얼마야?", "2026-02-10, 2026-03-01 매출 얼마야?", "2월 3월 매출 얼마야?"])
def test_two_periods_side_by_side_get_no_single_figure(question: str) -> None:
    known = books(row("l", "sale", 90_000, "2025-02-01"), row("s", "sale", 10_000, "2026-02-10"), row("t", "sale", 5000, "2026-03-01"))
    assert answer(question, known, DAY)["figures"] == []


def test_two_printed_balances_among_many_equal_debits_give_the_last_in_any_order() -> None:
    printed = [row("x", "payment", 100, "2026-09-19", balance=9900), row("y", "payment", 200, "2026-09-19", balance=8900)]
    silent = [row(f"d{n}", "payment", 100, "2026-09-19") for n in range(17)]
    for first in (printed, printed[::-1]):
        assert cash_forecast.outlook(books(*first, *silent, facts=[CASH]), DAY)["start"]["balance"] == 8000


def test_an_export_keeps_its_purchase_and_its_day_however_it_is_written() -> None:
    assert len({card_uses.purchases([dict(ITEM, cardNumber=n)])[0]["id"] for n in ("4000-12**-****-7890", "400012******7890", "400012●●●●●●7890")}) == 1
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=0, cancelType="NONE", memberStoreName="가상문구")
    one, two = (card_uses.purchases([dict(approval, usedAt=at)])[0] for at in ("2026-03-31T16:00:00Z", "2026-04-01T01:00:00+09:00"))
    assert (one["id"], one["usedDate"]) == (two["id"], "2026-04-01")
    assert card_uses.purchases([dict(approval, usedAt="2026-04-01", cardCompany="가나카드")])[0]["id"] != card_uses.purchases([dict(approval, usedAt="2026-04-01", cardCompany="다라카드")])[0]["id"]


def test_equal_wages_of_two_months_are_each_one_cost() -> None:
    months = [told_cost(f"w{m}", 6000, "김직원 급여", date=f"2026-0{m}-28", note="payroll_expense", said_at=f"2026-0{m}-20T00:00:00+00:00") for m in (6, 7)]
    known = books(*(row(f"b{m}", "payment", 6000, f"2026-0{m}-25", "김직원", "wage") for m in (6, 7)), facts=months)
    assert provisional.statement(known, *YEAR)["profit"] == -12_000


def test_a_wage_paid_before_it_was_told_is_another_one() -> None:
    fact = told_cost("w", 6000, "김직원 급여", note="payroll_expense", said_at="2026-08-25T12:00:00+09:00")
    known = lambda at: books(row("b", "payment", 6000, "2026-08-25", "김직원", "wage"), facts=[fact], who={"b": dict(names=["김직원"], at=at)})
    assert [provisional.statement(known(f"2026-08-25T{hour}:00:00"), *YEAR)["profit"] for hour in ("09", "13")] == [-12_000, -6000]


def test_a_purchase_paid_in_parts_before_its_invoice_is_one_cost() -> None:
    fact, plan_ = told_cost("c", 6000, "가상공급 자재", type="unbilled_cost"), dict(plan("p", "2026-09-10", 6000, "가상공급"), said_at="2026-08-01T00:00:00+00:00")
    parts = [row(f"b{n}", "payment", 3000, f"2026-09-0{n}", "가상공급", "invoice_settlement") for n in (8, 9)]
    bill = row("i", "purchase", 6000, "2026-09-10", "가상공급", created_at="2026-09-10T00:00:00+00:00")
    for rows in ([], parts[:1], parts, [*parts, bill]):
        assert provisional.statement(books(*rows, facts=[fact]), *YEAR)["profit"] == -6000, len(rows)
    page = insight_routes.money(books(*parts, bill, facts=[CASH, fact, plan_]), DAY)
    assert (page["payable"]["total"], page["known"], page["shortfall"]) == (0, [], None)


@pytest.mark.parametrize("name,use,said,days", [("부가세", "vat", "세무서", ["2026-08-20"]), ("부가세", "vat", "세무서", ["2026-09-05", "2026-09-19"]), ("법인세", "other_tax", "국세청 법인세", ["2026-09-01", "2026-09-19"])])
def test_a_tax_plan_loses_what_was_paid_early_or_in_parts(name: str, use: str, said: str, days: list) -> None:
    told = dict(plan("p", "2026-09-21", 9000, name), said_at="2026-08-01T00:00:00+00:00")
    rows = [row(f"b{n}", "payment", 9000 // len(days), day, said, use) for n, day in enumerate(days)]
    left = lambda some: [i["amount"] for i in cash_forecast.outlook(books(*some, facts=[dict(CASH, supply=20_000, amount=20_000), told]), DAY, 30)["known"]]
    assert left(rows) == [] and left(rows[1:]) == ([-9000] if len(days) == 1 else [-4500])


def test_a_trade_payment_does_not_pay_a_planned_tax() -> None:
    known = books(row("b", "payment", 6000, "2026-09-19", "가상공급", "invoice_settlement"), facts=[CASH, dict(plan("p", "2026-09-21", 6000, "부가세"), said_at="2026-09-10T00:00:00+00:00")])
    assert [i["amount"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == [-6000]


def test_told_work_is_still_named_after_the_new_year_and_for_one_customer() -> None:
    known = books(later("i", 4000, party="가상고객"), facts=[dict(unbilled("f", 10_000, "가상고객", "2026-12-20"), tax=1000)])
    january = date(2027, 1, 2)
    assert insight_routes.money(known, january)["receivable"]["told"] == dict(amount=6600, ids=["f", "i"])
    said = answer("가상고객 받을 돈 얼마야?", known, january)
    assert "6,600원" in said["text"] and {"f", "i"} <= set(said["figures"][0]["ids"])


def test_one_payment_carries_out_one_of_two_equal_plans() -> None:
    plans = [dict(plan(k, day, 6000, "가상공급"), said_at="2026-09-01T00:00:00+00:00") for k, day in (("p", "2026-09-18"), ("q", "2026-09-22"))]
    known = books(row("i", "purchase", 6000, "2026-09-11", "가상공급", created_at="2026-09-12T00:00:00+00:00"), row("b", "payment", 6000, "2026-09-18", "가상공급"), facts=[CASH, *plans])
    assert [i["ids"][0] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == ["q"]


def test_a_known_company_keeps_its_plan_when_a_longer_name_is_billed() -> None:
    told = dict(plan("p", "2026-09-20", 6000, "가상상사"), said_at="2026-09-10T00:00:00+00:00")
    known = books(row("i", "purchase", 6000, "2026-09-12", "가상상사서울", created_at="2026-09-12T00:00:00+00:00"), row("b", "payment", 6000, "2026-09-19", "가상상사서울"),
                  facts=[CASH, opening("ap", "payable", "2026-01-01", 6000, "가상상사"), told])
    assert [i["amount"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == [-6000]


def test_equipment_invoiced_again_costs_its_monthly_share_in_every_month_and_year() -> None:
    known = books(row("p", "purchase", 120_000, "2026-03-01"), row("minus", "purchase", -120_000, "2027-01-02"), row("new", "purchase", 120_000, "2027-01-03"), facts=[ASSET])
    seen = date(2027, 2, 1)
    assert provisional.statement(known, *YEAR, seen)["profit"] == -18_000
    assert provisional.statement(known, date(2027, 1, 1), date(2027, 12, 31))["profit"] == -24_000
    same = dict(known, transactions=[dict(r, event_date=r["event_date"].replace("2027-01", "2026-08")) for r in known["transactions"]])
    assert {p for p in monthly(same)} == {0, -2000}


def test_a_shared_representative_is_not_taken_for_a_company_after_a_first_transfer() -> None:
    who = {"a": dict(party="소나무설비", party_id="1", person="김하늘"), "b": dict(party="소나무상사", party_id="2", person="김하늘"), "r": dict(names=["김하늘"]), "q": dict(names=["김하늘"])}
    known = books(row("a", "sale", 10_000, "2026-08-01", "소나무설비"), row("b", "sale", 15_000, "2026-08-01", "소나무상사"), row("r", "receipt", 1000, "2026-08-10", "김하늘"), row("q", "receipt", 10_000, "2026-08-20", "김하늘"), who=who)
    figure = answer("소나무설비 입금 얼마야?", known, DAY)["figures"][0]
    assert figure["amount"] == 10_000 and figure["ids"] == ["a", "q"]


def test_a_purchase_told_for_next_year_changes_no_answer_of_this_one() -> None:
    known = books(row("s", "sale", 100_000, "2026-08-01", tax=10_000), facts=[told_cost("n", 10_000, "가상공급 자재", date="2027-01-02", type="unbilled_cost")])
    assert [answer(q, known, DAY)["figures"][0]["amount"] for q in ("올해 이익 얼마야?", "부가세 얼마야?")] == [100_000, 10_000]


def test_vat_without_an_invoice_or_card_is_unknown() -> None:
    assert answer("부가세 얼마야?", books(facts=[dict(unbilled("f", 10_000, when="2026-08-31"), tax=1000)]), DAY)["figures"] == []


@pytest.mark.parametrize("question", ["1분기 2분기 매출 얼마야?", "지난달 이번달 매출 얼마야?", "작년 9월 매출 올해 9월 매출 얼마야?", "작년 9월 올해 9월 매출 얼마야?", "상반기 하반기 매출 얼마야?", "매출 법인세 얼마야?"])
def test_more_periods_side_by_side_get_no_single_figure(question: str) -> None:
    known = books(row("l", "sale", 90_000, "2025-02-01"), row("s", "sale", 10_000, "2026-02-10"), row("t", "sale", 5000, "2026-08-01"), row("p", "purchase", 1, "2025-01-01"), row("r", "receipt", 1, "2025-01-01"))
    assert answer(question, known, DAY)["figures"] == []


def test_a_cancellation_finds_its_approval_when_the_mask_changed() -> None:
    approval = dict(approvalNo="77", cardNo="4000*****7890", usedKrwAmount=11000, canceledKrwAmount=0, cancelType="NONE", usedAt="2026-03-01", memberStoreName="가상문구")
    assert len({card_uses.purchases([dict(approval, cardNo=n)])[0]["id"] for n in ("4000*****7890", "****7890", "*********890")}) == 1


def test_purchases_of_two_named_issuers_are_two() -> None:
    shop = dict(memberStoreRegNumber="1", cardNumber="4000*****7890")
    uses = [dict(card("a", "2026-03-01", 11_000), source="approval", approved=11_000, cardCompany="가나카드"), dict(card("x", "2026-03-01", 11_000), cardCompany="다라카드")]
    assert sum(u["totalAmount"] for u in card_uses.without_repeats([dict(u, **shop) for u in uses])) == 22_000


def test_wages_cannot_be_settled_by_an_invoice() -> None:
    fact = dict(told_cost("w", 6000, "가상공급", note="payroll_expense"), revision=1)
    bill = row("i", "purchase", 6000, "2026-08-31", "가상공급")
    assert owner_facts.settle_candidates([fact], [bill]) == [] and owner_facts.settle_candidates([dict(fact, note="supplies_expense")], [bill])


@pytest.mark.parametrize("parts,left", [([], [-6000]), ([2000], [-4000]), ([2000, 4000], [])])
def test_parts_paid_before_the_invoice_leave_the_plan(parts: list, left: list) -> None:
    told = dict(plan("p", "2026-09-21", 6000, "가상공급"), said_at="2026-09-01T00:00:00+00:00")
    known = books(*(row(f"b{n}", "payment", amount, f"2026-09-1{n}", "가상공급") for n, amount in enumerate(parts)), facts=[CASH, told])
    assert [i["amount"] for i in cash_forecast.outlook(known, DAY, 30)["known"]] == left


def test_a_purchase_paid_whole_and_invoiced_in_two_is_one_cost_all_along() -> None:
    fact = told_cost("c", 6000, "가상공급 자재", type="unbilled_cost")
    rows = [row("b", "payment", 6000, "2026-09-08", "가상공급"), *(row(f"i{n}", "purchase", 3000, f"2026-09-1{n}", "가상공급", created_at=f"2026-09-1{n}T00:00:00+00:00") for n in (0, 5))]
    for n in (1, 2, 3):
        known = books(*rows[:n], facts=[fact])
        result = provisional.statement(known, *YEAR)
        # Until the last invoice the first one stays open: more money than a bill may be a cost of its own.
        assert (result["profit"], result["balance_check"]["difference"], insight_routes.money(known, DAY)["payable"]["total"]) == (-6000, 0, {1: 0, 2: 3000, 3: 0}[n]), n


@pytest.mark.parametrize("facts", [[], [ASSET]])
def test_an_invoice_paid_and_then_cancelled_and_issued_again_changes_no_past_year(facts: list) -> None:
    rows = [row("p", "purchase", 120_000, "2026-03-01"), row("b", "payment", 120_000, "2026-03-20"), row("minus", "purchase", -120_000, "2027-01-05"), row("new", "purchase", 120_000, "2027-01-06")]
    seen = date(2027, 1, 31)
    for n, owed in ((2, 0), (3, -120_000), (4, 0)):
        known = books(*rows[:n], facts=facts)
        assert provisional.statement(known, *YEAR, seen)["profit"] == (-18_000 if facts else -120_000), n
        assert insight_routes.money(known, seen)["payable"]["total"] == owed, n
    assert provisional.statement(books(*rows, facts=facts), date(2027, 1, 1), date(2027, 12, 31))["profit"] == (-24_000 if facts else 0)


def test_a_sale_paid_and_then_cancelled_is_money_to_give_back() -> None:
    rows = [row("s", "sale", 5000, "2026-08-01", "가상고객"), row("r", "receipt", 5000, "2026-08-10", "가상고객"), row("minus", "sale", -5000, "2026-09-01", "가상고객"), row("new", "sale", 5000, "2026-09-02", "가상고객")]
    totals = [(insight_routes.money(books(*rows[:n]), DAY)["receivable"]["total"], provisional.statement(books(*rows[:n]), *YEAR)["revenue"]) for n in (2, 3, 4)]
    assert totals == [(0, 5000), (-5000, 0), (0, 5000)]


def test_an_unpaid_invoice_is_the_one_a_cancellation_takes_back() -> None:
    known = books(row("a", "purchase", 5000, "2026-07-01"), row("b", "purchase", 5000, "2026-08-01"), row("p", "payment", 5000, "2026-07-20"), row("minus", "purchase", -5000, "2026-09-01"))
    assert insight_routes.money(known, DAY)["payable"]["total"] == 0


SAID = "2026-09-01T00:00:00+00:00"


def left_of(known: dict, day: date = DAY) -> list[tuple[str, int]]:
    return [(i["party"], i["amount"]) for i in insight_routes.money(known, day)["known"]]


@pytest.mark.parametrize("tax", ["부가세", "법인세", "사회보험"])
def test_a_paid_trade_invoice_does_not_pay_a_planned_tax(tax: str) -> None:
    known = books(row("i", "purchase", 6000, "2026-09-13", "가상공급", created_at="2026-09-14T00:00:00+00:00"), row("b", "payment", 6000, "2026-09-15", "가상공급", "invoice_settlement"),
                  facts=[CASH, dict(plan("p", "2026-09-21", 6000, tax), said_at=SAID)])
    assert left_of(known) == [(tax, -6000)]


def test_a_bank_fee_is_no_part_of_a_planned_price() -> None:
    rows = [row("b", "payment", 2500, "2026-09-18", "가상공급", "invoice_settlement", bank_fee=500), row("c", "payment", 4500, "2026-09-20", "가상공급", "invoice_settlement", bank_fee=500)]
    facts = [CASH, dict(plan("p", "2026-09-20", 6000, "가상공급"), said_at=SAID)]
    assert [left_of(books(*rows[:n], facts=facts)) for n in (1, 2)] == [[("가상공급", -4000)], []]


def test_a_wage_told_for_next_year_is_not_the_one_paid_now() -> None:
    coming = told_cost("w", 6000, "김직원 1월 급여", date="2027-01-25", note="payroll_expense")
    assert provisional.statement(books(row("b", "payment", 6000, "2026-08-25", "김직원", "wage"), facts=[coming]), *YEAR)["profit"] == -6000


@pytest.mark.parametrize("day,due", [(date(2027, 3, 31), True), (date(2027, 4, 10), True), (date(2027, 5, 5), False)])
def test_an_unpaid_corporate_tax_is_late_on_its_day_and_not_gone(day: date, due: bool) -> None:
    assert any(t["label"] == "법인세" for t in tax_schedule(books(row("s", "sale", 1_000_000, "2026-02-01")), day)) is due


def test_a_tax_plan_replaces_the_estimate_whatever_its_amount_and_name() -> None:
    sale, said = row("s", "sale", 1_000_000, "2026-02-01"), "2027-03-01T00:00:00+00:00"
    national = dict(plan("p", "2027-03-31", 60_000, "법인세"), said_at=said)
    paid = row("b", "payment", 60_000, "2027-03-20", "국세청 법인세", "other_tax")
    assert not [x for x in left_of(books(sale, paid, facts=[CASH, national]), date(2027, 3, 26)) if "법인세" in x[0]]
    assert [x[1] for x in left_of(books(sale, facts=[CASH, national]), date(2027, 3, 26)) if "법인세" in x[0]] == [-60_000]
    local = dict(plan("q", "2027-04-30", 9000, "지방소득세"), said_at=said)
    assert len([x for x in left_of(books(sale, facts=[CASH, local]), date(2027, 4, 1)) if "지방소득세" in x[0]]) == 1


def test_a_part_payment_carries_out_one_plan() -> None:
    linked = dict(plan("f", "2026-09-20", 6000, "가상공급"), link="i", said_at="2026-09-04T00:00:00+00:00")
    other = dict(plan("g", "2026-09-21", 3000, "가상공급"), said_at="2026-09-04T00:00:00+00:00")
    known = books(row("i", "purchase", 6000, "2026-09-03", "가상공급", created_at="2026-09-03T00:00:00+00:00"), row("b", "payment", 3000, "2026-09-18", "가상공급"),
                  facts=[CASH, linked, other], links=[dict(id="l", bank_id="b", invoice_id="i", amount=3000)])
    assert left_of(known) == [("가상공급", -3000), ("가상공급", -3000)]


@pytest.mark.parametrize("bill,cash,side", [("purchase", "payment", "payable"), ("sale", "receipt", "receivable")])
def test_a_cancelled_invoice_that_was_paid_in_parts_is_a_credit_with_its_proof(bill: str, cash: str, side: str) -> None:
    known = books(row("i", bill, 6000, "2026-09-01", "가상공급"), row("a", cash, 2000, "2026-09-02", "가상공급", "invoice_settlement"),
                  row("b", cash, 4000, "2026-09-04", "가상공급", "invoice_settlement"), row("x", bill, -6000, "2026-09-08", "가상공급"))
    assert (insight_routes.money(known, DAY)[side]["total"], provisional.statement(known, *YEAR)["profit"]) == (-6000, 0)
    assert set(answer("줄 돈 얼마야?" if side == "payable" else "받을 돈 얼마야?", known, DAY)["figures"][0]["ids"]) == {"i", "a", "b", "x"}


def test_equipment_told_first_and_invoiced_again_costs_its_yearly_share() -> None:
    who = "가상공급"
    known = books(row("p", "purchase", 120_000, "2026-03-01", who, created_at="2026-03-01T00:00:00+00:00"), row("minus", "purchase", -120_000, "2026-08-01", who),
                  row("new", "purchase", 120_000, "2026-08-02", who, created_at="2026-08-02T00:00:00+00:00"),
                  facts=[ASSET, told_cost("c", 120_000, who, type="unbilled_cost", date="2026-02-28", said_at="2026-02-20T00:00:00+00:00")])
    assert provisional.statement(known, *YEAR)["profit"] == -18_000


def test_one_check_card_with_two_masks_is_one_card() -> None:
    end = ITEM["cardNumber"][-4:]
    who = {k: dict(names=[n], transfer="체크카드") for k, n in (("b", "가상문구"), ("c", "체크결제"))}
    for mask in (ITEM["cardNumber"], "****" + end):
        known = books(row("b", "payment", 1100, "2026-08-02", "가상문구", "debit_card"), row("c", "payment", 22_000, "2026-08-03", "체크결제", "debit_card"), who=who,
                      cards=[card("u", "2026-08-02", 1100, memberStoreName="가상문구"), card("v", "2026-08-03", 22_000, memberStoreName="별빛미술", cardNumber=mask)])
        assert provisional.statement(known, *YEAR)["profit"] == -23_100


@pytest.mark.parametrize("question", ["2025년 9월 2026년 9월 매출 얼마야?", "2025년 9월 매출 2026년 9월 매출 얼마야?", "2026년 1분기 2026년 2분기 매출 얼마야?", "하반기 상반기 매출 얼마야?"])
def test_periods_with_a_numeric_year_or_in_reverse_get_no_single_figure(question: str) -> None:
    assert answer(question, books(row("l", "sale", 90_000, "2025-02-01"), row("s", "sale", 10_000, "2026-02-10")), DAY)["figures"] == []


def test_a_check_card_slip_left_out_is_always_said() -> None:
    shop = dict(memberStoreName="가상문구")
    known = books(row("b", "payment", 1100, "2026-08-02", "가상문구", "debit_card"), row("y", "payment", 25_000, "2026-08-10", "가상문구"), row("z", "receipt", 100, "2026-08-12", "이자", "interest_income"),
                  who=BY_CARD, cards=[card("u", "2026-08-02", 1100, **shop), card("v", "2026-08-11", 20_000, **shop)])
    assert any("20,000원" in a for a in insight_routes.money(known, DAY)["year"]["assumptions"])


def test_money_a_person_linked_to_one_cost_pays_no_other() -> None:
    facts = [told_cost("g", 6000, "가상공급", type="unbilled_cost", date="2026-09-07", said_at=SAID), told_cost("a", 6000, "가상공급", type="unbilled_cost", date="2026-09-05", link="b", said_at="2026-09-06T00:00:00+00:00")]
    result = provisional.statement(books(row("b", "payment", 6000, "2026-09-05", "가상공급", "invoice_settlement"), facts=facts), *YEAR)
    assert (result["profit"], result["told_open"]["purchase"]) == (-12_000, [("g", 6000, [])])


def test_a_customer_is_not_the_supplier_with_a_longer_name() -> None:
    known = books(row("s", "sale", 8000, "2026-08-01", "가상상사"), row("i", "purchase", 6000, "2026-09-12", "가상상사서울", created_at="2026-09-12T00:00:00+00:00"),
                  row("b", "payment", 6000, "2026-09-16", "가상상사서울", "invoice_settlement"), facts=[CASH, dict(plan("p", "2026-09-20", 6000, "가상상사"), said_at=SAID)])
    assert left_of(known) == [("가상상사", -6000)]


def test_what_is_left_of_a_told_cost_cites_the_money_that_lowered_it() -> None:
    known = books(row("b", "payment", 2000, "2026-09-08", "가상공급", "invoice_settlement"), facts=[told_cost("c", 6000, "가상공급", type="unbilled_cost", said_at=SAID)])
    assert insight_routes.money(known, DAY)["payable"]["told"] == dict(amount=4000, ids=["c", "b"])


def test_a_receipt_that_settled_an_opening_belongs_to_that_customer() -> None:
    who = {"a": dict(party="소나무설비", party_id="1", person="김하늘"), "b": dict(party="소나무상사", party_id="2", person="김하늘"), "r": dict(names=["김하늘"])}
    known = books(row("a", "sale", 20_000, "2026-09-01", "소나무설비"), row("b", "sale", 15_000, "2026-09-01", "소나무상사"), row("r", "receipt", 10_000, "2026-09-10", "김하늘", "invoice_settlement"),
                  who=who, facts=[opening("o", "receivable", "2026-01-01", 10_000, "소나무설비")])
    assert answer("소나무설비 입금 얼마야?", known, DAY)["figures"][0]["amount"] == 10_000


def test_an_approval_keeps_the_issuer_it_names_when_the_bills_arrive() -> None:
    shop = dict(memberStoreRegNumber="1", cardNumber="4000*****7890")
    uses = [dict(card("a", "2026-03-01", 11_000), **shop, source="approval", approved=11_000, cardCompany="가나카드"), dict(card("x", "2026-03-01", 11_000), **shop, cardCompany="다라카드")]
    known = books(row("b", "payment", 11_000, "2026-04-02", "가나카드", "card_bill"), row("c", "payment", 11_000, "2026-04-03", "다라카드", "card_bill"), cards=uses)
    assert provisional.statement(known, *YEAR)["profit"] == -22_000


@pytest.mark.parametrize("note", ["payroll_expense", "social_insurance_expense"])
def test_wages_cannot_be_told_as_an_invoice(w: World, note: str) -> None:
    for kind in ("accrued_cost", "unbilled_cost"):
        with pytest.raises(DomainError):
            owner_facts.OwnerFacts(w.svc, w.owner, w.company).create(dict(type=kind, note=note, date="2026-09-05", party="가상공급", supply=6000, link=w.tx(kind="invoice", direction="purchase", net=6000, tax=0, gross=6000)["id"]), 0)
    bill = w.tx(kind="invoice", direction="purchase", net=6000, tax=0, gross=6000)
    with pytest.raises(DomainError):
        owner_facts.OwnerFacts(w.svc, w.owner, w.company).create(dict(type="accrued_cost", note=note, date="2026-09-05", party="가상공급", supply=6000, link=bill["id"]), 0)


def test_a_transaction_number_that_may_be_a_card_number_is_refused() -> None:
    with pytest.raises(ValueError, match="card number"):
        unique_transactions([dict(transactionId="4000001234567890", transactionAt="2026-09-01T10:00:00")])


@pytest.mark.parametrize("said,amount", [("지난달까지", 90_000), ("올해 2분기까지", 70_000), ("지난 분기까지", 70_000), ("1분기부터 2분기까지", 70_000), ("지난달부터", 60_000), ("지난달", 20_000), ("2분기", 0)])
def test_until_means_from_the_first_of_january(said: str, amount: int) -> None:
    known = books(row("a", "sale", 70_000, "2026-02-02"), row("b", "sale", 20_000, "2026-08-03"), row("c", "sale", 40_000, "2026-09-10"))
    assert answer(f"{said} 매출 얼마야?", known, DAY)["figures"][0]["amount"] == amount


@pytest.mark.parametrize("question", ["9월 10일 11일 매출 얼마야?", "9월 10일과 11일 매출 얼마야?", "이번 분기 지난 분기 매출 얼마야?", "2025년도 9월 2026년도 9월 매출 얼마야?"])
def test_two_days_or_relative_quarters_get_no_single_figure(question: str) -> None:
    assert answer(question, books(row("l", "sale", 90_000, "2025-02-01"), row("s", "sale", 10_000, "2026-09-10")), DAY)["figures"] == []


@pytest.mark.parametrize("paid,left", [(0, [-6000, -6000]), (1, [-6000]), (2, [])])
def test_two_instalments_of_one_invoice_are_two_and_not_three(paid: int, left: list) -> None:
    plans = [dict(plan(k, day, 6000, "가상공급"), link="i", said_at=SAID) for k, day in (("p", "2026-09-18"), ("q", "2026-09-22"))]
    known = books(row("i", "purchase", 12_000, "2026-09-01", "가상공급"), *(row(f"b{n}", "payment", 6000, f"2026-09-1{n + 8}", "가상공급", "invoice_settlement") for n in range(paid)), facts=[CASH, *plans])
    assert [x[1] for x in left_of(known)] == left


@pytest.mark.parametrize("again,owed", [(False, -2000), (True, 4000)])
def test_a_cancelled_invoice_ends_its_plan_and_an_equal_new_one_takes_it(again: bool, owed: int) -> None:
    rows = [row("i", "purchase", 6000, "2026-09-01", "가상공급"), row("b", "payment", 2000, "2026-09-08", "가상공급", "invoice_settlement"), row("x", "purchase", -6000, "2026-09-11", "가상공급")]
    rows += [row("n", "purchase", 6000, "2026-09-12", "가상공급")] * again
    known = books(*rows, facts=[CASH, dict(plan("p", "2026-09-21", 6000, "가상공급"), link="i", said_at="2026-09-04T00:00:00+00:00")])
    assert (insight_routes.money(known, DAY)["payable"]["total"], left_of(known)) == (owed, [("가상공급", -4000)] if again else [])


def test_money_returned_for_a_cancelled_sale_is_no_cost() -> None:
    rows = [row("s", "sale", 5000, "2026-08-01", "가상고객"), row("r", "receipt", 5000, "2026-08-10", "가상고객", "invoice_settlement"), row("x", "sale", -5000, "2026-09-01", "가상고객"), row("b", "payment", 5000, "2026-09-03", "가상고객", "invoice_settlement")]
    result = provisional.statement(books(*rows), *YEAR)
    assert (insight_routes.money(books(*rows), DAY)["receivable"]["total"], result["profit"], result["balance_check"]["difference"]) == (0, 0, 0)


@pytest.mark.parametrize("pairing", [dict(state="SETTLED", settled_by="p"), dict(link="p"), {}])
@pytest.mark.parametrize("again", [False, True])
def test_equipment_costs_its_share_however_its_price_was_told(pairing: dict, again: bool) -> None:
    who = "가상공급"
    fact = told_cost("c", 120_000, who, type="unbilled_cost", date="2026-02-28", said_at="2026-02-20T00:00:00+00:00", **pairing)
    rows = [row("p", "purchase", 120_000, "2026-03-01", who, created_at="2026-03-01T00:00:00+00:00"), row("x", "purchase", -120_000, "2026-08-01", who)] + [row("n", "purchase", 120_000, "2026-08-02", who)] * again
    assert provisional.statement(books(*rows, facts=[ASSET, fact]), *YEAR)["profit"] == -18_000


@pytest.mark.parametrize("name,use,national,local", [("합성세무 법인세 신고 대행료", None, True, True), ("국세청 법인세", "invoice_settlement", True, True), ("국세청 법인세", "other_tax", False, True), ("법인세", None, False, True), ("법인지방소득세", "other_tax", True, False)])
def test_only_the_very_tax_pays_a_corporate_tax(name: str, use: str | None, national: bool, local: bool) -> None:
    sale = row("s", "sale", 1_000_000, "2026-02-01")
    size = {t["label"]: t["amount"] for t in tax_schedule(books(sale), date(2027, 3, 26))}
    paid = row("b", "payment", size["법인지방소득세" if "지방" in name else "법인세"], "2027-03-20", name, use)
    labels = {t["label"] for t in tax_schedule(books(sale, paid), date(2027, 3, 26))}
    assert (("법인세" in labels), ("법인지방소득세" in labels)) == (national, local)


def test_a_part_of_one_tax_never_pays_the_other_of_its_size() -> None:
    sale = row("s", "sale", 1_000_000, "2026-02-01")
    size = {t["label"]: t["amount"] for t in tax_schedule(books(sale), date(2027, 3, 26))}
    left = {t["label"]: t["amount"] for t in tax_schedule(books(sale, row("b", "payment", size["법인지방소득세"], "2027-03-20", "국세청 법인세", "other_tax")), date(2027, 3, 26))}
    assert left == {"법인세": size["법인세"] - size["법인지방소득세"], "법인지방소득세": size["법인지방소득세"]}


@pytest.mark.parametrize("name,value", [("법인세", "other_tax"), ("법인지방소득세", "other_tax"), ("법인세 신고대행", "unknown")])
def test_a_printed_corporate_tax_is_labelled_and_work_for_it_is_not(name: str, value: str) -> None:
    assert labels._one(dict(id="b", direction="payment", counterparty=name, gross=9000), [], [])["value"] == value


@pytest.mark.parametrize("amount,left", [(3000, [("가상상사", -3000)]), (6000, [])])
def test_money_to_a_known_short_name_pays_no_longer_one(amount: int, left: list) -> None:
    for short in ("가상상사", "가나다"):  # The bank's three letters alone would find nobody on the other side.
        known = books(row("s", "sale", 8000, "2026-08-01", short), row("i", "purchase", 6000, "2026-09-10", short + "서울"), row("b", "payment", amount, "2026-09-16", short, "invoice_settlement"),
                      facts=[CASH, dict(plan("p", "2026-09-20", 6000, short), said_at=SAID)])
        assert (insight_routes.money(known, DAY)["payable"]["total"], left_of(known)) == (6000, [(short, x[1]) for x in left])


def test_a_planned_tax_leaves_an_open_bill_of_its_amount() -> None:
    known = books(row("i", "purchase", 6000, "2026-09-02", "가상공급", created_at="2026-09-02T00:00:00+00:00"), facts=[CASH, dict(plan("p", "2026-09-25", 6000, "부가세"), said_at=SAID)])
    assert sorted(i["party"] for i in cash_forecast.forecast(known, None, DAY, 60)["items"]) == ["가상공급", "부가세"]


def test_transfer_fees_count_wherever_they_were_taken() -> None:
    known = books(row("b", "payment", 6500, "2026-09-18", "가상공급", "invoice_settlement", bank_fee=500), row("f", "payment", 500, "2026-09-19", "이체수수료", "bank_fee"))
    assert answer("이번 달 송금 수수료 얼마야?", known, DAY)["figures"][0]["amount"] == 1000


def test_a_transfer_with_its_fee_inside_does_not_finish_a_plan() -> None:
    known = books(row("b", "payment", 6000, "2026-09-20", "가상공급", "invoice_settlement", bank_fee=500), facts=[CASH, dict(plan("p", "2026-09-20", 6000, "가상공급"), said_at=SAID)])
    assert left_of(known) == [("가상공급", -500)]


def test_a_debt_of_zero_and_a_paid_tax_plan_keep_their_proof() -> None:
    known = books(row("i", "purchase", 6000, "2026-09-01", "가상공급"), row("b", "payment", 6000, "2026-09-04", "가상공급", "invoice_settlement"))
    assert set(insight_routes.money(known, DAY)["payable"]["ids"]) == {"i", "b"}
    paid = books(row("b", "payment", 6000, "2026-09-18", "세무서", "vat"), facts=[CASH, dict(plan("p", "2026-09-21", 6000, "부가세"), said_at=SAID)])
    assert "p" in answer("돈 모자라는 날 있어?", paid, DAY)["figures"][0]["ids"]


def test_two_issuers_whose_names_overlap_keep_their_own_bills() -> None:
    shop = dict(memberStoreRegNumber="1", cardNumber="4000*****7890")
    uses = [dict(card("a", "2026-03-01", 11_000), **shop, source="approval", approved=11_000, cardCompany="가상카드"), dict(card("x", "2026-03-01", 11_000), **shop, cardCompany="새가상카드")]
    bills = [row("b", "payment", 11_000, "2026-04-02", "가상카드", "card_bill"), row("c", "payment", 11_000, "2026-04-03", "새가상카드", "card_bill")]
    for n in range(3):
        assert provisional.statement(books(*bills[:n], cards=uses), *YEAR)["profit"] == -22_000, n


@pytest.mark.parametrize("use,cost", [("invoice_settlement", 0), ("own_transfer", -5000), ("private", -5000)])
def test_only_money_for_goods_can_be_returned_to_a_customer(use: str, cost: int) -> None:
    known = books(row("r", "receipt", 5000, "2025-12-10", "가상고객", use), row("x", "sale", -5000, "2026-09-01", "가상고객"), row("b", "payment", 5000, "2026-09-03", "가상고객", "invoice_settlement"))
    result = provisional.statement(known, date(2026, 9, 1), date(2026, 9, 30), DAY)
    assert result["profit"] == -5000 + cost and ("r" in result["ids"]) is (cost == 0)


@pytest.mark.parametrize("said,amount", [("작년 1분기부터 4분기까지", 90_000), ("2025년 2분기부터 3분기까지", 0), ("1분기부터 2분기까지", 70_000)])
def test_the_year_said_once_holds_for_the_whole_range(said: str, amount: int) -> None:
    known = books(row("l", "sale", 90_000, "2025-02-01"), row("a", "sale", 70_000, "2026-02-02"))
    assert answer(f"{said} 매출 얼마야?", known, DAY)["figures"][0]["amount"] == amount


@pytest.mark.parametrize("question", ["어제 오늘 매출 얼마야?", "1분기 5월 매출 얼마야?", "1분기 상반기 매출 얼마야?"])
def test_periods_of_different_kinds_get_no_single_figure(question: str) -> None:
    assert answer(question, books(row("a", "sale", 70_000, "2026-02-02")), DAY)["figures"] == []


def test_a_range_of_quarters_names_the_tax_of_each() -> None:
    known = books(row("a", "sale", 70_000, "2026-02-02", tax=7000), row("b", "sale", 20_000, "2026-05-02", tax=2000))
    assert [f["amount"] for f in answer("1분기부터 2분기까지 부가세 얼마야?", known, DAY)["figures"]] == [7000, 2000]


@pytest.mark.parametrize("at,left", [("2026-09-03T14:00:00", [("가상공급", -6000)]), ("2026-09-03T17:00:00", [])])
def test_a_deposit_sent_before_the_rest_was_planned_is_no_part_of_it(at: str, left: list) -> None:
    known = books(row("i", "purchase", 12_000, "2026-09-01", "가상공급"), row("b", "payment", 6000, "2026-09-03", "가상공급", "invoice_settlement"), who={"b": dict(names=["가상공급"], at=at, balance=9000)},
                  facts=[dict(plan("p", "2026-09-21", 6000, "가상공급"), link="i", said_at="2026-09-03T07:00:00+00:00")])
    assert left_of(known) == left


def test_a_refund_before_the_cancellation_is_no_cost() -> None:
    known = books(row("s", "sale", 10_000, "2026-09-01", "가상고객"), row("r", "receipt", 10_000, "2026-09-03", "가상고객", "invoice_settlement"),
                  row("b", "payment", 10_000, "2026-09-07", "가상고객", "invoice_settlement"), row("x", "sale", -10_000, "2026-09-08", "가상고객"))
    assert (insight_routes.money(known, DAY)["receivable"]["total"], provisional.statement(known, *YEAR)["profit"]) == (0, 0)


def test_a_credit_that_went_back_is_not_spent_on_later_purchases() -> None:
    rows = [row("s", "sale", 11_000, "2026-08-01", "가상고객"), row("r", "receipt", 11_000, "2026-08-05", "가상고객", "invoice_settlement"), row("x", "sale", -11_000, "2026-08-10", "가상고객"),
            row("b", "payment", 11_000, "2026-08-12", "가상고객", "invoice_settlement"), row("i", "purchase", 9000, "2026-08-13", "가상고객"), row("c", "payment", 3000, "2026-08-14", "가상고객", "invoice_settlement")]
    page = insight_routes.money(books(*rows), DAY)
    assert (page["receivable"]["total"], page["payable"]["total"]) == (0, 6000)


def test_a_refund_in_parts_brings_nothing_back_in() -> None:
    rows = [row("s", "sale", 11_000, "2026-09-01", "가상고객"), row("r", "receipt", 11_000, "2026-09-03", "가상고객", "invoice_settlement"), row("x", "sale", -11_000, "2026-09-06", "가상고객"), row("b", "payment", 4000, "2026-09-07", "가상고객", "invoice_settlement")]
    known = books(*rows, facts=[CASH])
    assert insight_routes.money(known, DAY)["receivable"]["total"] == -7000 and not [i for i in cash_forecast.forecast(known, None, DAY, 60)["items"] if i["amount"] > 0]


@pytest.mark.parametrize("paid,open_,left,sales", [(False, 6600, None, 6000), (True, -4400, None, 6000)])
def test_a_price_that_fell_lowers_the_debt_the_sales_and_the_tax(paid: bool, open_: int, left: None, sales: int) -> None:
    rows = [row("s", "sale", 10_000, "2026-08-01", "가상고객", tax=1000)] + [row("r", "receipt", 11_000, "2026-08-05", "가상고객", "invoice_settlement")] * paid + [row("s:n", "sale", -4000, "2026-08-10", "가상고객", tax=-400, reduces="s")]
    known, result = books(*rows), provisional.statement(books(*rows), *YEAR)
    assert (insight_routes.money(known, DAY)["receivable"]["total"], result["revenue"], sum(q["due"] for q in result["vat"]["quarters"])) == (open_, sales, 600)


@pytest.mark.parametrize("linked", [False, True])
def test_work_for_a_tax_closes_no_quarter(linked: bool) -> None:
    rows = [row("s", "sale", 100_000, "2026-05-01", tax=10_000), row("i", "purchase", 10_000, "2026-07-10", "합성세무"), row("b", "payment", 10_000, "2026-07-12", "합성세무", "vat")]
    known = books(*rows, links=[dict(id="l", bank_id="b", invoice_id="i", amount=10_000)] if linked else [])
    assert provisional.statement(known, *YEAR)["vat"]["quarters"][1]["due"] == (10_000 if linked else 0)


def test_a_plan_for_a_part_leaves_the_rest_of_the_invoice() -> None:
    known = books(row("i", "purchase", 12_000, "2026-09-01", "가상공급"), facts=[CASH, dict(plan("p", "2026-09-21", 5000, "가상공급"), link="i", said_at=SAID)])
    assert sorted((i["basis"], i["amount"]) for i in cash_forecast.forecast(known, None, DAY, 60)["items"]) == [("invoice", -7000), ("owner", -5000)]


@pytest.mark.parametrize("last,left", [(0, [-4000, -6000]), (4000, [-6000]), (10_000, [])])
def test_instalments_move_to_the_invoice_issued_again(last: int, left: list) -> None:
    who, said = "가상공급", "2026-09-02T00:00:00+00:00"
    rows = [row("i", "purchase", 12_000, "2026-09-01", who), row("b", "payment", 2000, "2026-09-08", who, "invoice_settlement"), row("x", "purchase", -12_000, "2026-09-11", who), row("n", "purchase", 12_000, "2026-09-12", who)]
    rows += [row("c", "payment", last, "2026-09-14", who, "invoice_settlement")] * bool(last)
    plans = [dict(plan(k, day, 6000, who), link="i", said_at=said) for k, day in (("p", "2026-09-21"), ("q", "2026-09-22"))]
    assert [x[1] for x in left_of(books(*rows, facts=[CASH, *plans]))] == left


def test_a_later_cost_of_the_price_of_old_equipment_is_a_cost() -> None:
    who = "가상공급"
    rows = [row("p", "purchase", 120_000, "2026-03-01", who, created_at="2026-03-01T00:00:00+00:00"), row("x", "purchase", -120_000, "2026-08-01", who), row("n", "purchase", 120_000, "2026-08-02", who, created_at="2026-08-02T00:00:00+00:00")]
    known = books(*rows, facts=[ASSET, told_cost("c", 120_000, who, date="2026-09-05", said_at="2026-09-05T00:00:00+00:00")])
    assert provisional.statement(known, *YEAR)["profit"] == -138_000


def test_a_transfer_fee_pays_no_tax() -> None:
    known = books(row("b", "payment", 4500, "2026-09-18", "세무서", "vat", bank_fee=500), facts=[CASH, dict(plan("p", "2026-09-21", 9000, "부가세"), said_at=SAID)])
    assert left_of(known) == [("부가세", -5000)]


@pytest.mark.parametrize("a,b,same", [("KB국민카드", "국민카드", True), ("BC카드", "비씨카드(주)", True), ("KB카드", "BC카드", False), ("새가상카드", "가상카드", False), ("가상카드 9월 결제", "가상카드", True), ("신용카드가상카드", "가상카드", True)])
def test_an_issuer_is_one_name(a: str, b: str, same: bool) -> None:
    assert card_uses.same_issuer(a, b) is card_uses.same_issuer(b, a) is same


def test_a_refund_is_one_although_the_customer_owes_for_other_work() -> None:
    rows = [row("o", "sale", 20_000, "2026-07-01", "가상고객"), row("s", "sale", 5000, "2026-09-01", "가상고객"), row("r", "receipt", 5000, "2026-09-03", "가상고객", "invoice_settlement"),
            row("x", "sale", -5000, "2026-09-08", "가상고객"), row("b", "payment", 5000, "2026-09-10", "가상고객", "invoice_settlement")]
    assert (insight_routes.money(books(*rows), DAY)["receivable"]["total"], provisional.statement(books(*rows), *YEAR)["profit"]) == (20_000, 20_000)


def test_money_paid_long_before_a_credit_is_no_refund() -> None:
    rows = [row("s", "sale", 50_000, "2026-03-01", "가상상사"), row("r", "receipt", 50_000, "2026-03-05", "가상상사", "invoice_settlement"), row("b", "payment", 2000, "2026-04-01", "가상상사", "invoice_settlement")]
    before = provisional.statement(books(*rows), *YEAR)["profit"]
    later = [row("s:n", "sale", -25_000, "2026-09-05", "가상상사", reduces="s")]
    assert provisional.statement(books(*rows, *later), *YEAR)["profit"] == before - 25_000 and insight_routes.money(books(*rows, *later), DAY)["receivable"]["total"] == -25_000


@pytest.mark.parametrize("sent,left", [(30_000_000, 0), (30_000_500, 0), (30_000_700, 0), (30_001_500, 1), (29_999_100, 1)])
def test_an_unusual_transfer_fee_still_shows_a_large_plan_was_carried_out(sent: int, left: int) -> None:
    known = books(row("b", "payment", sent, "2026-09-20", "홍길동"), facts=[dict(CASH, supply=50_000_000), dict(plan("p", "2026-09-20", 30_000_000, "합성 장비"), said_at=SAID)])
    assert len(left_of(known)) == left


@pytest.mark.parametrize("told", [False, True])
@pytest.mark.parametrize("billed", [False, True])
def test_an_unusual_fee_is_the_only_extra_cost_of_a_large_purchase(told: bool, billed: bool) -> None:
    who, price = "가상공급", 1_000_000
    rows = [row("b", "payment", price + 900, "2026-09-03", who, "invoice_settlement")] + [row("i", "purchase", price, "2026-09-07", who, created_at="2026-09-07T00:00:00+00:00")] * billed
    facts = [told_cost("c", price, who, type="unbilled_cost", date="2026-09-01", said_at="2026-09-01T00:00:00+00:00")] * told
    known = books(*rows, facts=facts)
    assert provisional.statement(known, *YEAR)["profit"] == -price - 900 and (insight_routes.money(known, DAY)["payable"]["total"] or 0) == 0


@pytest.mark.parametrize("said,amount", [("작년도 1분기부터 3분기까지", 90_000), ("작년의 1분기", 90_000), ("작년도 1월부터 12월까지", 90_000), ("올해 1분기부터 오늘까지", 80_000), ("1분기부터 8월까지", 70_000)])
def test_common_words_around_a_year_keep_it(said: str, amount: int) -> None:
    known = books(row("l", "sale", 90_000, "2025-02-01"), row("a", "sale", 70_000, "2026-02-02"), row("b", "sale", 10_000, "2026-09-02"))
    assert answer(f"{said} 매출 얼마야?", known, DAY)["figures"][0]["amount"] == amount


@pytest.mark.parametrize("question,one", [("지난 분기 9월 매출 얼마야?", False), ("1분기 이번달 매출 얼마야?", False), ("지난주 이번주 매출 얼마야?", False), ("2025년 9월 9일 2026년 9월 11일 매출 얼마야?", False), ("작년 9월 매출 얼마야?", True), ("올해 이번 달 매출 얼마야?", True)])
def test_any_two_periods_side_by_side_are_asked_back(question: str, one: bool) -> None:
    known = books(row("l", "sale", 90_000, "2025-02-01"), row("a", "sale", 70_000, "2026-02-02"))
    assert (len(answer(question, known, DAY)["figures"]) == 1) is one


@pytest.mark.parametrize("name", ["합성세무 부가세 신고 용역비", "부가세 신고 서비스", "세무회계 부가세"])
def test_other_words_for_tax_work_are_no_tax(name: str) -> None:
    assert labels._one(dict(id="b", direction="payment", counterparty=name, gross=10_000), [], [])["value"] != "vat"


def test_an_instalment_is_lowered_only_by_money_after_it_was_told() -> None:
    who = "가상공급"
    known = books(row("i", "purchase", 12_000, "2026-09-01", who), row("b", "payment", 8000, "2026-09-05", who, "invoice_settlement"),
                  facts=[CASH, dict(plan("p", "2026-09-21", 6000, who), link="i", said_at="2026-09-03T00:00:00+00:00"), dict(plan("q", "2026-09-22", 4000, who), link="i", said_at="2026-09-06T00:00:00+00:00")])
    assert left_of(known) == [(who, -4000)]


def test_a_credit_or_a_lower_price_is_no_payment_of_an_instalment() -> None:
    who, said = "가상공급", "2026-09-04T00:00:00+00:00"
    part = dict(plan("p", "2026-09-21", 6000, who), link="i", said_at=said)
    again = [row("i", "purchase", 12_000, "2026-09-01", who), row("b", "payment", 6000, "2026-09-03", who, "invoice_settlement"), row("x", "purchase", -12_000, "2026-09-06", who), row("n", "purchase", 12_000, "2026-09-08", who)]
    less = [row("i", "purchase", 12_000, "2026-09-01", who), row("i:n", "purchase", -4000, "2026-09-06", who, reduces="i")]
    assert [left_of(books(*rows, facts=[CASH, part])) for rows in (again, less)] == [[(who, -6000)]] * 2


def partner(*rows: dict) -> tuple[int, int, int]:
    known = books(*rows)
    page = insight_routes.money(known, DAY)
    return page["receivable"]["total"] or 0, page["payable"]["total"] or 0, provisional.statement(known, *YEAR)["profit"]


def test_money_to_and_from_a_company_that_buys_and_sells() -> None:
    who, goods = "가상상사", "invoice_settlement"
    bought = [row("i", "purchase", 11_000, "2026-08-01", who), row("p", "payment", 11_000, "2026-08-03", who, goods), row("x", "purchase", -11_000, "2026-08-06", who), row("r", "receipt", 11_000, "2026-08-07", who, goods)]
    assert partner(*bought, row("s", "sale", 22_000, "2026-08-12", who)) == (22_000, 0, 22_000)
    sold = [row("s", "sale", 11_000, "2026-03-01", who), row("p", "receipt", 11_000, "2026-03-03", who, goods), row("x", "sale", -11_000, "2026-03-06", who), row("r", "payment", 11_000, "2026-03-07", who, goods)]
    assert partner(*sold, row("i", "purchase", 11_000, "2026-09-10", who)) == (0, 11_000, -11_000)
    again = [*sold[:3], row("n", "sale", 11_000, "2026-03-07", who), row("i", "purchase", 9000, "2026-03-08", who), row("a", "payment", 3000, "2026-03-09", who, goods), row("b", "payment", 6000, "2026-03-10", who, goods)]
    assert partner(*again) == (0, 0, 2000)


def test_a_tax_paid_is_without_fees_and_without_allocated_money() -> None:
    known = books(row("i", "purchase", 9000, "2026-09-01", "합성세무"), row("a", "payment", 9000, "2026-09-05", "합성세무", "vat"), row("b", "payment", 10_500, "2026-09-10", "세무서", "vat", bank_fee=500),
                  links=[dict(id="l", bank_id="a", invoice_id="i", amount=9000)])
    assert answer("이번 달 부가세 얼마나 냈어?", known, DAY)["figures"][0]["amount"] == 10_000


def test_a_lower_price_of_equipment_is_no_income() -> None:
    rows = [row("p", "purchase", 120_000, "2026-03-01", "가상공급"), row("p:n", "purchase", -40_000, "2026-08-01", "가상공급", reduces="p")]
    result = provisional.statement(books(*rows, facts=[ASSET]), *YEAR)
    assert (result["profit"], result["balance_check"]["difference"]) == (-18_000, 0)


def test_one_issuer_has_one_spelling() -> None:
    uses = card_uses.one_spelling([dict(card("a", "2026-03-01", 11_000), cardCompany="국민카드"), dict(card("b", "2026-03-03", 22_000), cardCompany="KB국민카드"), dict(card("c", "2026-03-03", 1), cardCompany="새국민카드")])
    assert len({u["cardCompany"] for u in uses[:2]}) == 1 and uses[2]["cardCompany"] == "새국민카드"
    assert not card_uses.same_issuer("가상카드", "새가상카드 4월 결제") and card_uses.same_issuer("가상카드", "자동이체 가상카드 4월 결제")


def test_the_page_tells_a_lower_price_from_a_payment_and_an_open_credit_cites_what_went_back() -> None:
    known = books(row("i", "purchase", 12_000, "2026-09-01", "가상공급"), row("i:n", "purchase", -4000, "2026-09-06", "가상공급", reduces="i"), row("s", "sale", 11_000, "2026-09-01", "가상고객"),
                  row("r", "receipt", 11_000, "2026-09-03", "가상고객", "invoice_settlement"), row("x", "sale", -11_000, "2026-09-06", "가상고객"), row("b", "payment", 4000, "2026-09-07", "가상고객", "invoice_settlement"))
    page = insight_routes.money(known, DAY)
    assert [p["how"] for p in page["payable"]["parties"][0]["invoices"][0]["payments"]] == ["reduction"]
    assert page["receivable"]["total"] == -7000 and set(page["receivable"]["ids"]) == {"s", "r", "x", "b"}


SLIP = dict(memberStoreName="가상문구", memberStoreRegNumber="1", supplyAmount=10_000, taxAmount=1000, deductionStatus="DEDUCTIBLE")


@pytest.mark.parametrize("by,day,once", [("slip", "2026-03-02", True), ("slip", "2026-03-10", True), ("debit", "2026-03-10", True), ("slip", "2026-04-10", True), ("slip", "2026-05-20", False), ("debit", "2026-03-03", True), ("both", "2026-03-02", True)])
def test_a_purchase_with_an_invoice_and_a_card_is_one(by: str, day: str, once: bool) -> None:
    bill = row("i", "purchase", 10_000, "2026-03-02", "가상문구", tax=1000)
    debit = [row("d", "payment", 11_000, day, "가상문구", "debit_card")] * (by != "slip")
    known = provisional.with_cards(books(bill, *debit, cards=[dict(card("u", day, 11_000), **SLIP)] * (by != "debit"), who={"i": dict(party="가상문구", party_id="1")} | ({"d": dict(names=["가상문구"], transfer="체크카드")} if debit else {})))
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], insight_routes.money(known, DAY)["payable"]["total"], result["balance_check"]["difference"]) == ((-10_000, 0, 0) if once else (-20_000, 11_000, 0))
    assert sum(q["input"] + q["card_input"] for q in result["vat"]["quarters"]) == (1000 if once else 2000)


@pytest.mark.parametrize("bill,cash,side", [("purchase", "payment", "payable"), ("sale", "receipt", "receivable")])
@pytest.mark.parametrize("day", ["2026-04-02", "2026-04-20", "2026-08-01"])
def test_a_deposit_pays_the_only_invoice_of_its_amount_however_late(bill: str, cash: str, side: str, day: str) -> None:
    known = books(row("b", cash, 110_000, "2026-03-01", "가상상사", "invoice_settlement"), row("i", bill, 100_000, day, "가상상사", tax=10_000))
    assert (insight_routes.money(known, DAY)[side]["total"], provisional.statement(known, *YEAR)["profit"]) == (0, 100_000 if bill == "sale" else -100_000)


def test_a_monthly_fee_is_never_paid_by_an_old_transfer_nor_counted_again() -> None:
    fee = lambda n: row(f"i{n}", "purchase", 5000, f"2026-0{n}-10", "가상상사")
    sent = lambda n: row(f"b{n}", "payment", 5000, f"2026-03-0{n}", "가상상사", "invoice_settlement")
    for rows, owed, profit in (([sent(1), fee(6), fee(7)], 10_000, -10_000), ([sent(1), sent(2), fee(6)], 5000, -10_000), ([sent(1), sent(2), fee(6), fee(7)], 10_000, -10_000)):
        known, result = books(*rows), provisional.statement(books(*rows), *YEAR)
        assert (insight_routes.money(known, DAY)["payable"]["total"], result["profit"], result["balance_check"]["difference"]) == (owed, profit, 0)
        assert any(q["amount"] == 5000 for q in result["open_questions"])


@pytest.mark.parametrize("day", ["2026-03-05", "2026-03-09", "2026-03-25"])
def test_a_transfer_keeps_its_invoice_from_a_card(day: str) -> None:
    bill, wire = row("i", "purchase", 10_000, "2026-03-02", "가상문구", tax=1000), row("w", "payment", 11_000, "2026-03-05", "가상문구", "invoice_settlement")
    known = provisional.with_cards(books(bill, wire, cards=[dict(card("u", day, 11_000), **SLIP)], who={"i": dict(party="가상문구", party_id="1")}))
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], insight_routes.money(known, DAY)["payable"]["total"], result["open_questions"]) == (-20_000, 0, [])


@pytest.mark.parametrize("as_of", [date(2026, 11, 25), date(2026, 12, 15), date(2027, 2, 20)])
def test_vat_comes_back_until_the_money_does(as_of: date) -> None:
    rows = [row("s", "sale", 100_000, "2026-07-10", "가상고객", tax=10_000), row("p", "purchase", 200_000, "2026-07-12", "가상공급", tax=20_000)]
    assert insight_routes.money(books(*rows), as_of)["vat"]["due"] == -10_000
    known = books(*rows, row("r", "receipt", 10_000, "2026-11-20", "세무서", "tax_refund"))
    assert insight_routes.money(known, as_of)["vat"]["due"] == 0 and answer("작년 3분기 부가세 얼마야?" if as_of.year == 2027 else "3분기 부가세 얼마야?", known, as_of)["figures"][0]["amount"] == 0


def test_the_page_shows_vat_that_comes_back() -> None:
    known = books(row("s", "sale", 100_000, "2026-07-10", "가상고객", tax=10_000), row("p", "purchase", 200_000, "2026-07-12", "가상공급", tax=20_000))
    assert insight_routes.money(known, DAY)["vat"]["due"] == answer("3분기 부가세 얼마야?", known, DAY)["figures"][0]["amount"] * -1 == -10_000


@pytest.mark.parametrize("other,cost", [("500034******8890", 33_000), ("4000-****-****-7890", 11_000)])
def test_cards_that_only_end_alike_are_two(other: str, cost: int) -> None:
    first = dict(card("a", "2026-03-02", 11_000), memberStoreName="가상문구", cardNumber="400012******7890")
    second = dict(card("b", "2026-03-05", 22_000), memberStoreName="가상서점", cardNumber=other)
    known = books(row("d", "payment", 11_000, "2026-03-02", "가상문구", "debit_card"), row("z", "receipt", 1, "2026-09-01", "예금이자", "interest_income"), cards=[first, second])
    assert -sum(l["amount"] for l in provisional.statement(known, *YEAR)["lines"] if l["code"] != "interest_income") in (cost, -cost)


def test_a_fact_withdrawn_after_midnight_still_stood_the_day_before() -> None:
    known = books(row("s", "sale", 1000, "2026-08-01"), facts=[dict(CASH, state="WITHDRAWN", updated_at="2026-08-31T16:00:00+00:00")])
    held = lambda day: len(cash_forecast._snapshot(known, day, replay=True)["facts"])
    assert (held(date(2026, 8, 31)), held(date(2026, 9, 1))) == (1, 0)


def test_the_page_names_uploaded_rows_it_does_not_count() -> None:
    known = books(row("s", "sale", 1000, "2026-08-01"))
    before, after = (insight_routes.money(dict(known, uploaded=u), DAY)["year"] for u in ({}, {"card_transactions": 37, "opening_balance": 1}))
    assert after["profit"] == before["profit"] and [a for a in after["assumptions"] if a not in before["assumptions"] and "37" in a]


def test_stray_invoices_before_the_opening_bring_no_vat_back() -> None:
    known = books(row("p", "purchase", 100_000, "2025-11-04", "가상공급", tax=10_000), row("s", "sale", 100_000, "2026-08-10", "가상고객", tax=10_000), facts=[CASH])
    page = insight_routes.money(known, DAY)["vat"]
    assert (page["due"], page["later"]) == (10_000, []) and CASH["date"] > "2025-12-31"


def test_a_transfer_and_a_card_pay_one_invoice_each() -> None:
    bills = [row("i", "purchase", 10_000, "2026-03-02", "가상문구", tax=1000), row("j", "purchase", 10_000, "2026-04-02", "가상문구", tax=1000)]
    known = provisional.with_cards(books(*bills, row("w", "payment", 11_000, "2026-03-04", "가상문구", "invoice_settlement"), cards=[dict(card("u", "2026-04-03", 11_000), **SLIP)],
                                         who={k: dict(party="가상문구", party_id="1") for k in "ij"}))
    result = provisional.statement(known, *YEAR)
    assert (result["profit"], insight_routes.money(known, DAY)["payable"]["total"], result["open_questions"]) == (-20_000, 0, [])


@pytest.mark.parametrize("paid,left", [(1, 99_999), (50_000, 50_000), (99_900, 100), (99_995, 0), (100_000, 0), (120_000, 0)])
def test_a_small_vat_payment_leaves_the_rest(paid: int, left: int) -> None:
    known = books(row("s", "sale", 1_000_000, "2026-03-01", tax=100_000), row("v", "payment", paid, "2026-04-25", "세무서", "vat"))
    result = provisional.statement(known, *YEAR)
    assert insight_routes.money(known, DAY)["vat"]["due"] == answer("1분기 부가세 얼마야?", known, DAY)["figures"][0]["amount"] == left
    assert (result["profit"], result["balance_check"]["difference"]) == (1_000_000, 0)


@pytest.mark.parametrize("paid,left", [(2000, [1000, 0]), (3000, [0, 0]), (2600, [400, 0]), (500, [1000, 1500]), (1, [1000, 1999])])
def test_a_payment_closes_the_first_quarter_only_if_it_covers_both(paid: int, left: list) -> None:
    known = books(row("a", "sale", 10_000, "2026-02-01", tax=1000), row("b", "sale", 20_000, "2026-05-01", tax=2000), row("v", "payment", paid, "2026-07-25", "세무서", "vat"))
    result = provisional.statement(known, *YEAR)
    assert [q["due"] for q in result["vat"]["quarters"][:2]] == left and result["balance_check"]["difference"] == 0


def test_card_tax_explains_a_half_year_paid_at_once() -> None:
    uses = [card("u", "2026-02-10", 2200) | dict(supplyAmount=2000, taxAmount=200, deductionStatus="DEDUCTIBLE")]
    rows = [row("a", "sale", 10_000, "2026-02-01", tax=1000), row("b", "sale", 20_000, "2026-05-01", tax=2000)]
    due = lambda paid: [q["due"] for q in provisional.statement(books(*rows, row("v", "payment", paid, "2026-07-25", "세무서", "vat"), cards=uses), *YEAR)["vat"]["quarters"][:2]]
    assert (due(2800), due(2000), due(2700)) == ([0, 0], [800, 0], [100, 0])


def vat_of(first: int, second: int, *money: tuple[str, int], cards: int = 0, half: int = 0, as_of: date = DAY) -> list[int]:
    """What is left of the two quarters of a half-year after payments (above zero) and refunds (below)."""
    days = [("2026-02-10", "2026-05-10"), ("2026-08-10", "2026-11-10")][half]
    rows = [row(f"t{n}", "sale" if tax > 0 else "purchase", abs(tax) * 10, day, f"가상{n}", tax=abs(tax)) for n, (tax, day) in enumerate(zip((first, second), days)) if tax]
    rows += [row(f"m{n}", "payment" if amount > 0 else "receipt", abs(amount), day, "세무서", "vat" if amount > 0 else "tax_refund") for n, (day, amount) in enumerate(money)]
    uses = [dict(card("u", days[0], cards * 11), supplyAmount=cards * 10, taxAmount=cards, deductionStatus="DEDUCTIBLE")] if cards else []
    result = provisional.statement(books(*rows, cards=uses), *YEAR, max(as_of, YEAR[1]) if half else as_of)
    assert result["balance_check"]["difference"] in (0, None)
    return [q["due"] for q in result["vat"]["quarters"][2 * half:2 * half + 2]]


@pytest.mark.parametrize("first,second,money,cards,left", [
    (-50_000, 200_000, [("2026-07-25", 150_000)], 0, [0, 0]), (0, 200_000, [("2026-07-25", 150_000)], 50_000, [0, 0]),
    (1_000_000, 1_000_000, [("2026-04-25", 600_000)], 0, [400_000, 1_000_000]), (1_000_000, 1_000_000, [("2026-04-25", 600_000), ("2026-07-25", 1_400_000)], 0, [0, 0]),
    (1_000_000, 1_000_000, [("2026-04-25", 1_400_000)], 0, [0, 600_000]), (1_000_000, 1_000_000, [("2026-04-25", 1_400_000), ("2026-07-25", 600_000)], 0, [0, 0]),
    (1_000_000, 1_000_000, [("2026-04-25", 600_000), ("2026-07-25", 1_000_000)], 0, [400_000, 0]),
    (-50_000, -30_000, [], 0, [-50_000, -30_000]), (-50_000, -30_000, [("2026-08-20", -80_000)], 0, [0, 0]), (-50_000, -30_000, [("2026-08-20", -50_000)], 0, [0, -30_000]),
    (-300_000, 100_000, [("2026-08-20", -200_000)], 0, [0, 0]), (-300_000, 100_000, [("2026-08-20", -150_000)], 0, [-50_000, 0]),
    (100_000, -300_000, [("2026-08-20", -200_000)], 0, [0, 0]), (-300_000, 100_000, [("2026-05-20", -300_000), ("2026-07-25", 100_000)], 0, [0, 0]),
    (100_000, -30_000, [("2026-04-25", 120_000)], 0, [0, -50_000]), (100_000, -30_000, [("2026-04-25", 120_000), ("2026-08-20", -50_000)], 0, [0, 0]),
    (100_000, 0, [("2026-04-25", 100_000), ("2026-08-20", -57_000)], 0, [0, 0]), (0, 200_000, [("2026-07-25", 1_000_000), ("2026-08-20", -57_000)], 0, [0, 0]),
    (0, 300_000, [("2026-04-25", 600_000), ("2026-08-20", -300_000)], 0, [0, 0]),
    (0, 300_000, [("2026-04-25", 200_000)], 0, [0, 100_000]), (-100_000, 300_000, [("2026-04-25", 200_000)], 0, [0, 0]), (0, 300_000, [("2026-04-25", 600_000)], 0, [0, 0]),
    (1_000_000, 1_000_000, [("2026-04-25", 1_000_000)], 100_000, [0, 900_000]), (1_000_000, 1_000_000, [("2026-04-25", 1_200_000)], 100_000, [0, 700_000]),
    (1_000_000, 1_000_000, [("2026-04-25", 950_000)], 100_000, [0, 950_000]), (1_000_000, 1_000_000, [("2026-04-25", 999_000)], 100_000, [0, 901_000]), (50_000, 500_000, [("2026-04-25", 10_000)], 100_000, [0, 440_000]),
    (1_000_000, 1_000_000, [("2026-04-25", 1_200_000), ("2026-05-20", -50_000)], 0, [0, 800_000]),
    (-100_000, 300_000, [], 0, [0, 200_000]), (50_000, 500_000, [], 100_000, [0, 450_000]), (-300_000, 100_000, [], 0, [-200_000, 0])])
def test_a_half_year_is_settled_as_one(first: int, second: int, money: list, cards: int, left: list) -> None:
    assert vat_of(first, second, *money, cards=cards) == left


def test_the_second_half_is_settled_in_january() -> None:
    assert vat_of(1_000_000, 1_000_000, ("2026-10-26", 600_000), ("2027-01-25", 1_400_000), half=1, as_of=date(2027, 2, 10)) == [0, 0]


SHOP_SEEN = dict(party="가상문구", party_id="1", person="김대표")


def one_shop(*rows: dict, slips: list, bills: tuple = ("2026-03-02",), links: list = (), who: dict = {}) -> tuple[int, int, list[int]]:
    """Profit, debts and what the page asks for a shop that is paid by card and by transfer."""
    issued = [row(f"i{n}", "purchase", 10_000, day, "가상문구", tax=1000) for n, day in enumerate(bills)]
    known = provisional.with_cards(books(*issued, *rows, cards=[dict(card(k, day, 11_000), **SLIP) | more for k, day, more in slips], links=links, who={i["id"]: SHOP_SEEN for i in issued} | who))
    result = provisional.statement(known, *YEAR)
    assert result["balance_check"]["difference"] == 0
    return result["profit"], insight_routes.money(known, DAY)["payable"]["total"], [q["amount"] for q in result["open_questions"]]


def wired(ident: str, day: str, amount: int = 11_000, to: str = "가상문구", use: str = "invoice_settlement") -> dict:
    return row(ident, "payment", amount, day, to, use)


@pytest.mark.parametrize("money", [[wired("w", "2026-05-01")], [wired("w", "2026-03-05", to="김대표")], [wired("w", "2026-03-06", 5000), wired("x", "2026-03-10", 6000)]])
def test_a_card_never_takes_an_invoice_the_bank_paid(money: list) -> None:
    assert one_shop(*money, slips=[("u", "2026-03-05", {})]) == (-20_000, 0, [])


def test_one_transfer_for_two_invoices_leaves_none_to_a_card() -> None:
    assert one_shop(wired("w", "2026-03-20", 22_000), slips=[("u", "2026-03-05", {})], bills=("2026-03-02", "2026-03-10")) == (-30_000, 0, [])


def test_an_allocation_by_a_person_leaves_the_other_invoice_to_the_card() -> None:
    link = [dict(id="l", bank_id="w", invoice_id="i0", amount=11_000)]
    assert one_shop(wired("w", "2026-03-18"), slips=[("u", "2026-03-20", {})], bills=("2026-03-02", "2026-03-20"), links=link) == (-20_000, 0, [])


def test_money_of_unknown_use_holds_no_invoice_back_from_a_card() -> None:
    assert one_shop(wired("w", "2026-03-04", use="unknown"), slips=[("u", "2026-03-05", {})]) == (-21_000, 0, [11_000])


def test_one_purchase_pays_one_invoice_however_often_it_is_recorded() -> None:
    twice = [("a", "2026-03-02", dict(source="approval", approved=11_000)), ("h", "2026-03-02", {})]
    assert one_shop(slips=twice, bills=("2026-03-02", "2026-04-02"))[:2] == (-20_000, 11_000)
    debit = lambda name: row("d", "payment", 11_000, "2026-03-10", name, "debit_card")
    paid = dict(d=dict(names=["가상문구"], transfer="체크카드"))
    assert one_shop(debit("가상문구"), slips=[("u", "2026-03-07", {})], bills=("2026-03-01", "2026-03-12"), who=paid)[:2] == (-20_000, 11_000)
    assert one_shop(debit("체크-가상문구"), slips=[("u", "2026-03-10", {})]) == (-10_000, 0, [])


def test_a_refunded_card_purchase_pays_no_invoice() -> None:
    back = dict(supplyAmount=-10_000, taxAmount=-1000, totalAmount=-11_000)
    assert one_shop(slips=[("u", "2026-03-03", {}), ("r", "2026-03-05", back)])[:2] == (-10_000, 11_000)
    debit, refund = row("d", "payment", 11_000, "2026-03-03", "가상문구", "debit_card"), row("e", "receipt", 11_000, "2026-03-05", "가상문구", "card_refund")
    assert one_shop(debit, refund, slips=[])[:2] == (-10_000, 11_000)


def test_the_interim_payment_of_august_lowers_the_corporate_tax_of_march() -> None:
    rows = [row("s", "sale", 100_000_000, "2026-05-01")]
    due = lambda *more: next(t["amount"] for t in tax_schedule(books(*rows, *more), date(2027, 3, 1)) if t["label"] == "법인세")
    assert due() - due(row("c", "payment", 4_000_000, "2026-08-31", "국세청 법인세 중간예납", "other_tax")) == 4_000_000
    assert due() == due(row("c", "payment", 4_000_000, "2026-08-31", "국세청", "other_tax"))


def test_a_quarter_cites_the_bills_of_its_half_year_once_money_moved() -> None:
    known = books(row("a", "sale", 10_000, "2026-02-01", tax=1000), row("b", "sale", 20_000, "2026-05-01", tax=2000), row("v", "payment", 2600, "2026-07-25", "세무서", "vat"))
    page = insight_routes.money(known, DAY)["vat"]
    assert page["due"] == 400 and set(page["ids"]) == {"a", "b", "v"}


@pytest.mark.parametrize("printed", [dict(transfer="체크카드"), dict(transfer="체크"), dict(names=["가상결제", "체크카드"])])
def test_a_check_card_nobody_answered_for_yet_is_still_one(printed: dict) -> None:
    sale = row("s", "sale", 10_000_000, "2026-03-01", "가상고객", tax=1_000_000)
    slip = dict(card("u", "2026-03-05", 110_000), supplyAmount=100_000, taxAmount=10_000, memberStoreName="가상결제", deductionStatus="DEDUCTIBLE")
    figures = []
    for use in ("", "unknown", "debit_card"):
        result = provisional.statement(provisional.with_cards(books(sale, row("d", "payment", 110_000, "2026-03-05", "가상결제", use), cards=[slip], who=dict(d=printed))), *YEAR)
        figures.append((result["profit"], result["vat"]["due"], result["corporate_tax"]["total"], result["balance_check"]["difference"]))
    assert figures == [(9_900_000, 990_000, 990_000, 0)] * 3


def test_an_unanswered_check_card_pays_no_part_of_a_larger_invoice() -> None:
    known = provisional.with_cards(books(row("i", "purchase", 20_000, "2026-03-02", "가상문구", tax=2000), row("d", "payment", 11_000, "2026-03-05", "가상문구"), who=dict(d=dict(transfer="체크카드"))))
    assert insight_routes.money(known, DAY)["payable"]["total"] == 22_000


def test_a_check_card_refund_is_known_by_what_the_bank_printed() -> None:
    who = {k: dict(names=["가상문구"], transfer="체크카드") for k in "de"}
    slips = [("u", "2026-03-03", {}), ("r", "2026-03-05", dict(supplyAmount=-10_000, taxAmount=-1000, totalAmount=-11_000))]
    moves = [row("d", "payment", 11_000, "2026-03-03", "가상문구"), row("e", "receipt", 11_000, "2026-03-05", "가상문구")]
    assert one_shop(*moves, slips=slips, bills=(), who=who)[0] == 0
    assert one_shop(*moves, slips=slips, who=who)[:2] == one_shop(*moves, slips=[], who=who)[:2] == (-10_000, 11_000)
    found = lambda text, transfer="체크카드": labels.propose([], [dict(moves[1], counterparty=text, bank_type=transfer)], [])[0]
    assert (found("가상문구")["value"], found("가상문구")["decision"]) == ("card_refund", "decided")
    assert found("체크카드 캐시백")["decision"] == found("가상문구", "대체")["decision"] == "ask"


@pytest.mark.parametrize("use", ["", "invoice_settlement"])
@pytest.mark.parametrize("parts", [(50_000, 60_000), (50_500, 60_500), (30_000, 20_000, 60_000)])
def test_a_deposit_and_the_rest_pay_one_purchase(parts: tuple, use: str) -> None:
    days = ["2026-03-01", "2026-03-20"] if len(parts) == 2 else ["2026-03-01", "2026-03-05", "2026-03-20"]
    sent = [row(f"b{n}", "payment", amount, day, "가상상사", use) for n, (amount, day) in enumerate(zip(parts, days))]
    known = books(row("i", "purchase", 100_000, "2026-03-10", tax=10_000), *sent, who={b["id"]: dict(transfer="타행송금") for b in sent})
    result, fees = provisional.statement(known, *YEAR), sum(parts) - 110_000
    assert (result["profit"], insight_routes.money(known, DAY)["payable"]["total"], result["balance_check"]["difference"], result["open_questions"]) == (-100_000 - fees, 0, 0, [])


def test_a_deposit_lowers_what_is_owed_before_the_rest_is_sent() -> None:
    known = lambda use: books(row("i", "purchase", 100_000, "2026-03-10", tax=10_000), row("b", "payment", 50_000, "2026-03-01", "가상상사", use))
    told, untold = (provisional.statement(known(use), *YEAR)["profit"] for use in ("invoice_settlement", ""))
    assert (told, insight_routes.money(known("invoice_settlement"), DAY)["payable"]["total"]) == (-100_000, 60_000)
    assert untold == -150_000  # Nobody said what it was for: asked about, and a cost until then.


def test_parts_sent_after_an_older_invoice_are_no_deposit_of_the_next() -> None:
    bills = [row(f"i{n}", "purchase", 110_000, f"2026-0{n}-05", "가상상사") for n in (1, 2)]
    sent = [row(f"b{n}", "payment", amount, day, "가상상사", "invoice_settlement") for n, (amount, day) in enumerate(((50_000, "2026-01-10"), (60_000, "2026-01-20")))]
    lines = {i["id"]: i["open"] for p in open_balances([*bills, *sent], [], DAY, [])["payable"]["parties"] for i in p["invoices"]}
    assert lines == {"i1": 0, "i2": 110_000}


def test_a_tax_is_known_by_the_payee_the_bank_printed() -> None:
    pay = lambda title, shown: labels.propose([], [dict(row("b", "payment", 1_000_000, "2026-07-25", title), merchant_name=shown)], [])[0]
    assert (pay("세금 납부", "부가가치세")["value"], pay("법인카드", "신한카드")["value"], pay("소모품", "체크카드(가상문구)")["value"]) == ("vat", "card_bill", "debit_card")
    back = lambda shown: labels.propose([], [dict(row("b", "receipt", 1000, "2026-07-25", "입금"), merchant_name=shown)], [])[0]["value"]
    assert (back("부가세환급"), back("체크카드 캐쉬백")) == ("tax_refund", "unknown")


def test_a_quarter_that_gets_money_back_cites_the_bills_that_lower_it() -> None:
    known = books(row("a", "purchase", 30_000, "2026-02-01", tax=3000), row("b", "sale", 10_000, "2026-05-01", tax=1000))
    page = insight_routes.money(known, date(2026, 6, 20))["vat"]
    assert page["due"] == -2000 and set(page["ids"]) == {"a", "b"}


def test_a_deposit_is_found_beside_an_older_invoice_of_another_amount() -> None:
    bills = [row("old", "purchase", 300_000, "2026-01-05", "가상상사"), row("new", "purchase", 110_000, "2026-03-10", "가상상사")]
    sent = [row("b0", "payment", 50_000, "2026-03-01", "가상상사", "invoice_settlement"), row("b1", "payment", 60_000, "2026-03-20", "가상상사", "invoice_settlement")]
    lines = {i["id"]: i["open"] for p in open_balances([*bills, *sent], [], DAY, [])["payable"]["parties"] for i in p["invoices"]}
    assert lines == {"old": 300_000, "new": 0}


@pytest.mark.parametrize("day,months", [(date(2026, 9, 1), 1), (date(2026, 11, 30), 3), (date(2026, 12, 30), 4), (date(2027, 2, 1), 2)])
def test_equipment_costs_only_the_months_gone_by(day: date, months: int) -> None:
    asset = dict(ASSET, start_date="2026-09-01", date="2026-09-01")
    known = provisional.as_known(books(row("p", "purchase", 120_000, "2026-09-01"), facts=[CASH, asset]), day)
    lines = lambda result: next((l["amount"] for l in result["lines"] if l["code"] == "depreciation_expense"), 0)
    year = date(day.year, 1, 1), date(day.year, 12, 31)
    whole = lines(provisional.statement({k: v for k, v in known.items() if k != "as_of"}, *year))
    assert 0 < whole and lines(provisional.statement(known, *year)) == whole * months // (4 if day.year == 2026 else 12)


def test_a_short_company_name_is_not_another_company_s_invoice() -> None:
    old = dict(row("a", "sale", 500, "2026-09-01", party="한빛에너지"), created_at="2026-09-01T01:00:00+00:00")
    known = books(old, later("i", 1200, party="다른손님"), facts=[unbilled("f", 1000, "한빛 창고")])
    result = provisional.statement(known, *YEAR)
    assert result["revenue"] == 2700 and [(q["company"], q["once"]) for q in result["to_confirm"]] == [("다른손님", False)]
