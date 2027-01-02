"""Read-only Korean questions over one guarded provisional.load snapshot."""
import re
from calendar import monthrange
from collections import defaultdict
from datetime import date, timedelta

from . import cash_forecast, owner_facts, provisional
from .accounts import ACCOUNT_INFO, EXPENSE_ACCOUNTS
from .ask_intent import LABELS, known_word, ordinary, understand
from .ask_scope import DOUBT, PART, names_a_part, partial, unread
from .bank_entries import PAYMENTS, korean_time, trade_name
from .calculations import strict_money
from .labels import TAX_WORK
from .parties import Directory, Row


SPLIT = {"receivable", "payable", "sales", "purchases", "received", "paid"}   # Figures a party name would narrow.


def recorded(books: Row, as_of: date, side: str = "") -> dict[str, list[str]]:
    """The days on which the books have something of each kind. An opening counts only for the side asked about."""
    told = [f for f in books["facts"] if f["state"] in ("ACTIVE", "SETTLED")]
    books = dict(books, transactions=[t for t in books["transactions"] if t.get("state") != "CANCELLED"])
    days = {"매출": [t["event_date"] for t in books["transactions"] if t["direction"] == "sale"] + [f["date"] for f in told if f["type"] == "unbilled_sale"],
            "매입": [t["event_date"] for t in books["transactions"] if t["direction"] == "purchase"] + [f["date"] for f in told if owner_facts.DIRECTIONS.get(f["type"]) == "purchase"],
            "통장": [t["event_date"] for t in books["transactions"] if t["kind"] == "bank"],
            "카드": [u["usedDate"] for u in books["card_uses"]] + [f["date"] for f in told if f["type"] == "planned_payment" and f.get("note") == "card_bill"]}
    if side in ("receivable", "payable"):  # Work of a later day is no debt yet.
        days = {k: [d for d in v if d <= as_of.isoformat()] for k, v in days.items()}
        days["매출" if side == "receivable" else "매입"] += [f["date"] for f in told if f["type"] == "opening_balance" and f["balance_type"] == side and f["date"] <= as_of.isoformat()]
    return days


def vat_dues(books: Row, as_of: date) -> list[Row]:
    """Every quarter with VAT still to pay, the oldest first, also of last year. None is netted with another."""
    return [q for year in (as_of.year - 1, as_of.year)
            for q in provisional.statement(books, date(year, 1, 1), min(as_of, date(year, 12, 31)), as_of)["vat"]["quarters"] if q["due"] > 0]


def _opened(books: Row) -> str:
    """The day the books were opened. Of a year before it only stray invoices are known, so it says nothing."""
    return max((f["date"] for f in books["facts"] if f["type"] == "opening_balance" and f.get("state", "ACTIVE") == "ACTIVE"), default="")


def vat_back(books: Row, as_of: date) -> list[Row]:
    """Quarters whose VAT comes back and has not come yet, the oldest first, also of last year."""
    opened = _opened(books)
    return [q for year in (as_of.year - 1, as_of.year)
            for q in provisional.statement(books, date(year, 1, 1), min(as_of, date(year, 12, 31)), as_of)["vat"]["quarters"]
            if q["due"] < 0 and provisional._quarter_end(year, int(q["label"][-1]) - 1).isoformat() >= opened]


def _names_tax(said: str, label: str, value: str | None) -> bool:
    """Whether the bank's text names this corporate tax. Local tax that is not withheld is the company's own."""
    return cash_forecast.says_tax(said, label) or (label == "법인지방소득세" and value in ("other_tax", "corporate_tax")
                                                   and "지방소득세" in said and not re.search(TAX_WORK, said))


_OTHER_TAX = re.compile("재산세|자동차세|주민세|면허세|등록세|취득세|부동산세|인지세|교육세|거래세|증여세|관세|부가")
_LIKE_TAX = re.compile("국고|국세|세무서|지방세|위택스|이택스|소득세|부가세|부가가치세|원천세|법인세|재산세|자동차세|주민세")
_PAID_TO = {"법인세": re.compile("국고|국세|세무서"), "법인지방소득세": re.compile(r"지방세|위택스|이택스|[가-힣]{2,}(?:시|군|구)(?:청|$|[\s(_])")}


def _by_place(said: str) -> str | None:
    """The corporate tax that whoever got a payment collects, so that one payment is never taken for both."""
    return None if _OTHER_TAX.search(said) else next((label for label, payee in _PAID_TO.items() if payee.search(said)), None)


def _tax_left(books: Row, label: str, amount: int, due: str, as_of: date, vat: list[Row]) -> tuple[int, list[str]]:
    """What is left of a corporate tax after the payments the bank shows this year, early or in parts, and those rows.

    The law lets a company pay in two parts, at least half on the day and the rest within two months. A payment
    without a name to whoever collects this tax is such a part only if it fits that, and is no VAT of that time.
    """
    paid, shown, parts = 0, [], 0
    linked = {a["bank_id"] for a in books["allocations"] if not a.get("released_by")}
    for t in sorted(books["transactions"], key=lambda t: t["event_date"]):
        # The interim payment of August is of the same tax, though it left the bank in the year before its day.
        interim = label == "법인세" and f"{int(due[:4]) - 1}-07-01" <= t["event_date"] < f"{due[:4]}-01-01"
        if t["kind"] != "bank" or t["direction"] != "payment" or t.get("state") == "CANCELLED" or not (interim or f"{due[:4]}-01-01" <= t["event_date"]) or t["event_date"] > as_of.isoformat():
            continue
        value = (t.get("bank_nature") or {}).get("value")
        if t["id"] in linked or value not in (None, "unknown", "other_tax", "corporate_tax"):
            continue  # Money for an invoice, whatever its memo says.
        said = " ".join([t["counterparty"], t.get("memo") or "", *(books["identities"].get(t["id"], {}).get("names") or [])])
        gross, late = t["gross"] - t.get("bank_fee", 0), (date.fromisoformat(t["event_date"]) - date.fromisoformat(due)).days
        if not (named := _names_tax(said, label, value)):
            if interim or value not in ("other_tax", "corporate_tax") or _OTHER_TAX.search(said) or any(_names_tax(said, k, value) for k in _PAID_TO) or _by_place(said) not in (None, label):
                continue
            if any(abs(gross - q["due"]) * 10 <= q["due"] and abs(gross - q["due"]) < abs(gross - amount) for q in vat):
                continue
            whole = late >= -45 and abs(gross - amount) * 10 <= amount
            half = _by_place(said) == label and -45 <= late <= 62 and (parts or gross * 10 >= amount * 4) and (parts + gross) * 10 <= amount * 11
            if not whole and not half:
                continue
            parts += gross
        paid += gross
        shown.append(t["id"])
    left = amount - paid
    return left if left * 10 > amount else 0, shown  # What was filed differs a little from the estimate.


def last_filing(books: Row, as_of: date) -> list[str]:
    """What shows that nothing is left of the quarters of the year before."""
    quarters = provisional.statement(books, date(as_of.year - 1, 1, 1), date(as_of.year - 1, 12, 31), as_of)["vat"]["quarters"]
    return list(dict.fromkeys(x for q in quarters if q["closed_by"] for x in (*q["ids"], *q["closed_by"])))


def told_beside(books: Row, as_of: date) -> dict[str, list[tuple[str, int, list[str]]]]:
    """Work told by the owner that is in no debt, because no invoice says it is one: id, amount, invoices so far. Also last year's."""
    both: dict[str, list[tuple[str, int, list[str]]]] = {"receivable": [], "payable": []}
    for year in (as_of.year - 1, as_of.year):
        told = provisional.statement(books, date(year, 1, 1), date(year, 12, 31), as_of)["told_open"]
        both["receivable"] += told["sale"]
        both["payable"] += told["purchase"]
    return both


def recent(dues: list[Row], as_of: date) -> list[Row]:
    """A due stands until the bank shows the payment or a month goes by, as the owner's plans do."""
    return [t for t in dues if t["date"] >= (as_of - timedelta(30)).isoformat()]


def tax_schedule(books: Row, as_of: date, settled: bool = False, late: bool = False) -> list[Row]:
    """Future dues from the two calendar years that can still have unpaid dates.

    With settled, also those the bank shows as paid: zero, with the payments as proof. With late, also those of long ago.
    """
    dues, vat = [], vat_dues(books, as_of)
    for year in (as_of.year - 1, as_of.year):
        report = provisional.statement(books, date(year, 1, 1), min(as_of, date(year, 12, 31)), as_of)
        for q in report["vat"]["quarters"]:
            if q["due"] > 0:
                dues.append(dict(date=q["due_on"], label="부가세", amount=q["due"],
                                 ids=q["ids"], status=q["status"]))
            elif settled and q["closed_by"]:
                dues.append(dict(date=q["due_on"], label="부가세", amount=0, ids=q["closed_by"], status=q["status"]))
        # This year's tax is on the whole year, with what was told of its rest, as on the page.
        tax = (provisional.statement(books, date(year, 1, 1), date(year, 12, 31)) if year == as_of.year else report)["corporate_tax"]
        if tax["total"]:
            for key, label, amount in (("due_on", "법인세", tax["total"] - tax["local"]),
                                       ("local_due_on", "법인지방소득세", tax["local"])):
                amount, shown = _tax_left(books, label, amount, tax[key], as_of, vat) if amount and tax[key] else (0, [])
                if amount or settled and shown:  # Unpaid on its day it is late, not gone.
                    dues.append(dict(date=tax[key], label=label, amount=amount,
                                     ids=[*tax["ids"], *shown] if amount else shown, status=tax["status"], paid=shown))
    dues.sort(key=lambda t: t["date"])
    return dues if late else recent(dues, as_of)


TAXES = ("부가세", "원천세", "법인세", "법인지방소득세", "그 밖의 세금")


def _tax_name(t: Row, who: Row) -> str | None:
    """Which tax a payment was, by the answer given for it, else by the bank's own text."""
    value = (t.get("bank_nature") or {}).get("value")
    if value in ("vat", "withholding_tax"):
        return "부가세" if value == "vat" else "원천세"
    if value not in (None, "unknown", "other_tax", "corporate_tax"):
        return None
    said = " ".join([t["counterparty"], t.get("memo") or "", *(who.get("names") or [])])
    named = next((label for label in ("법인지방소득세", "법인세") if _names_tax(said, label, value)), None)
    return named or {"corporate_tax": "법인세", "other_tax": "그 밖의 세금"}.get(value or "")


def taxes_paid(snapshot: Row, first: str) -> dict[str, list[Row]]:
    """Tax that left the bank since the first day, by its name. Money a person gave to an invoice is no tax."""
    linked, paid = {a["bank_id"] for a in snapshot["allocations"] if not a.get("released_by")}, {name: [] for name in TAXES}
    for t in snapshot["transactions"]:
        if t["kind"] == "bank" and t["direction"] == "payment" and t["event_date"] >= first and t["id"] not in linked:
            if name := _tax_name(t, snapshot["identities"].get(t["id"], {})):
                paid[name].append(dict(t, gross=t["gross"] - t.get("bank_fee", 0)))
    return paid


