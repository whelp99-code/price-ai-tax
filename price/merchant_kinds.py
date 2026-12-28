"""Provisional expense hints, not a determination of business purpose."""
import re

from .bank_entries import trade_name

# Names every Korean company meets. The registered industry of these says little about the purchase.
_BRANDS = {
    "travel_expense": ("티머니", "이동의즐거움", "카카오모빌리티", "코레일유통", "쏘카"),
    "vehicle_expense": ("하이패스", "도로공사"),
    "welfare_expense": ("맥도날드", "케이에프씨", "버거킹", "비케이알", "써브웨이", "스타벅스", "에스씨케이컴퍼니", "메가엠지씨", "컴포즈커피",
                        "이디야", "투썸", "빽다방", "텐퍼센트", "파리바게", "뚜레쥬르", "샐러디", "본죽", "홍콩반점", "롯데지알에스",
                        "씨유", "지에스25", "GS25", "이마트24", "세븐일레븐", "코리아세븐"),
    "supplies_expense": ("다이소", "이마트", "홈플러스", "쿠팡", "프린트카페"),
    "commission_expense": ("OPENAI", "ANTHROPIC", "GITHUB", "GOOGLE", "MICROSOFT", "ADOBE", "AWS"),
}
_HINTS = {
    "vehicle_expense": ("주유", "석유", "윤활유", "유화", "자동차정비", "세차", "주차", "파킹", "충전소", "전기차충전", "하이패스"),
    "travel_expense": ("택시", "철도", "고속버스", "시외버스", "항공", "숙박", "호텔", "모텔", "KTX", "SRT", "렌터카"),
    "supplies_expense": ("문구", "사무용품", "사무소모품", "복사업", "생활용품", "종합소매", "대형할인점", "백화점", "컴퓨터소매"),
    "communication_expense": ("이동통신", "유선통신", "우편", "우정사업", "소포", "택배", "통신요금"),
    "welfare_expense": ("음식", "식당", "한식", "중식", "일식", "양식", "분식", "커피", "카페", "제과", "베이커리", "편의점", "휴게소", "빵",
                        "국밥", "칼국수", "순대", "김밥", "치킨", "피자", "곱창", "갈비", "족발", "보쌈", "초밥", "돈까스", "국수", "만두", "식육"),
    "commission_expense": ("소프트웨어", "SOFTWARE", "클라우드", "호스팅", "SAAS"),
    "insurance_expense": ("손해보험", "자동차보험"),
}
# An agency stands between the buyer and the shop, so nothing is known about the purchase.
_AGENCY = re.compile("결제대행|전자금융|선불전자|전자화폐|부가통신|여신전문|금융지원|간편결제|페이먼츠|페이$|카카오페이|네이버파이낸셜|이니시스|케이씨피|"
                     "정보통신$|갤럭시아|섹타나인|PG사")
_UMBRELLA = re.compile("숙박및음식점업|운수및창고업|정보통신업")
PRIVATE = re.compile("유흥|주점|노래|나이트|룸살롱|단란|안마|마사지|욕탕|사우나|병원|의원|의료|보건|피부|성형|약국|화장품|귀금속|골프|오락")


_NIGHT = re.compile("유흥|주점|노래|나이트|룸살롱|단란")


def nightlife(*texts: str | None) -> bool:
    return bool(_NIGHT.search("|".join(trade_name(t) for t in texts)))


def private(*texts: str | None) -> bool:
    """Places whose purpose the owner has to say."""
    return bool(PRIVATE.search("|".join(trade_name(t) for t in texts)))


def _hint(table: dict[str, tuple[str, ...]], text: str) -> str | None:
    """The longest hint wins, so a convenience chain is not read as the supermarket it is named after."""
    found = sorted(((len(h), code) for code, hints in table.items() for h in hints if h in text), reverse=True)
    best = {code for size, code in found if size == found[0][0]}
    return best.pop() if len(best) == 1 else None


def kind_of(name: str | None, industry: str | None, *, fallback: str | None = None) -> str | None:
    """A known brand, then the registered industry, then the shop name. Conflicts stay unknown."""
    texts = [trade_name(t) for t in (industry, name, fallback)]
    if private(*texts):
        return None
    brand = _hint(_BRANDS, texts[1] or texts[2])
    if brand or any(map(_AGENCY.search, texts)):
        return brand
    # An umbrella class covers two kinds, so only what follows it counts.
    for text in (_UMBRELLA.sub("", texts[0]), *texts[1:]):
        codes = {code for code, hints in _HINTS.items() if any(h in text for h in hints)}
        if codes:
            return codes.pop() if len(codes) == 1 else _hint(_HINTS, text)
    return None
