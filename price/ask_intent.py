"""What a spoken Korean question asks for, learned from written examples on this computer.

The examples are synthetic and nothing is sent anywhere. scripts/train_ask_intent.py turns
ask_examples.jsonl into ask_weights.json.gz. A close call is asked back instead of guessed.
"""
import gzip
import json
import re
from array import array
from base64 import b64decode
from functools import cache
from math import exp, sqrt
from pathlib import Path

from .ask_scope import familiar

HERE = Path(__file__).parent
EXAMPLES, WEIGHTS = HERE / "ask_examples.jsonl", HERE / "ask_weights.json.gz"
SURE = 0.4             # Leaving one style of examples out: 96% answered at once, 95% of them right.
LABELS = {
    "balance": "지금 통장 잔액", "receivable": "아직 받을 돈", "payable": "아직 줄 돈", "sales": "매출", "purchases": "매입",
    "received": "통장에 들어온 돈", "paid": "통장에서 나간 돈", "wages": "나간 급여", "card_bill": "나간 카드 대금",
    "social_insurance": "나간 4대 보험료", "vat_paid": "이미 낸 부가세", "vat_due": "앞으로 낼 부가세", "corporate_tax": "올해 법인세",
    "profit": "올해 이익", "forecast": "앞으로의 통장 잔액", "shortfall": "돈이 모자라는 날", "top_party": "가장 큰 거래처", "largest": "가장 큰 거래",
}
# Who acts on whom is told by the particle: a customer gives, or is given to.
_PARTY = re.compile(r"\{party\}\s*(?:측|쪽|네|사장님|대표님|담당자)?\s*(한테서|에게서|으로부터|로부터|에서|한테|에게|께서|께|이랑|랑|으로|로|에|이|가|은|는|의|을|를|도)?")
_WE = re.compile(r"(?:우리|저희|내|제)(?:\s*(?:회사|쪽|측))?\s*(한테서|에게서|에서|한테|에게|가|는|은|이|에|로|도)?")
_ROLE = {"한테서": "from", "에게서": "from", "으로부터": "from", "로부터": "from", "에서": "at", "한테": "to", "에게": "to", "께": "to",
         "에": "into", "으로": "into", "로": "into", "이": "does", "가": "does", "은": "does", "는": "does", "께서": "does"}


def _squash(text: str) -> str:
    return "^" + re.sub(r"[\s?!.,~…·]+", "", re.sub(r"\d+", "0", text.lower().replace("{party}", "§"))) + "$"


def marks(text: str, by_words: str) -> set[str]:
    """Letter runs, word beginnings, what the word rules read, and letter pairs seen together with who acts."""
    whole = _squash(text)
    found = {whole[i:i + n] for n in (1, 2, 3) for i in range(len(whole) - n + 1)} | {"R:" + by_words}
    found |= {"w:" + re.sub(r"[?!.,~…·]", "", w)[:3] for w in re.sub(r"\d+", "0", text.lower().replace("{party}", "§")).split()}
    if party := _PARTY.search(text.lower()):
        pairs = {whole[i:i + 2] for i in range(len(whole) - 1)}
        role = "P" + _ROLE.get(party[1] or "", "-")
        found |= {role + "|" + p for p in pairs}
        if we := _WE.search(text.lower()):
            ours = "W" + _ROLE.get(we[1] or "", "-")
            found |= {ours + "|" + p for p in pairs} | {role + ours}
    return found


@cache
def _learned() -> tuple[list[str], dict[str, int], array, float]:
    saved = json.loads(gzip.decompress(WEIGHTS.read_bytes()))
    weights = array("b")
    weights.frombytes(b64decode(saved["weights"]))
    return saved["intents"], {m: i for i, m in enumerate(saved["marks"])}, weights, saved["scale"]


# Which side of our books a figure is on. A company we only sell to is rarely asked about as a supplier.
SIDES = {"receivable": "in", "sales": "in", "received": "in", "payable": "out", "purchases": "out", "paid": "out"}
KNOWN_SIDE = 10.0      # An assumption, not a measurement: one such question in ten is about the side we have no rows on.


def ranked(text: str, by_words: str, side: str | None = None) -> list[tuple[float, str]]:
    """Every intent with its probability, the likeliest first. side is the only one the named company has rows on."""
    intents, places, weights, scale = _learned()
    size = len(intents)
    rows = [places[m] * size for m in marks(text, by_words) if m in places]
    pull = scale / sqrt(len(rows) or 1)
    scores = [sum(weights[r + k] for r in rows) * pull for k in range(size)]
    top = max(scores)
    odds = [exp(s - top) * (KNOWN_SIDE if side and SIDES.get(i) == side else 1) for s, i in zip(scores, intents)]
    return sorted(((o / sum(odds), i) for o, i in zip(odds, intents)), reverse=True)


def known_word(word: str) -> bool:
    return word in familiar()


def ordinary(word: str) -> bool:
    """A word, or its stem, that people use around money questions. A company name is not one."""
    return known_word(word) or len(word) > 1 and any(w.startswith(word) for w in familiar())


def understand(text: str, by_words: str, side: str | None = None) -> tuple[str | None, list[str]]:
    """The intent, or the likely ones to ask about. by_words is what the word rules read."""
    (chance, best), (_, second) = ranked(text, by_words, side)[:2]
    if chance >= SURE:
        return best, []
    options = [i for i in (best, second) if i in LABELS]
    return (options[0], []) if len(options) == 1 else (None, options)