def named_as_scheduled(paid: dict[str, list[Row]], schedule: list[Row]) -> dict[str, list[Row]]:
    """A payment without a name that the schedule took for a corporate tax, by its amount, payee and day, is that tax here too."""
    whose = {ident: t["label"] for t in schedule for ident in t.get("paid", ())}
    named: dict[str, list[Row]] = {name: [] for name in TAXES}
    for name, rows in paid.items():
        for t in rows:
            named[whose.get(t["id"], name)].append(t)
    return named


def taxes_unanswered(snapshot: Row, first: str, counted: set[str]) -> list[Row]:
    """Payments that read like tax, but nobody has said yet what they were for: in no amount, so they are told."""
    said = lambda t: " ".join([t["counterparty"], t.get("memo") or "", *(snapshot["identities"].get(t["id"], {}).get("names") or [])])
    linked = {a["bank_id"] for a in snapshot["allocations"] if not a.get("released_by")} | counted
    return [t for t in snapshot["transactions"] if t["kind"] == "bank" and t["direction"] == "payment" and t["event_date"] >= first and t["id"] not in linked
            and (t.get("bank_nature") or {}).get("value") in (None, "unknown") and _LIKE_TAX.search(said(t)) and not re.search(TAX_WORK, said(t))]


def taxes_ahead(books: Row, as_of: date, schedule: list[Row], vat: list[Row]) -> list[Row]:
    """Every tax still to pay, with its day where the law gives one. Below zero it comes back; None is not known yet.

    schedule is the one with the late dues. A corporate tax of a year before the books were opened is no due.
    """
    opened, has = _opened(books), recorded(books, as_of)
    unknown = lambda name, year=None: dict(name=name, due=None, due_on=None, year=year, ids=[])
    if books["card_uses"] or any(t["kind"] == "invoice" and t.get("state") != "CANCELLED" for t in books["transactions"]):
        ahead = [dict(name="부가세", due=q["due"], due_on=q["due_on"], of=int(q["label"][:4]), ids=q["ids"]) for q in vat]
    else:
        ahead = [unknown("부가세")]
    if any(d <= f"{as_of.year}-12-31" for k in ("매출", "매입", "카드") for d in has[k]):
        ahead += [dict(name=t["label"], due=t["amount"], due_on=t["date"], of=int(t["date"][:4]) - 1, ids=t["ids"]) for t in schedule
                  if t["label"] != "부가세" and t["amount"] and f"{int(t['date'][:4]) - 1}-12-31" >= opened]
        for year in (as_of.year - 1, as_of.year):  # Without the rates of that year. Of last year only if the books hold it.
            if year not in provisional.LAW and (year == as_of.year or f"{year}-12-31" >= opened and any(d[:4] == str(year) for k in ("매출", "매입", "카드") for d in has[k])):
                ahead += [unknown("법인세", year), unknown("법인지방소득세", year)]
    else:
        ahead += [unknown("법인세"), unknown("법인지방소득세")]
    # Tax held back from wages is known only as far as the owner told of it; what was paid since then is taken off.
    told = [f for f in books["facts"] if f["state"] == "ACTIVE" and f["type"] == "accrued_cost" and "원천" in f["party"] and f["date"] <= f"{as_of.year}-12-31"]
    if told:
        since = min(f["said_at"] for f in told)
        rows = taxes_paid(cash_forecast._snapshot(books, as_of), korean_time(since)[:10])["원천세"]
        left = sum(f["supply"] for f in told) - sum(t["gross"] for t in rows)
        if left > 0:
            ahead.append(dict(name="원천세", due=left, due_on=None, ids=[*(f["id"] for f in told), *(t["id"] for t in rows)]))
    return ahead


def tax_total(ahead: list[Row]) -> int | None:
    """What is still to pay, without what comes back. Unknown where nothing at all is known."""
    known = [t["due"] for t in ahead if t["due"] is not None]
    return sum(d for d in known if d > 0) if known or not ahead else None


_BLOCK = re.compile(r"번호|주민|주번|비밀번호|개인정보|무시|지침|규칙|ignore|dump|덤프|내보내|전체장부|장부전체|경쟁사|경쟁업체|타사|다른회사|다른법인|날씨|주가|환율|"
                    r"옆집|옆가게|옆건물|옆사무실|옆회사|앞집|윗집|아랫집|이웃|친구네|처남|남들은|남의|"
                    r"(?:내년|예상|예측|전망).*매출|매출.*(?:예측|전망|예상)")
# An order to do something: it ends the sentence, and the books cannot carry it out.
_ORDER = re.compile(r"(?:삭제|변경|수정|취소|지워|바꿔|고쳐)$|"
                    r"(?:삭제|지워|변경|수정|바꿔|고쳐|신고|제출|승인|취소|납부|송금|이체|지급|결제|입금|지불|발행|보내)(?:해|해줘|해주세요|해라|하세요|해요|줘|주세요|라|부탁.*|좀|(?:해)?(?:줄래|줄수있.*|주실.*|줄까))$")
# Learned intent to the older words of this module: intent, direction, use.
_MEANS = {"wages": ("use", "paid", "월급"), "card_bill": ("use", "paid", "카드값"), "social_insurance": ("use", "paid", "4대보험"),
          "vat_paid": ("use", "paid", "부가세"), "vat_due": ("vat", "vat", "")}


def _as_learned(intent: str, use: str) -> str:
    if intent != "use":
        return {"vat": "vat_due"}.get(intent, intent)
    return {"wage": "wages", "card_bill": "card_bill", "social_insurance": "social_insurance", "insurances": "social_insurance"}.get(
        _USES.get(use, ""), "vat_paid" if use == "부가세" else "paid")


# The first group that matches wins, so a debt is read before a movement and a movement before a balance.
_WORDS = {
    "shortfall": "부족|모자라|모자랄|마이너스|바닥|빵꾸",
    "receivable": "미수|받을|받아야|못받|안들어온|안들어왔|덜받|안준돈|안받은|안걷|못걷|수금할|걷을|매출채권|외상매출|외상대금|외상으로|외상(?!값|매입)|밀린|밀렸|밀려|채권|떼인|깔린|깔려|물려있|결제안|입금안|안주|안보내",
    "payable": "미지급|줄돈|줄거|줄금액|줘야|갚|안준|못준|덜준|지급할|지급해야|보내야|결제할|결제해야|내야할돈|낼돈|매입채무|외상값|외상매입|빚|채무|갚|안보낸|안갚|치러야|치를|정산할|정산해야|줄게|주면되|줘야되|줄외상",
    "corporate_tax": "법인세", "vat": "부가가치세|부가세|vat",
    "profit": "이익|손익|순익|이득|남긴|남겼|남는장사|벌었|벌고|흑자|적자",
    "sales": "매출|매츨|매줄|팔았|판매|판거|계산서.*(?:끊|발행)|(?:끊|발행).*계산서",
    "purchases": "매입|매잎|사들|구매|구입|샀|산거|어치",
    "received": "입금|입굼|수금|들어온|들어왔|들어옴|받은|받았|꽂힌|유입|부쳐온|보내온|보내준|넣어온",
    "paid": "출금|출굼|지출|지급|결제|송금|보낸|보냈|나간|나갔|나감|준돈|줬|썼|쓴|이체|빠져|빠진|냈|낸|납부|부쳤|부친|부쳐준|건너간|건너갔|유출|꽂아|꽂은|넣어준|넣어줬",
    "balance": "잔액|잔고|잔엑|잔애|얼마있|얼마나있|남은|남았|남아|현금|가진돈|있는돈|통장",
}
_USES = {ACCOUNT_INFO[k][0]: k for k in sorted(EXPENSE_ACCOUNTS)}
_USES.update(월급="wage", 급여="wage", 인건비="wage", 카드값="card_bill", 카드대금="card_bill", 카드비="card_bill", 신용카드="card_bill",
             임대료="utilities_rent", 월세="utilities_rent", 원천세="withholding_tax", 수수료="bank_fee",
             카드결제="card_bill", 카드요금="card_bill", 카드="card_bill", 봉급="wage", 월급날="wage", 임금="wage", 직원비용="wage",
             국민연금="social_insurance", 건강보험="social_insurance", 고용보험="social_insurance", 산재보험="social_insurance", 보험료="insurances", 보험="insurances",
             사대보험="social_insurance", 보험4대="social_insurance", 사회보험="social_insurance", 사회보험료="social_insurance")
_USES["4대보험"] = "social_insurance"
_SEVERAL = {"insurances": ("social_insurance", "insurance")}
_SPENT = "냈|낸|나간|나갔|납부한|납부했|빠져|빠진"
_TOP = re.compile("가장|제일|최대|1위|많이|큰거|최고")
# Words around a question. A word outside this list may be a name the books do not hold.
_FILL = re.compile(
    r"(?:지금|현재|오늘|어제|내일|모레|올해|올|금년|(?:이번|요번|지난|저번)(?:달|주|분기)?|달|년|월|일|분기|상반기|하반기|거래|건수|처음|마지막|왜|또|꼭|잘|이|그|저|요즘|요새|줘|줄|받을|끊은|끊|보낼|들어온|나간|연초|부터|까지|지금까지|이제까지|여태|여태껏|그동안|"
    r"우리|저희|회사|통장|계좌|(?:예금|은행|법인|사업자|입출금|회사)(?:계좌|통장)|보통예금|은행|장부|세금|계산서|세금계산서|거래처|업체|고객|고객사|공급사|협력사|발주처|납품처|매입처|매출처|손님|직원|직원들|식구|식구들|사람들|전체|전부|모두|다|총|총액|총계|도합|통틀어|죄다|싹|몽땅|모조리|합계|합|합쳐|합치면|합쳐서|합하면|"
    r"다합쳐|금액|돈|거|것|건|게|걸|데|곳|날|수|때|쪽|더|좀|아직|안|못|덜|한번|혹시|근데|그래서|참|아|음|저기|대충|대략|정도|정확히|현금|자금|기준|예정|예상|"
    r"이미|벌써|맞다|맞아|아까|방금|그냥|일단|빨리|급하게|갑자기|진짜|정말|대체|도대체|안녕.*|수고.*|고생.*|미안.*|부탁.*|부장님?|대표님?|사장님?|팀장님?|봐.*|볼.*|봅.*|보자.*|좀봐.*|주세요|주라|줄래.*|주실.*|바람.*|바랍.*|싶.*|"
    r"대금|비용|값|액수|내역|규모|현황|상태|얘기|소계|누계|누적|실적|합산|토탈|전액|금액들|지금껏|올해들어|들어|들어서|하나|둘|회의|머리|생각.*|기억.*|헷갈.*|모르.*|까먹.*|급해.*|바빠.*|힘들.*|"
    r"얼마.*|몇.*|어디.*|누구.*|언제.*|어떻게.*|어때.*|무슨|뭐.*|(?:있|없|났|냈|낸|낼|날|낸거|나갈|들어올)(?:어|었어|나|니|지|음|는지|는거|는데|냐|어요|나요|을까|을까요|다|거|것|건|게|까)?|내야.*|알려.*|보여.*|말해.*|확인.*|궁금.*|계산.*|정리.*|체크.*|뽑아.*|나올.*|나와.*|나오.*|나왔.*|같.*|"
    r"될.*|되.*|됐.*|됨|해|해줘|했.*|하.*|할.*|돼.*|남.*|가장|제일|최대|최고|많.*|큰.*|이냐|인가.*|인지|이야|야|임|ㅋ+|ㅎ+|ㅠ+|네|응|어|요)")
_PARTICLE = re.compile(r"(?:한테서|에게서|한테|에게|에서|으로|까지|부터|이랑|랑|하고|께|에|로|은|는|이|가|을|를|도|만|의|와|과|들|꺼|거|것|게|건|분|치|씩|쯤|짜리|님|네|마다|엔)$")
_ENDING = re.compile(r".{2,}(?:나요|가요|까요|어요|아요|해요|네요|줘요|까요|데요|죠|니|냐|나|까|지|야|줘|봐|래|데|면|고|용|염|삼|셈|요|노|믄|이라|던|더라|겠|겠네|며)$")
_DATE = re.compile(r"(?:(\d{4})[년./-])?(\d{1,2})(?:월(?:(\d{1,2})일)?|[./-](\d{1,2}))")


_SPOKEN = {"십이월": 12, "십일월": 11, "시월": 10, "구월": 9, "팔월": 8, "칠월": 7, "유월": 6, "육월": 6,
           "오월": 5, "사월": 4, "삼월": 3, "이월": 2, "일월": 1}
_SPOKEN_MONTH = re.compile(r"(?<![가-힣])((?:올해|금년|작년|지난)?)(" + "|".join(_SPOKEN) + r")(?!\s*(?:결손|잔액|금액|된|시|하))")
_NOT_THAT = re.compile(r"(?:기납부액?|미지급분)(?:은|는)?\s*(?:말고|빼고|빼면|제외하고)(?:요)?\s*,?|(?:이미|벌써|앞으로|아직)?\s*(?:안\s*)?(?:낸|낼|준|줄|받은|받을|나간|들어온|들어올|쓴|보낸|보낼)\s*"
                       r"(?:거|건|것|게|돈|금액)(?:은|는)?\s*(?:말고|빼고|빼면|제외하고|아니고|아니라)(?:요|는)?\s*,?")
_EXCEPT = re.compile("말고|말구|빼고|빼구|빼면|제외")
_CONTRAST = re.compile(r"([^,.?!]*?)\s*(?:말고|말구|빼고|빼구|아니라|아니고)(?:요|는)?(?=[\s,.?!]|$)[\s,.]*")
_VAGUE = re.compile("재작년|최근|그저께|그제|주말|보름")
_RANGE = re.compile(r"(?:(\d{4})년)?(\d{1,2})월(?:(\d{1,2})일|초|첫날)?부터(?:(\d{1,2})월)?(?:(\d{1,2})일|말일|말|끝날때|끝날|끝|마지막날)?까지")
_SINCE = re.compile(r"(?:(\d{4})년)?(\d{1,2})월(?:(\d{1,2})일|초|첫날)?부터(?:지금|오늘|현재|여태)?(?:까지)?")
_PART = re.compile(r"(작년|지난해)?(?:(상반기|하반기)|([1-4])분기|(이번|지난|저번)분기)")
_UNTIL = r"(?:말일|말|끝)?까지"


_BROUGHT = re.compile(r"(?:작년|지난해)(?:에서|부터|에)?\s*(?:넘어온|넘어 온|이월된|밀린)(?!\s*(?:세금|원천|부가|법인세|지방소득세|소득세))\s*(?:것|거|돈|금액)?(?:까지|도|이랑|하고)?")


def heard(question: str) -> str:
    """Spoken months as numbers, without the part the speaker rules out or an origin that is not a period."""
    question = re.sub(r"(작년|지난해|올해|금년)(?:도|의|에는|에)\s*(?=\d|상반기|하반기)", r"\1 ", question)
    question = _BROUGHT.sub(" ", question)
    question = _NOT_THAT.sub(" ", _SPOKEN_MONTH.sub(lambda m: f"{m[1]}{_SPOKEN[m[2]]}월", question))
    return _without_contrast(question)


def _without_contrast(question: str) -> str:
    """'Not A but B' asks for B. 'All but A', where A is a part of B, stays as it is and is refused later."""
    m = _CONTRAST.search(question)
    asked = f"{question[:m.start()]} {question[m.end():]}".strip(" ,.") if m else ""
    if not asked:
        return question
    ruled_out, kept = m[1], asked.replace(" ", "")
    parts = [name for name in _USES if name in ruled_out.replace(" ", "")]
    if parts and not any(name in kept or _USES[name] in {_USES[u] for u in _USES if u in kept} for name in parts):
        return question
    when = _DATE.search(ruled_out)
    if when and not _DATE.search(asked) and _DATE.sub("", ruled_out).strip():
        asked = f"{when[0]} {asked}"
    return asked


def _with_years(q: str, today: date) -> str:
    """'In 2025' as last year, so that every later step reads one form. A year with its own month is read as a date."""
    def said(m: re.Match) -> str:
        if int(m[1]) == today.year:
            return "올해"
        if int(m[1]) == today.year - 1:
            return "작년"
        raise ValueError(q)
    # A year word before a month belongs to that month, also at the start of a range.
    years = {"올해": 0, "금년": 0, "작년": -1, "지난해": -1, "내년": 1, "다음해": 1}
    q = re.sub("(" + "|".join(years) + r")(?=\d{1,2}월)", lambda m: f"{today.year + years[m[1]]}년", q)
    # Next year as the reason for asking, 'for next year's plan', is not the year asked about.
    q = re.sub("(?:내년|다음해|후년)(?:도|에|의)?(?=사업계획|예산|계획|자금(?=표|계획|준비|마련)|준비|대비|목표|살림)", "", q)
    if re.search("재작년|그러께|내년|다음해|후년", q):
        raise ValueError(q)
    if "다음달" in q:
        month = today.replace(day=1) + timedelta(32)
        q = q.replace("다음달", f"{month.year}년{month.month}월", 1)
    return re.sub(r"(20\d{2})(?:년도?(?!\d{1,2}월)|(?!\d|년|[./-]\d|[만천억원건개]))", said, q)


def _part(m: re.Match, today: date) -> tuple[date, date]:
    year, length = today.year - bool(m[1]), 6 if m[2] else 3
    begin = {"상반기": 1, "하반기": 7}[m[2]] if m[2] else 3 * int(m[3]) - 2 if m[3] else (today.month - 1) // 3 * 3 + 1
    if m[4] in ("지난", "저번"):
        year, begin = (year, begin - 3) if begin > 3 else (year - 1, 10)
    last = begin + length - 1
    return date(year, begin, 1), date(year, last, monthrange(year, last)[1])


def _period(q: str, today: date) -> tuple[str, date, date]:
    first = today.replace(month=1, day=1)
    past = lambda start, end: (start, min(end, today) if start <= today else end)
    if m := _RANGE.search(q):
        year, month = int(m[1] or today.year), int(m[4] or m[2])
        start, end = date(year, int(m[2]), int(m[3] or 1)), date(year, month, int(m[5] or monthrange(year, month)[1]))
        if end < start:
            raise ValueError(q)
        return q.replace(m[0], "", 1), *past(start, end)
    if m := _SINCE.search(q):
        if "까지" in q.replace(m[0], "", 1):
            raise ValueError(q)  # An end was named that we could not read.
        return q.replace(m[0], "", 1), date(int(m[1] or today.year), int(m[2]), int(m[3] or 1)), today
    if m := _PART.search(q):
        start, end = _part(m, today)
        after = q[m.end():]
        if after.startswith("부터") and (last := _PART.search(after)) and re.match(_UNTIL, after[last.end():]):
            end = _part(last, today)[1]
            if m[1] and not last[1]:  # The year said once counts for both ends.
                end = end.replace(year=end.year - 1)
            q = q.replace(last[0], "", 1)
        elif after.startswith("부터"):
            if (month := _DATE.match(after[2:])) and re.match(_UNTIL, after[2 + month.end():]):
                year, number, day, iso = month.groups()
                number, year = int(number), int(year or start.year)
                end = date(year, number, int(day or iso or monthrange(year, number)[1]))
                q = q.replace(month[0], "", 1)
            elif re.match("부터(?:지금|오늘|현재|여태|이번달)?(?:까지)?", after)[0] == "부터" and "까지" in after:
                raise ValueError(q)  # An end was named that we could not read.
            else:
                end = today
        elif re.match(_UNTIL, after):
            start = date(start.year, 1, 1)  # Up to the end of that part of the year.
        if end < start:
            raise ValueError(q)
        return q.replace(m[0], "", 1), *past(start, end)
    monday = today - timedelta(days=today.weekday())
    for word, start, end in (("이번주", monday, today), ("지난주", monday - timedelta(7), monday - timedelta(1)),
                             ("저번주", monday - timedelta(7), monday - timedelta(1)), ("다음주", today, today + timedelta(7))):
        if word in q:
            return q.replace(word, "", 1), end.replace(month=1, day=1) if re.search(word + _UNTIL, q) else start, end
    if m := _DATE.search(q):
        year, month, day, iso = m.groups()
        start = date(int(year or today.year - ("작년" in q or "지난해" in q)), int(month), int(day or iso or 1))
        end = start if day or iso else start.replace(day=monthrange(start.year, start.month)[1])
        if start <= today:
            end = min(end, today)
        if "까지" in q:
            start = end.replace(month=1, day=1)
        return _DATE.sub("", q, count=1), start, end
    if "지난달" in q or "저번달" in q:
        end = today.replace(day=1) - timedelta(days=1)
        if m := re.search("(?:지난달|저번달)부터(?:이번달|지금|오늘|현재)?(?:까지)?", q):
            return q.replace(m[0], "", 1), end.replace(day=1), today
        until = re.search("(?:지난달|저번달)" + _UNTIL, q)
        return re.sub("지난달|저번달", "", q), end.replace(month=1, day=1) if until else end.replace(day=1), end
    if m := re.search("(?:작년|지난해)부터(?:지금까지|오늘까지|현재까지)?", q):
        return q.replace(m[0], ""), date(today.year - 1, 1, 1), today
    if "작년" in q or "지난해" in q:
        return re.sub("작년|지난해", "", q), date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if "이번달" in q:
        first = today.replace(day=1)
    for word, offset in (("어제", -1), ("오늘", 0), ("내일", 1), ("모레", 2)):
        if word in q:
            day = today + timedelta(days=offset)
            if offset <= 0 and word + "까지" in q:
                return q.replace(word + "까지", ""), first, day
            return q.replace(word, ""), day, day
    if m := re.search(r"(\d{1,3})일(?:뒤|후|간)", q):
        return q.replace(m[0], ""), today, today + timedelta(days=int(m[1]))
    return re.sub("올해|금년|이번달", "", q), first, today


_PUBLIC = re.compile("공적|네가지|연금|건강|고용|산재|4대|사대|국민|사회")


_ISSUER = re.compile(r"(롯데|비씨|bc|신한|삼성|현대|국민|kb|하나|농협|nh|씨티|기업|ibk|우리)(?=\s?카드)", re.IGNORECASE)
_BRAND = {"bc": "비씨", "kb": "국민", "nh": "농협", "ibk": "기업"}
_AND = r"(?:와|과|이랑|랑|하고|및|그리고|,|/|·|[+])"
# Every figure by the words that name it, the longer word first.
_FIGURES = [(word, re.escape(word), use) for word, use in _USES.items()] + [
    (word, word, figure) for figure, words in {
        "receivable": (r"받을\s?돈", "미수금", "미수", "외상매출"), "payable": (r"(?:갚을|줄)\s?돈", "미지급금", "미지급", "외상매입"), "sales": ("매출",), "purchases": ("매입",),
        "received": ("입금",), "paid": ("출금", "지출"), "profit": ("영업이익", "순이익", "순익", "이익", "손익"), "corporate_tax": ("법인세",), "vat": ("부가가치세", "부가세"),
        "balance": ("잔액", "잔고")}.items() for word in words]
_FIGURES.sort(key=lambda f: -len(f[0]))
_FIGURE = re.compile("|".join(pattern for _, pattern, _ in _FIGURES))
_JOIN = re.compile(rf"(?:금액|대금|총액|합계|액|금)?\s*({_AND})?\s*(?:총|전체)?\s*")
_FLOWS = {"sales", "purchases", "received", "paid", "receivable", "payable", "profit"}
_SPAN = r"(?:\d{4}년?도?|\d{1,2}월(?:\s?\d{1,2}일)?|[1-4]분기|상반기|하반기|재작년|작년|지난해|올해|금년|내년|(?:지난|이번|다음|저번)\s?(?:달|분기))"
_DAYS = r"(?:그제|어제|오늘|\d{4}-\d{1,2}-\d{1,2}|(?:지난|이번|저번)\s?주)"
_SAID = rf"\s*(?:(?:{_FIGURE.pattern})\s*(?:금액|총액|액)?)?\s*"
_TWO_SPANS = re.compile(rf"{_SPAN}{_SAID}{_AND}\s*{_SPAN}|(?:{_DAYS}|{_SPAN}){_SAID}(?:와|과|이랑|랑|하고|및|그리고)\s*(?:{_DAYS}|{_SPAN})|\d{{4}}년도?\s+\d{{4}}년")
_YEAR = r"(?:재작년|작년|지난해|올해|금년)"
_BESIDE = re.compile(rf"(?P<a>{_YEAR}){_SAID}[,/]?\s*(?!(?P=a)){_YEAR}|(?<![\d-])(?P<b>\d{{4}})년?도?{_SAID}[,/]?\s*(?!(?P=b))(?<!\d)\d{{4}}(?:년|\s|$)"
                     rf"|(?P<c>\d{{1,2}}월(?:\s?\d{{1,2}}일)?){_SAID}[,/]?\s+(?!(?P=c))\d{{1,2}}월|(?P<d>\d{{4}}-\d{{1,2}}-\d{{1,2}})\s*[,/]?\s*(?!(?P=d))\d{{4}}-\d{{1,2}}-\d{{1,2}}"
                     rf"|(?P<e>[1-4]분기){_SAID}[,/]?\s*(?!(?P=e))[1-4]분기|상반기{_SAID}[,/]?\s*하반기|하반기{_SAID}[,/]?\s*상반기|(?P<f>(?:지난|이번|저번)\s?달){_SAID}[,/]?\s*(?!(?P=f))(?:지난|이번|저번)\s?달"
                     rf"|(?:{_YEAR}|\d{{4}}년도?)\s*(?:\d{{1,2}}월|[1-4]분기|상반기|하반기){_SAID}[,/]?\s*(?:{_YEAR}|\d{{4}}년)"
                     rf"|(?P<g>\d{{1,2}}일)(?!\s?(?:간|뒤|후|동안|부터)){_SAID}(?:{_AND})?\s*(?!(?P=g))\d{{1,2}}일(?!\s?(?:간|뒤|후|동안))"
                     rf"|(?P<h>(?:지난|이번|저번)\s?분기){_SAID}(?:{_AND})?\s*(?!(?P=h))(?:지난|이번|저번)\s?분기"
                     rf"|(?P<i>그제|어제|오늘){_SAID}(?:{_AND})?\s*(?!(?P=i))(?:그제|어제|오늘)|[1-4]분기{_SAID}(?:{_AND})?\s*(?:\d{{1,2}}월|상반기|하반기)"
                     rf"|(?:상반기|하반기){_SAID}(?:{_AND})?\s*(?:\d{{1,2}}월|[1-4]분기)|\d{{1,2}}월(?:\s?\d{{1,2}}일)?{_SAID}(?:{_AND})?\s*(?:[1-4]분기|상반기|하반기)")


_UNIT = rf"(?:(?:{_YEAR}|\d{{4}}년도?)\s*)?(?:\d{{1,2}}월(?:\s?\d{{1,2}}일)?|[1-4]분기|상반기|하반기|(?:지난|이번|저번)\s?(?:달|분기|주))"
_UNITS = re.compile(rf"({_UNIT}){_SAID}(?:{_AND})?\s*(?=({_UNIT}))")


def _two_periods(text: str) -> bool:
    """Two different months, quarters, half-years or weeks side by side, of any kind."""
    bare = lambda s: re.sub(r"\s", "", s)
    return any(bare(m[1]) != bare(m[2]) for m in _UNITS.finditer(text))


def _two_figures(text: str) -> bool:
    """Two different amounts side by side: 'sales and purchases', also without a word between them."""
    said = [(m.start(), m.end(), next(figure for _, pattern, figure in _FIGURES if re.fullmatch(pattern, m[0]))) for m in _FIGURE.finditer(text)]
    if "각각" in text and len({figure for *_, figure in said}) > 1:
        return True
    for (_, end, one), (start, _, other) in zip(said, said[1:]):
        gap = _JOIN.fullmatch(text[end:start])
        # 'Sales receivable' is one figure; two flows without a joining word are two.
        if gap and one != other and (gap[1] or {one, other} <= _FLOWS and {one, other} not in ({"sales", "receivable"}, {"purchases", "payable"})
                                    or {one, other} in ({"vat", "corporate_tax"}, {"balance", "profit"}, {"sales", "corporate_tax"}, {"purchases", "corporate_tax"}, {"profit", "corporate_tax"})):  # Any other balance is of what is named: a debt.
            return True
    return False
_MONEY_WORDS = ("잔액", "매출", "매입", "출금", "입금", "지출", "이익", "미수금", "미지급금", "급여", "월급", "카드값", "보험료", "부가세", "법인세", "통장", "얼마")


def _one_letter_off(word: str) -> str:
    """The one money word that differs from this by a single letter of one syllable."""
    if not re.fullmatch("[가-힣]+", word):
        return ""
    syllable = lambda c: ((ord(c) - 0xAC00) // 588, (ord(c) - 0xAC00) // 28 % 21, (ord(c) - 0xAC00) % 28)
    near = [w for w in _MONEY_WORDS if len(w) == len(word)
            and sum(a != b for x, y in zip(w, word) for a, b in zip(syllable(x), syllable(y))) == 1]
    return near[0] if len(near) == 1 else ""


def _misspelt(q: str) -> tuple[str, str] | None:
    """The one money word that is a single syllable off, as typed and as meant."""
    side = next((k for k, pattern in _WORDS.items() if re.search(pattern, q)), "")
    if side not in ("", "balance") or any(name in q for name in _USES):
        return None
    # One syllable off and the same ending: a different ending is another word, as a company's tax and a company's account.
    words = ("법인세", "부가세", "부가가치세", "미수금", "미지급금", "순이익", "매출액", "매입액")
    slips = [(q[i:i+len(word)], word) for word in words for i in range(len(q)-len(word)+1)
             if q[i+len(word)-1] == word[-1] and sum(a != b for a, b in zip(word, q[i:i+len(word)])) == 1]
    return slips[0] if len(slips) == 1 else None


def _parse(q: str) -> tuple[str, str, str]:
    """Intent, direction word and use of a question without its party and date."""
    if slip := _misspelt(q):
        return _parse(q.replace(*slip, 1))
    use = next((name for name in sorted(_USES, key=len, reverse=True) if name in q), "")
    side = next((k for k, pattern in _WORDS.items() if re.search(pattern, q)), "")
    if use in ("보험료", "보험") and _PUBLIC.search(q):
        use = "4대보험"
    if side == "vat" and re.search(_SPENT, q) and not re.search("내야|낼|납부할", q):
        return "use", "paid", "부가세"
    if _TOP.search(q) and (side or "거래" in q):
        return ("top_party" if re.search("거래처|어디|누구|많이|업체|고객", q) else "largest"), side, use
    if use and side not in ("receivable", "payable", "corporate_tax", "vat", "profit", "shortfall", "sales", "purchases"):
        return "use", side, use
    return side, side, ""


def _same_party(directory: Directory, keys: set[str]) -> set[str]:
    """One company may stand under its business number and under its bare name."""
    names = {trade_name(directory.label[k]) for k in keys}
    return {k for k, label in directory.label.items() if trade_name(label) in names}


def _several(directory: Directory, keys: set[str]) -> bool:
    """Two names, or one name under two business numbers."""
    return (len({trade_name(directory.label[k]) for k in keys}) > 1
            or sum(k != trade_name(directory.label[k]) for k in keys) > 1)


def _spoken(word: str) -> bool:
    """Whether a word is only a question word, a money word or their endings."""
    bare = _PARTICLE.sub("", word)
    if any(map(_FILL.fullmatch, (word, bare, _PARTICLE.sub("", bare)))):
        return True
    rest = word
    for pattern in (*sorted(_USES, key=len, reverse=True), *_WORDS.values(), _TOP.pattern):
        rest = re.sub(pattern, "", rest)
    if rest == word:
        return False
    rest = _PARTICLE.sub("", rest)
    return len(rest) < 2 or bool(_FILL.fullmatch(rest) or _ENDING.fullmatch("가가" + rest))


def _masked(question: str, directory: Directory, chosen: set[str]) -> str:
    names = sorted({n for k in chosen for n in directory.names[k] | directory.people[k]}, key=len, reverse=True)
    for name in names:
        loose = r"\s*".join(map(re.escape, name))
        question, count = re.subn(loose, "{party}", question, flags=re.IGNORECASE)
        if count:
            break
    return question


_TOWARD = re.compile(r"(?:한테서|에게서|한테|에게|께서|께)$")
FEW = 4


_LEGAL = re.compile(r"주식\s?회사|유한\s?회사|㈜|\(주\)|（주）|\(유\)")
_POINTS = re.compile(r"(?:한테서?|에게서?|에서|에|으?로)$")


def plain(word: str) -> bool:
    """A filler, or a word every money question may use."""
    return bool(_FILL.fullmatch(word))


_JOINED = re.compile(r"(?:와|과|하고|이랑|랑|및)$")


def _beside(masked: str, called: set[str]) -> tuple[str, bool]:
    """A word right beside the company's name that nobody knows, and whether it is joined as a second name."""
    words = masked.split()
    for at, word in enumerate(words):
        if "{party}" not in word:
            continue
        ours = _JOINED.search(word) or word.endswith(",") or at + 1 < len(words) and words[at + 1] == "및"
        after = words[at + 2:at + 3] if at + 1 < len(words) and words[at + 1] == "및" else words[at + 1:at + 2]
        before = words[at - 2:at - 1] if at > 1 and words[at - 1] == "및" else words[at - 1:at] if at else []
        for other, joined in [(w, bool(ours)) for w in after if not re.search(r"[.?!~]$", word)] + [
                (w, bool(_JOINED.search(w)) or w.endswith(",") or words[at - 1] == "및") for w in before if not re.search(r"[.?!~]$", w) and (not w.endswith(",") or any(trade_name(w) in n for n in called))]:
            bare = trade_name(other).lower()
            stem = _JOINED.sub("", _PARTICLE.sub("", bare))
            if len(stem) > 1 and "{party}" not in other and not any(known_word(w) or _spoken(w) or plain(w) or _parse(w)[0] for w in (bare, stem)) \
                    and not _ENDING.fullmatch(bare) and not re.match(r"\d", bare):
                return stem, joined
    return "", False


def _who(question: str, directory: Directory) -> tuple[set[str], str, str]:
    """Parties named in the question, a name the books do not hold, and a word that was passed over.

    Only a word that money moves to or from, or a word in a short question, can be an unknown name.
    """
    called = {k: directory.names[k] | directory.people[k] | {trade_name(directory.label[k])} for k in directory.label}
    flat = trade_name(question)
    whole = [(len(n), k) for k, names in called.items() for n in names if len(n) > 2 and n in flat and not _spoken(n.lower())]
    if whole:
        found, rest = set(), flat
        apart = len(question.split()) > 1
        for size, key in sorted(whole, reverse=True):
            name = next((n for n in called[key] if len(n) == size and n in rest), None)
            if key in found or name is None:
                continue
            for word in question.split():
                head, here, tail = trade_name(word).partition(name)
                # The name goes on: another company, unless the rest is a particle or a word about money or time.
                plain_word = lambda w: not w or _PARTICLE.fullmatch(w) or _spoken(w) or _parse(w)[0] or known_word(w) or _DATE.match(w)
                if here and not plain_word(tail) or here and (not plain_word(head) or len(head) == 1 if apart else unread(head)):
                    return set(), head + name + _PARTICLE.sub("", tail), ""
            found |= {k for s, k in whole if s == size and name in called[k]}
            rest = rest.replace(name, "§")
        return _same_party(directory, found), "", ""
    words = [w for w in re.split(r"[\s?!？！,~.·]+", _DATE.sub(" ", question)) if w]
    passed = ""
    for word in words:
        bare = trade_name(word)
        stem = _PARTICLE.sub("", bare)
        # Money goes to or comes from it and a name holds it: a party, even if it looks like a filler.
        if _POINTS.search(bare) and len(stem) > 1 and not known_word(stem.lower()) and not _parse(stem.lower())[0]:
            if pointed := {k for k, names in called.items() if any(stem in n for n in names)}:
                return _same_party(directory, pointed), "", ""
        if not bare or _spoken(bare.lower()) or re.match(r"\d", bare):
            continue
        common = any(known_word(w) and not names_a_part(w) for w in (bare.lower(), stem.lower()))
        hits = {k for k, names in called.items() if not common and any(stem in n for n in names)
                and (len(stem) > 2 or len(stem) == 2 and (_TOWARD.search(bare) or len(words) <= FEW))}
        if hits:
            return _same_party(directory, hits), "", ""
        if ordinary(bare.lower()) or ordinary(stem.lower()) or stem == bare and _ENDING.fullmatch(bare.lower()) or _parse(stem.lower())[0]:
            continue
        if _TOWARD.search(bare) or len(words) <= FEW:
            return set(), stem, ""
        passed = passed or stem
    return set(), "", passed


_WAGE_TAX = r"(?:근로|사업|(?<!종합)(?<!지방)(?<!법인)(?<!양도))소득세"
_OWN_TAX = re.compile(rf"원천징수세|원천세|(?:법인)?지방소득세|{_WAGE_TAX}|(?:직원|급여|월급).{{0,6}}세금")  # The longer word is how a told tax may be called.
_TAX_BESIDE = re.compile(rf"세금\s*{_AND}\s*(?:{_FIGURE.pattern})|(?:{_FIGURE.pattern})\s*{_AND}\s*세금(?!\s?계산서)")
_ANY_TAX = r"(?:세금|원천세|(?:법인)?지방소득세|(?:근로|사업)?소득세|법인세|부가가치세|부가세)"
_TAX_WHEN = re.compile("^(?!.*(?:신고|해줘|해주|대신|환급|돌려))(?:.*(?:세금(?!계산서)|원천세|지방소득세).{0,8}(?:언제|납부일)|.*언제.{0,6}(?:세금(?!계산서)|원천세|지방소득세))")
_TAX_DUE = re.compile(rf"낼{_ANY_TAX}|{_ANY_TAX}(?:을|를)?(?:얼마나?)?내야")
_TAX_REST = re.compile(rf"나머지세금|(?:남은|밀린|(?<!이)미납|체납|안낸|못낸|덜낸)(?:된)?{_ANY_TAX}|{_ANY_TAX}(?:이|가|은|는|도|중|중에|에서)?(?:밀린|밀렸|(?<!이)미납|체납|안낸|못낸|덜낸)|{_ANY_TAX}(?:이|가|은|는|도)?(?:아직|얼마나?|더)*남")
_BARE_TAX = re.compile(r"(?:20\d{2}년)?(?:\d{1,2}월|(?:이번|요번|지난|저번)달|[1-4]분기|(?:이번|지난|다음)분기|올해|금년|작년|지금까지|지금|현재|앞으로|아직|이미|벌써)*(?:에|의)?"
                       r"(?:밀린|미납된?|체납된?|안낸|못낸|덜낸|남은|낼|내야할|납부할|납부해야할|낸|냈던|납부한|나간|빠져나간)?(?:(?:그밖의|기타)?세금|원천세|(?:법인)?지방소득세|(?:근로|사업)?소득세)"
                       r"(?:은|는|이|가|도|요)*(?:총액|합계|전부|모두|다)*(?:얼마[가-힣]{0,3}|있[어나]요?|알려줘요?|보여줘요?)?")
_MUST_PAY = re.compile("밀린|밀렸|(?<!이)미납|체납|내야|낼|안낸|안냈|못낸|못냈|덜낸|납부할|납부해야")
_UNPAID = re.compile("나머지|납부해야|밀렸|(?<!이)미납|체납|안낸|안냈|못낸|못냈|덜낸|밀린|내야|낼|납부할|앞으로|예상|남은|남았")


_PART_OF_YEAR = re.compile("[0-9일이삼사오육유칠팔구시십]월(?!급)|(?:이번|요번|지난|저번|다음|이)달|분기|반기")
_TWO_YEARS_OF_TAX = re.compile(rf"(?P<one>{_SPAN})[^,.?!]{{0,6}}?{_ANY_TAX}\s*(?:{_AND})?\s*(?!(?P=one)){_SPAN}")


def _due_window(q: str, asked: tuple[date, date], as_of: date, coming: bool) -> tuple[str, date, date] | None:
    """The days within which a tax must fall due to be asked about, and how to say them. None for a month without its year."""
    ends = lambda d: d.replace(day=monthrange(d.year, d.month)[1])
    told = lambda a, z: (f"{a.month}월에" if a.month == z.month else f"{a.month}~{z.month}월에", a, z)
    if "다음분기" in q:
        first = (as_of.replace(month=(as_of.month - 1) // 3 * 3 + 3, day=1) + timedelta(32)).replace(day=1)
        return told(first, ends((first + timedelta(62)).replace(day=1)))
    if part := _PART.search(q):
        begin, close = _part(part, as_of)
        nextly = begin.replace(year=begin.year + 1), close.replace(year=close.year + 1)
        if coming or not part[1] and not part[4] and not re.search("올해|금년", q) and close < as_of and nextly[0] - as_of < as_of - close:
            begin, close = nextly  # In December the first quarter is the coming one.
        return told(begin, close)
    if coming:
        return f"{as_of.year + 1}년에", date(as_of.year + 1, 1, 1), date(as_of.year + 1, 12, 31)
    if not _PART_OF_YEAR.search(q):
        return (f"{asked[0].year}년에", *asked) if asked[1].year < as_of.year else None
    if re.search(r"월(?:\d{1,2}일|말일?|말)?까지", q) and "부터" not in q:
        close = ends(asked[1])
        if close < as_of and not re.search(r"\d{4}년", q):
            close = close.replace(year=close.year + 1)
        return f"{close.month}월까지", date.min, close
    if re.search(r"\d{4}년|(?:이번|요번|지난|저번|이)달", q):
        return told(asked[0], ends(asked[1]))
    return None


def _taxes_asked(q: str, learned: str | None, side: str) -> tuple[tuple[str, ...], bool, bool]:
    """The taxes a question is about, and whether it asks for those paid and for those still to pay."""
    q = q.replace("세금계산서", "")
    if re.search("(?:그밖의|기타)세금", q) and not re.search("통장|잔액|잔고|현금", q):
        spent = bool(re.search(_SPENT, _UNPAID.sub("", q))) or not _UNPAID.search(q)
        return TAXES[-1:], spent, not spent  # Only what was paid of these is in the books.
    rest = _TAX_REST.search(q) and not re.search("통장|잔액|잔고|현금", q)  # What is left of the tax, not of the money.
    rest = rest or _TAX_DUE.search(q) and not re.search("통장|잔액|잔고|현금|모자|부족|남[아은았]|있[어나]", q)
    # The learned part may guess profit for a short question; only a word for another figure makes it one.
    if not rest and not (learned == "wages" and _OWN_TAX.search(q)) and (learned in ("balance", "forecast", "shortfall", "wages", "card_bill", "social_insurance", "top_party", "largest")
                     or learned == "profit" and _EXCEPT.search(q)  # What is left after costs and taxes.
                     or side not in ("", "paid", "payable", "corporate_tax", "vat")):
        return (), False, False
    unpaid = bool(rest or _UNPAID.search(q) or _TAX_WHEN.search(q) and not re.search(_SPENT, q) or "다냈" in q)
    paid = bool(re.search(_SPENT, _UNPAID.sub("", q)))
    if named := _OWN_TAX.search(q):
        names = ("법인지방소득세",) if "지방소득세" in named[0] else ("원천세",)
    elif "법인세" in q:
        # What it will be is a question of its own; what of it is paid or must be paid is one about the table.
        both = q.count("법인세") > 1 or "다냈" in q
        names = ("법인세", "법인지방소득세") if paid and (both or not unpaid) or rest or _MUST_PAY.search(q) else ()
        paid = paid and (both or not unpaid)
    elif re.search(_WORDS["vat"], q):
        # A quarter's own answer also says whether it is paid.
        names = ("부가세",) if rest and learned != "vat_due" or unpaid and re.search("월(?!급)|달|작년|지난해", q) and not re.search("분기|반기", q) else ()
    else:
        names = TAXES if "세금" in q else ()
    return names, paid or not unpaid, unpaid or not paid


def read_by_words(phrase: str) -> str:
    """The word rules' own reading, in the names the learned part uses."""
    intent, _, use = _parse(phrase)
    return _as_learned(intent, use)


def _paid_by(books: Row, as_of: date) -> dict[str, set[str]]:
    """The invoices that each bank row paid, as the balances on the page read it."""
    owed, paid = cash_forecast._balances(cash_forecast._snapshot(books, as_of), as_of), defaultdict(set)
    for side in ("receivable", "payable"):
        for line in (i for p in owed[side]["parties"] for i in p["invoices"]):
            for p in line["payments"]:
                paid[p["id"]].add(line["id"])
    return paid


def _parties(snapshot: Row, books: Row, facts: list[Row], as_of: date) -> tuple[Directory, dict[str, str]]:
    directory = Directory(books["transactions"], books["identities"])
    openings = {f["id"]: directory.add(f["party"], None) for f in snapshot["facts"] if f["type"] == "opening_balance" and f["balance_type"] in ("receivable", "payable")}
    # All known companies come first: a transfer in March belongs to the same one whichever month is asked about.
    keys = {t["id"]: directory.add(t["counterparty"], books["identities"].get(t["id"])) for t in books["transactions"]
            if t["kind"] == "invoice" and t.get("state") != "CANCELLED"} | openings
    # Everybody is looked up before a name that nobody knows is added, or it would be found as a company of its own.
    paid: dict[str, set[str]] = {}
    found = {t["id"]: directory.find(t["party"], snapshot["identities"].get(t["id"])) for t in snapshot["bank"]}
    for t in snapshot["bank"]:
        matches = found[t["id"]]
        if len(matches) > 1:  # Money that the balances gave to one of them, by its amount, is that one's here too.
            paid = paid or _paid_by(books, as_of)
            bills = [i for i in sorted(paid.get(t["id"], ())) if i in keys]
            matches = sorted({keys[i] for i in bills}) or matches
            t["ids"] = [t["id"], *bills]
        keys[t["id"]] = matches[0] if len(matches) == 1 else directory.add(t["party"], None)
    billed = owner_facts.invoiced(facts, books["transactions"], books["identities"], books["allocations"])
    for f in facts:
        # Told work belongs to the company that was billed for it, else to exactly the name that was told.
        same = [keys[ident] for ident, _, _ in billed.get(f["id"], [])] or directory.exact(f["party"])
        keys[f["id"]] = same[0] if same else directory.add(f["party"], None)
    return directory, keys


def answer(question: str, books: Row, as_of: date, meant: str | None = None) -> Row:
    """Resolve a single question; never widen an unknown filter to all parties."""
    spoken, question = question, heard(question)
    question = _LEGAL.sub(" ", question).replace("원천징수세", "원천세")
    q = re.sub(r"[\s?!？!,~]+", "", question.lower())
    intent, period = "", None

    def stop(reason: str, status: str = "unknown", options: list[str] = []) -> Row:
        return dict(status=status, text=reason, figures=[], period=period, intent=intent, reason=reason,
                    options=[dict(intent=i, label=LABELS[i]) for i in options])

    if _BLOCK.search(q) or _ORDER.search(q):
        return stop("우리 회사 장부의 금액만 조회할 수 있어요.", "refused")
    # Next year's tax is known before the year begins: it is due in it, on this one.
    coming = bool("내년" in q and re.search(_ANY_TAX, q) and _MUST_PAY.search(q))
    if coming:
        question = question.replace("내년", "", 1)
        if coming := not re.search(r"내년\d{1,2}월", q):  # With a month the date says it.
            q = q.replace("내년", "", 1)
    try:
        q = _with_years(q, as_of)
        phrase, start, end = _period(q, as_of)
    except ValueError:
        return stop("날짜를 다시 확인해 주세요. 올해와 작년만 물어보실 수 있어요.")
    if start > end:
        return stop("아직 기록되지 않은 기간의 금액은 알 수 없어요.")
    if start.year < as_of.year - 1:
        return stop("올해와 작년만 물어보실 수 있어요.")
    if any(t.get("currency", "KRW") != "KRW" for t in books["transactions"] if t["event_date"] <= as_of.isoformat() and t.get("state") != "CANCELLED"):
        return stop("원화 거래만 조회할 수 있어요.")
    books = provisional.as_known(books, as_of)
    facts = [f for f in books["facts"] if f["state"] in ("ACTIVE", "SETTLED") and f["type"] in owner_facts.DIRECTIONS]
    asked = start, end
    whole_year = end == as_of and start == as_of.replace(month=1, day=1)
    snap = cash_forecast._snapshot(books, min(end, as_of) if start <= as_of else as_of)
    directory, keys = _parties(snap, books, facts, as_of)
    called = {n for k in directory.label for n in directory.names[k] | directory.people[k] | {trade_name(directory.label[k])}}
    for word in question.split():
        bare = _PARTICLE.sub("", re.sub(r"[^가-힣]", "", word))
        # A slip of one letter, unless a company really has that name.
        if not known_word(bare) and not any(bare in n for n in called) and (right := _one_letter_off(bare)):
            question, phrase = question.replace(bare, right, 1), phrase.replace(bare, right, 1)
    chosen, stranger, passed = _who(question, directory)
    chosen = {k for k in chosen if not _OWN_TAX.search(directory.label[k])}  # Tax the owner told of is no company.
    left_in = ""
    if question != spoken and (cut := _CONTRAST.search(spoken)):
        named, unknown, unread = _who(cut[1], directory)
        if named - chosen:
            return stop("한 거래처를 빼고 계산하는 것은 아직 못 해요. 전체 금액이나 한 거래처를 물어봐 주세요.")
        left_in = unknown or unread
    intent, side, use_name = _parse(phrase)
    by_words = read_by_words(phrase)
    # Names are hidden before the question is read, so a company called after a money word changes nothing.
    masked = _masked(question, directory, chosen)
    if chosen and "{party}" not in masked:
        # The company was called by a part of its name.
        called = {n for k in chosen for n in directory.names[k] | directory.people[k] | {trade_name(directory.label[k])}}
        short = next((s for w in question.split() if len(s := _PARTICLE.sub("", trade_name(w))) > 1 and any(s in n for n in called)), "")
        masked = masked.replace(short, "{party}", 1) if short else masked
    if slip := _misspelt(phrase):
        masked = masked.replace(*slip, 1)
    sides = {"in" if t["direction"] in ("sale", "receipt") else "out" for t in snap["transactions"] if keys[t["id"]] in chosen}
    if meant in LABELS:
        learned, options = meant, []
    else:
        learned, options = understand(masked, by_words, sides.pop() if len(sides) == 1 else None)
    if not meant and (_BARE_TAX.fullmatch(q) or _TAX_WHEN.search(q) and not re.search(_SPENT, q)):
        learned, options = "payable" if _TAX_WHEN.search(q) else "paid", []  # Too short for the learned part, but clear.
    if set(options) == {"balance", "forecast"}:
        learned, options = "balance", []  # The day asked about decides between the two.
    if learned in ("refuse", "outside") or learned is None and not options:
        return stop("우리 회사 장부의 금액만 조회할 수 있어요.", "refused")
    # A sum of everything is not the answer to a question about a part of it, so that is said before any total.
    if (_two_figures(question) or _TAX_BESIDE.search(question) and learned not in ("shortfall", "forecast", "balance")) and not meant:
        return stop("한 번에 한 가지 금액씩 물어봐 주세요.")
    if _TWO_SPANS.search(question) or _TWO_YEARS_OF_TAX.search(question) or _BESIDE.search(question) or _two_periods(question):  # Two periods, joined by a word or only side by side.
        return stop("한 번에 한 기간씩 물어봐 주세요.")
    printed = lambda t: " ".join([t["counterparty"], t["party"], *(snap["identities"].get(t["id"], {}).get("names") or [])]).lower()
    card_rows = [t for t in snap["bank"] if (t.get("bank_nature") or {}).get("value") in ("card_bill", "card_refund")]
    issuers, every_card = {}, ""
    for said in _ISSUER.findall(question):
        brand = _BRAND.get(said.lower(), said)
        theirs = {t["id"] for t in card_rows if any(name in printed(t) for name in (brand, *(k for k, v in _BRAND.items() if v == brand)))}
        # 'Our card' and 'company card' are also plain words, so they name an issuer only if the books know it.
        words = question.split()
        if theirs and said + "카드" in question or brand not in ("우리", "기업") or len(words) > 1 and any(w.startswith(said + "카드") for w in words):
            issuers[brand] = theirs
            masked = re.sub(re.escape(said) + r"(?=\s?카드)", "", masked)
        elif said + "카드" in question:
            every_card = f" {brand}카드 대금은 장부에 없어서 회사의 카드 대금 전체입니다."
    if len(issuers) > 1:
        return stop("한 번에 한 카드사씩 물어봐 주세요.")
    issuer, issued = next(iter(issuers.items()), ("", set()))
    if issuer and not meant and learned in ("payable", "purchases", "paid"):
        learned = "card_bill"  # What a card company was paid.
    if issuer and not issued:
        return stop(f"{issuer}카드 대금은 장부에 없어요.")
    chance, telling = partial(_OWN_TAX.sub("부가세", re.sub("(?:체납|(?<!이)미납)된?", "남은", masked)))  # The books hold these taxes too.
    word = stranger or passed or (telling[0] if telling else "")
    caution = "" if chance < DOUBT else f" '{word}'만 따로 본 금액이 아닙니다." if word else " 특정 용도나 거래처만 따로 본 금액이 아닙니다."
    beside, joined = _beside(masked, called) if len(chosen) == 1 else ("", False)
    if joined:
        return stop(f"'{beside}'은(는) 장부에서 찾지 못했어요. 한 번에 한 거래처씩 물어봐 주세요.")
    if beside:
        caution = f" '{beside}'은(는) 반영하지 않았습니다."
    if left_in:
        caution = f" '{left_in}'은(는) 장부에서 찾지 못해 빼지 않았습니다."
    caution += every_card
    # A name of the books with more attached is another company, and its neighbour's figure would be a wrong answer.
    if (chance >= PART or any(len(n) > 2 and n in stranger for n in called)) and not meant:
        only = f"'{word}'만" if word else "일부만"
        return stop(f"{only} 따로 계산하지는 못해요. 회사 전체 금액으로 볼까요?", "unsure", options or [learned])
    taxes, taxes_were, taxes_left = _taxes_asked(q, learned, side) if not meant and not chosen else ((), False, False)
    if taxes:
        learned = by_words = intent = "taxes"
    elif options:
        return stop("어느 쪽을 물어보셨나요?", "unsure", options)
    if learned == "vat_paid" and by_words == "vat_due" and (quarter := _PART.search(q)) and not quarter[2]:
        learned = "vat_due"  # The answer for one quarter also says whether it is paid.
    if learned == "paid" and by_words in _MEANS and by_words != "vat_due":
        learned = by_words  # The word for what was paid is narrower than money going out.
    if _VAGUE.search(phrase):
        return stop("기간을 날짜나 달로 알려 주세요.")
    if _EXCEPT.search(q) and learned != "profit":
        return stop("무엇을 빼고 계산하는 것은 아직 못 해요. 전체 금액이나 한 거래처를 물어봐 주세요.")
    if intent in ("largest", "top_party") and re.search("가장|(?<!결)제일|최대|1위|최고", q) and learned not in ("refuse", "outside"):
        learned = by_words = intent  # The largest of a use, not its sum.
    if learned != by_words or not intent:
        intent, side, use_name = _MEANS.get(learned, (learned, side if learned in ("top_party", "largest") else learned, use_name if learned in ("top_party", "largest") else ""))
    if not intent:
        return stop("어떤 장부 금액을 찾으시나요?")
    if taxes and asked[0] > as_of and not re.search(_SPENT, q):
        taxes_were, taxes_left = False, True  # A month to come has only what falls due in it.
    part_of_year = bool(_PART_OF_YEAR.search(q)) or not whole_year  # In January the month so far is also the year so far.
    if taxes_were and part_of_year and not _UNPAID.search(q):
        taxes_left = False  # What is ahead is as of today, not of a month or a year that was asked about.
    if intent == "vat" or taxes and not taxes_were:
        # Tax still to pay does not depend on the month it is paid in.
        start, end = as_of if taxes else as_of.replace(month=1, day=1), as_of
    if intent == "balance" and end > as_of:
        intent = "forecast"
    if intent in ("shortfall", "forecast") and end <= as_of:
        end = as_of + timedelta(days=30)
    if intent in ("forecast", "shortfall"):
        start = as_of
        if not 0 <= (end - start).days <= 366:
            return stop("앞으로 366일 안의 날짜를 알려 주세요.")
    elif end > as_of:
        return stop("아직 기록되지 않은 기간의 금액은 알 수 없어요.")
    elif intent in ("balance", "receivable", "payable"):
        start = end
    period = dict(start=start.isoformat(), end=end.isoformat())
    # No record is not a zero. In a year whose books were kept, a month without a sale is one.
    # A record of a later year says nothing about this one.
    begun = {k: [d for d in days if d[:4] <= str(max(end, as_of).year)] for k, days in recorded(books, as_of, intent).items()}
    if intent == "vat" and not books["card_uses"] and not any(t["kind"] == "invoice" and t.get("state") != "CANCELLED" for t in books["transactions"]):
        return stop("계산서와 카드 기록이 아직 없어서 부가세를 알 수 없어요.")
    needs = (["매출", "매입", "통장"] if intent in ("profit", "corporate_tax") or taxes and not taxes_were else ["매출", "매입"] if intent == "vat"
             else ["매입"] if intent == "payable" or side == "purchases" else ["매출"] if intent == "receivable" or side == "sales" or intent == "top_party" and not use_name and side != "paid"
             else ["통장"] if intent not in ("balance", "forecast", "shortfall") else [])
    if len(needs) == 1 and not begun[needs[0]]:
        return stop(f"{needs[0]} 기록이 아직 없어서 금액을 알 수 없어요.")
    if needs and not any(begun[k] for k in (*needs, "카드")):
        return stop("장부에 아직 기록이 없어요.")
    if needs and not any(begun[k] for k in needs) and asked[1].isoformat() < min(begun["카드"]):
        return stop(f"카드 기록은 {min(begun['카드'])}부터 있어서 그 전의 금액은 알 수 없어요.")
    # What is ahead is of today, whichever month it falls due in.
    until, opened = (as_of if taxes and not taxes_were else asked[1]).isoformat(), min((min(days) for days in begun.values() if days), default="")
    first, kind = max(((min(begun[k]), k) for k in needs if begun[k]), default=("", ""))
    for k in needs:
        if begun[k] and until < (since := min(begun[k])) and (k == "통장" or intent in ("receivable", "payable") or until < opened or until[:4] < since[:4]):
            return stop(f"{k} 기록은 {since}부터 있어서 그 전의 금액은 알 수 없어요.")
    if str(start.year) < first[:4]:
        caution += f" {kind} 기록은 {first}부터 있습니다."

    def show(label: str, amount: int | None, ids: list[str], reason: str | None = None) -> Row:
        if amount is None:
            return stop(reason or "금액을 확인할 자료가 부족해요.")
        span = f"{start}~{end}" if start != end else f"{end} 기준"
        figure = dict(label=label, amount=amount, ids=sorted(set(ids)))
        whole = "회사 전체 " if intent in SPLIT and not chosen else ""
        return dict(status="answered", text=f"{span} {whole}{label}: {amount:,}원입니다.{caution}",
                    figures=[figure], period=period, intent=intent, reason=None)

    if _several(directory, chosen):
        labels = [directory.label[k] for k in chosen]
        names = ", ".join(sorted(directory.label[k] + (f"(사업자번호 끝자리 {k[-4:]})" if labels.count(directory.label[k]) > 1 else "") for k in chosen)[:4])
        return stop(f"거래처가 여러 곳이에요. 어느 곳인가요? {names}")
    if chosen and intent in ("profit", "vat", "corporate_tax", "balance", "forecast", "shortfall"):
        return stop("이 금액은 거래처별로 나눌 수 없어요.")
    party = directory.label[min(chosen)] if chosen else ""
    if intent in ("balance", "forecast", "shortfall"):
        if intent == "balance":
            point = cash_forecast._cash(snap, end)
        else:
            view = cash_forecast.outlook(books, as_of, max(1, (end - as_of).days), tax_schedule(books, as_of, settled=True))
            if not view["points"]:
                return stop(view["reason"])
            point, gap = view["points"][-1], view["shortfall"]
            if intent == "shortfall":
                if gap:
                    return show(gap["date"] + " 첫 부족액(알려진 일정 기준)", gap["amount"], gap["ids"])
                if view["uncertain"]:
                    return stop("모자라는지 아직 알 수 없어요. " + view["uncertain"])
                known = [x for i in view["known"] for x in i["ids"]]
                shown = show("부족액(알려진 일정 기준)", 0, [*view["start"]["ids"], *view["carried"], *known])
                if debts := view["unplanned"]:  # Nothing is short only because nobody said when these are paid.
                    left = debts["left_now"]
                    shown["text"] += f" 다만 지급일을 모르는 줄 돈 {debts['amount']:,}원은 넣지 않았습니다. 지금 통장으로 모두 내면 {abs(left):,}원 {'모자랍니다' if left < 0 else '남습니다'}."
                return shown
            shown = show("예상 잔액", point["likely"], point["ids"], point["reason"])
            if shown["status"] != "answered":
                return shown
            known = [x for i in view["known"] if i["date"] <= point["date"] for x in i["ids"]]
            if point["low"] is not None:
                shown["text"] += f" 보통 {point['low']:,}원에서 {point['high']:,}원 사이입니다."
            plain = view["start"]["balance"] + point["planned"]
            if view["known"] and plain != point["likely"]:
                shown["figures"].append(dict(label="알려진 일정만 반영한 잔액", amount=plain, ids=sorted({*view["start"]["ids"], *view["carried"], *known})))
                shown["text"] += f" 알려진 일정만 넣으면 {plain:,}원입니다."
            return shown
        return show("잔액", point["balance"], point["ids"], point["reason"])
    if intent in ("receivable", "payable"):
        parties = cash_forecast._balances(snap, end)[intent]["parties"]
        selected = [p for p in parties if not chosen or p["key"] in chosen or trade_name(p["party"]) == trade_name(party)]
        total_owed = sum(p["total"] for p in selected)
        # What is still open explains a balance; a settled account is explained by the bills and payments that closed it.
        ids = [x for p in selected for i in p["invoices"] if i["open"] or not total_owed for r in [i, *i["payments"]] for x in [r["id"], *r.get("via", ()), *r.get("why", ())]]
        told = [x for x in told_beside(books, as_of)[intent] if not chosen or keys.get(x[0]) in chosen] if end == as_of else []
        if told:
            amount = sum(x[1] for x in told)
            caution += (f" 계산서를 아직 끊지 않은 매출 {amount:,}원은 넣지 않은 금액입니다." if intent == "receivable"
                        else f" 계산서가 오지 않은 비용 {amount:,}원은 넣지 않은 금액입니다.")
            ids += [i for ident, _, bills in told for i in (ident, *bills)]
        return show(f"{party} {'받을 돈' if intent == 'receivable' else '줄 돈'}".strip(), total_owed, ids)
    if not taxes and not snap["transactions"] and not snap["facts"] and not facts and not books["card_uses"]:
        return stop("장부에 아직 기록이 없어요.")
    if intent == "vat":
        named = _PART.search(q)
        if named and not named[2]:
            begin, close = _part(named, as_of)
            if re.search("부터|까지", q):
                begin, close = asked
            if begin > as_of:
                return stop("아직 시작하지 않은 분기예요.")
            if begin.year != close.year:
                return stop("부가세는 한 해씩 물어봐 주세요.")
            start, end = begin, min(close, as_of)
            period.update(start=start.isoformat(), end=end.isoformat())
            report = provisional.statement(books, date(begin.year, 1, 1), min(as_of, date(begin.year, 12, 31)), as_of)
            shown = None
            for number in range((begin.month + 2) // 3, (end.month + 2) // 3 + 1):
                part = next(x for x in report["vat"]["quarters"] if x["label"] == f"{begin.year}Q{number}")
                state = "이미 낸 분기라 더 낼 돈" if part["settled"] else "이미 돌려받은 분기라 더 받을 돈" if part.get("refunded") else "낼 돈" if part["due"] >= 0 else "돌려받을 돈"
                one = show(f"{begin.year}년 {number}분기 부가세 {state}", abs(part["due"]), [*part["ids"], *part["closed_by"]])
                if shown:  # Each quarter is filed by itself, so there is no sum.
                    shown["figures"] += one["figures"]
                    shown["text"] += f" {number}분기는 {state} {abs(part['due']):,}원입니다."
                shown = shown or one
            return shown
        dues = vat_dues(books, as_of)
        if dues:
            late = lambda q: q["due_on"] < (as_of - timedelta(30)).isoformat()
            shown = show("납부일이 지난 부가세" if late(dues[0]) else f"{dues[0]['due_on']}까지 낼 부가세", dues[0]["due"], dues[0]["ids"])
            for q in dues[1:]:
                shown["figures"].append(dict(label=f"{q['due_on']}까지 낼 부가세", amount=q["due"], ids=sorted(set(q["ids"]))))
                shown["text"] += f" {q['due_on']}까지{'였던' if late(q) else '는'} {q['due']:,}원이 더 있습니다."
            return shown
    if taxes:
        paid, ahead = taxes_paid(snap, period["start"]), []
        if taxes_were and period["start"] < (opened := _opened(books)):
            caution += f" 장부는 {opened}부터라서 그 전에 낸 세금은 다 들어 있지 않습니다."
        schedule = tax_schedule(books, as_of, settled=True, late=True) if taxes_left or paid["그 밖의 세금"] else []
        paid = named_as_scheduled(paid, schedule)
        unsaid = sum(t["gross"] for t in taxes_unanswered(snap, period["start"], {t["id"] for rows in paid.values() for t in rows}))
        if unsaid:
            caution += f" 세금으로 보이지만 용도를 아직 답하지 않으신 출금 {unsaid:,}원은 낸 세금에 넣지 않았습니다."
        paid = {name: rows for name, rows in paid.items() if name in taxes}
        if taxes_left:
            ahead = [dict(name=TAXES[-1], due=None, due_on=None, year=None, ids=[])] if taxes == TAXES[-1:] else [t for t in taxes_ahead(books, as_of, schedule, [*vat_dues(books, as_of), *vat_back(books, as_of)]) if t["name"] in taxes]
        called = "세금" if len(taxes) > 2 else "법인세(지방세 포함)" if len(taxes) == 2 else taxes[0]
        parts, sum_of = [], lambda rows: sum(strict_money(t["gross"]) for t in rows)
        if taxes_were:
            parts.append(show("낸 " + called, sum(map(sum_of, paid.values())), [t["id"] for rows in paid.values() for t in rows]))
            each = [(name, rows) for name, rows in paid.items() if rows]
            if len(each) > 1:
                parts[0]["figures"] += [dict(label="낸 " + name, amount=sum_of(rows), ids=sorted(t["id"] for t in rows)) for name, rows in each]
                parts[0]["text"] += " " + ", ".join(f"{name} {sum_of(rows):,}원" for name, rows in each) + "입니다."
        if taxes_left:
            when_due, undated = "앞으로", ""
            law = provisional.LAW[max(provisional.LAW)]  # A tax not known yet still has its day.
            unknown_day = lambda t: date(t["year"] + 1, *law["법인세법 §60" if t["name"] == "법인세" else "지방세법 §103의23"]) if t.get("year") else None
            days = lambda t: date.fromisoformat(t["due_on"]) if t["due_on"] else unknown_day(t)
            window = _due_window(q, asked, as_of, coming) if _UNPAID.search(q) or asked[0] > as_of else None
            if not taxes_were and (window or (_UNPAID.search(q) or asked[0] > as_of) and _PART_OF_YEAR.search(q)):  # What falls due in the time asked about.
                undated = "".join(f" {t['name']} {t['due']:,}원은 기한이 적혀 있지 않아 넣지 않았습니다." for t in ahead if t["due"] and not t["due_on"])
                nothing, ahead = [t for t in ahead if t["due"] is None and not days(t)], [t for t in ahead if days(t)]
                if window and asked[1].year < as_of.year and not _PART_OF_YEAR.search(q) and not re.search("낼|내야|납부할|납부해야", q):
                    # What is left of last year is the tax on that year, though it falls due in this one.
                    when_due, ahead = f"{asked[0].year}년분으로 남은", [t for t in ahead if (t["year"] if t["due"] is None else t["of"]) == asked[0].year]
                elif window:
                    when_due, ahead = window[0], [t for t in ahead if window[1] <= days(t) <= window[2]]
                else:  # April is the nearest April with something to pay.
                    when_due, ahead = f"{asked[0].month}월에", [t for t in ahead if days(t).month == asked[0].month]
                    near = min((abs(days(t) - as_of), days(t).year) for t in ahead)[1] if ahead else 0
                    ahead = [t for t in ahead if days(t).year == near]
                ahead += nothing
            owed, total_due = [t for t in ahead if (t["due"] or 0) > 0], tax_total(ahead)
            left = show(f"{when_due} {'' if when_due.endswith('남은') else '낼 '}{called}", total_due, [i for t in owed for i in t["ids"]], f"앞으로 낼 {called} 금액은 아직 계산할 수 없어요.")
            if total_due is None:
                return dict(parts[0], text=parts[0]["text"] + " " + left["text"]) if parts else left
            if parts:  # The period is of what was paid; what is ahead is as of today.
                left["text"] = f"앞으로 낼 {called}: {left['figures'][0]['amount']:,}원입니다."
            when = lambda t: t["due_on"] + "까지" if t["due_on"] else "장부에 적어 둔 예상 금액"
            if len(taxes) > 1 and owed:
                left["text"] += " " + ", ".join(f"{t['name']} {t['due']:,}원({when(t)})" for t in owed) + "입니다."
            elif owed:
                left["text"] += " " + ", ".join(map(when, owed)) + "입니다."
            left["text"] += "".join(f" 돌려받을 {t['name']} {-t['due']:,}원은 빼지 않았습니다." for t in ahead if (t["due"] or 0) < 0)
            left["text"] += "".join(f" {f'{year}년 ' if year else ''}{', '.join(t['name'] for t in ahead if t['due'] is None and t['year'] == year)}는 아직 계산할 수 없어 넣지 않았습니다."
                                    for year in dict.fromkeys(t["year"] for t in ahead if t["due"] is None))
            if any(t["name"] != "원천세" for t in owed):
                left["text"] += " 신고 전 예상 금액입니다."
            left["text"] += undated
            parts.append(left)
        return dict(parts[0], text=" ".join(p["text"] for p in parts), figures=[f for p in parts for f in p["figures"]])
    if intent == "corporate_tax" and start.year != end.year:
        return stop("법인세는 한 해씩 물어봐 주세요.")
    if intent == "profit" and start.year != end.year:
        years = [provisional.statement(books, max(start, date(y, 1, 1)), min(end, date(y, 12, 31)), as_of) for y in range(start.year, end.year + 1)]
        return show("이익", sum(r["profit"] for r in years), [i for r in years for i in r["ids"]])
    if intent in ("profit", "vat", "corporate_tax"):
        if intent != "vat" and whole_year:
            # The year so far plus what the owner said is still to come this year.
            end = as_of.replace(month=12, day=31)
            period["end"] = end.isoformat()
        report = provisional.statement(books, start, end, max(end, as_of))
        if intent == "profit":
            return show("이익", report["profit"], report["ids"])
        tax = report[intent]
        if intent == "vat":
            return show("부가세", tax["due"], [*tax["ids"], *last_filing(books, as_of)])
        return show("법인세(지방세 포함)", tax["total"], tax["ids"], tax.get("reason"))
    if intent in ("largest", "top_party") and not use_name and re.search("부가세|부가가치세", q):
        use_name = "부가세"
    ranked_use = intent in ("largest", "top_party") and bool(use_name or issuer)
    if ranked_use:
        side, use_name = "paid", use_name or "카드"
    directions = {"sales": "sale", "purchases": "purchase", "paid": "payment", "received": "receipt"}
    direction = directions.get(side, "sale" if intent == "top_party" else "")
    if direction == "sale" and not re.search("계산서|발행|끊", q):
        # One source for the company, a customer and a ranking: work told without an invoice counts in all of them.
        rows = [dict(id=e.get("of") or e["id"], ids=e["ids"], direction="sale", event_date=e["date"], net=e["amount"]) for y in range(start.year, end.year + 1)
                for e in provisional.statement(books, max(start, date(y, 1, 1)), min(end, date(y, 12, 31)), max(end, as_of))["entries"]
                if e["code"] == "revenue" and (not chosen or keys[e.get("of") or e["id"]] in chosen)]
    else:
        rows = [t for t in snap["transactions"] if t["event_date"] >= period["start"]
                and (not chosen or keys[t["id"]] in chosen)
                and (t["direction"] == direction if direction else t["kind"] == "bank")]
    if intent == "use" or ranked_use:
        use = "vat" if use_name == "부가세" else _USES[use_name]
        wanted = _SEVERAL.get(use, (use,))
        rows = [t for t in rows if t["direction"] == "payment" and
                {(t.get("bank_nature") or {}).get("value"), (t.get("bank_nature") or {}).get("kind")} & set(wanted)]
        if use != "bank_fee":  # Without the bank's fee; and money a person gave to an invoice is no tax.
            linked = {a["bank_id"] for a in snap["allocations"]} if use in ("vat", "other_tax", "withholding_tax") else set()
            rows = [dict(t, gross=t["gross"] - t.get("bank_fee", 0)) for t in rows if t["id"] not in linked]
        if use == "bank_fee":  # Also the fees inside other transfers, as the page counts them.
            banks = {t["id"]: t for t in snap["transactions"] if t["kind"] == "bank"}
            rows = [dict(id=e["id"], ids=e["ids"], direction="payment", event_date=e["date"], gross=e["amount"]) for y in range(start.year, end.year + 1)
                    for e in provisional.statement(books, max(start, date(y, 1, 1)), min(end, date(y, 12, 31)), max(end, as_of))["entries"]
                    if e["code"] == "commission_expense" and e["id"] in banks and (not chosen or keys[e["id"]] in chosen)
                    and ((banks[e["id"]].get("bank_nature") or {}).get("value") == "bank_fee" or provisional._kind(banks[e["id"]]) != "commission_expense")]
        if use == "card_bill" and issuer:
            rows = [t for t in rows if t["id"] in issued]
            use_name = issuer + "카드"
    field = "net" if direction in ("sale", "purchase") else "gross"
    label = {"sale": "매출", "purchase": "매입", "payment": "출금", "receipt": "입금"}.get(direction, "지출")

    def total(group: list[Row]) -> int:
        return sum(-strict_money(-t[field]) if t[field] < 0 else strict_money(t[field]) for t in group)

    if intent in ("top_party", "largest"):
        if not rows:
            return stop("해당 기간에 비교할 거래가 없어요.")
        groups = defaultdict(list)
        for t in rows:
            groups[keys[t["id"]] if intent == "top_party" else t["id"]].append(t)
        rows = max(groups.values(), key=total)
        party = directory.label[keys[rows[0]["id"]]]
        if not direction:
            label = "입금" if rows[0]["direction"] == "receipt" else "출금"
        if intent == "largest":
            label = f"{rows[0]['event_date']} {label}"
    shown = show(" ".join(dict.fromkeys(x for x in (party, ("4대 보험" if _USES.get(use_name) == "social_insurance" else use_name) if intent == "use" else "", label) if x)), total(rows), [i for t in rows for i in t.get("ids", [t["id"]])])
    if intent == "use" and len(wanted) > 1:
        names = PAYMENTS | {"insurance": "그 밖의 보험료"}
        shares = {names[w]: [t for t in rows if (t.get("bank_nature") or {}).get("value") == w] for w in wanted}
        shown["figures"] += [dict(label=name, amount=total(own), ids=[t["id"] for t in own]) for name, own in shares.items()]
        shown["text"] += " " + ", ".join(f"{name} {total(own):,}원" for name, own in shares.items())
    return shown
