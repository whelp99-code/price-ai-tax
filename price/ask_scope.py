"""Whether a question asks for a whole figure of this company, or for a part of it or somebody else's money.

A name, a thing or an hour the books cannot separate is usually a word the examples never used. Such words are
replaced by a sign, and where the sign stands tells small talk from a condition. scripts/train_ask_intent.py learns
this from the same synthetic examples; nothing is sent anywhere.
"""
import gzip
import json
import re
from array import array
from base64 import b64decode
from functools import cache
from math import exp, sqrt
from pathlib import Path

WEIGHTS = Path(__file__).parent / "ask_scope_weights.json.gz"
PART = 0.2             # From here on the question is asked back: one tap costs less than a misleading total.
DOUBT = 0.03           # From here on a total says that it is not the part.
_STEM = re.compile(r"(?:한테서|에게서|한테|에게|에서|에다가|에다|으로|까지|부터|이랑|하고|에는|엔|에|로|은|는|이|가|을|를|도|만|의|와|과|랑|들|님|네|씨|마다|요)$")
_JOINT = re.compile(r"한테서|에게서|한테|에게|에서|에다가|에다|으로|까지|부터|에는|엔|에|로|은|는|이|가|을|를|도|만|의|씨")
_DAY = re.compile(r"(?:\d{4}[년./-])?\d{1,2}(?:월(?:\s*\d{1,2}일)?|[./-]\d{1,2}|분기|일)?(?:(?:자로|자|에는|엔|에|의|분)(?=\s|$))?")
CLOCK = re.compile("오전|오후|새벽|아침|저녁|야간|어젯밤|평일|주말|명절|연휴|[월화수목금토일]요일|[금토일]욜")  # Never kept by the books.
_GAP = re.compile(r"[\s?!？！,.~…·]+")
LONGEST = 9


def stem(word: str) -> str:
    return _STEM.sub("", word)


def _tokens(text: str) -> list[str]:
    return [w for w in _GAP.split(_DAY.sub(" # ", text.lower().replace("{party}", " § "))) if w]


def words(text: str) -> set[str]:
    """Each word as written and without its particle."""
    return {form for w in _tokens(text) if w not in "#§" for form in (w, stem(w)) if form}


def hide(text: str, known: frozenset[str] | set[str]) -> tuple[list[str], list[str], set[str]]:
    """The words with every unknown stretch replaced by a sign, those stretches, and the known words found."""
    shown, unknown, read = [], [], set()
    for w in _tokens(text):
        if w in "#§" or w in known or stem(w) in known:
            shown.append(w)
            read |= {w, stem(w)}
            continue
        built = stretch = ""
        at = 0
        while at <= len(w):
            hit = next((w[at:at + n] for n in range(min(LONGEST, len(w) - at), 1, -1) if w[at:at + n] in known), "")
            if not hit and len(stretch) > 1 and (joint := _JOINT.match(w, at)):
                # A particle ends a name typed without spaces, if a known word or nothing follows it.
                if joint.end() == len(w) or any(w[joint.end():joint.end() + n] in known for n in range(2, 7)):
                    hit = joint[0]
            if hit or at == len(w):
                if len(stretch) > 1:
                    unknown.append(stretch)
                read |= {stretch, hit} - {""}
                built += "◇" if len(stretch) > 1 else stretch
                built, stretch, at = built + hit, "", at + max(1, len(hit))
            else:
                stretch, at = stretch + w[at], at + 1
        shown.append(built)
    return shown, unknown, read


def marks(text: str, known: frozenset[str] | set[str]) -> set[str]:
    shown, unknown, _ = hide(text, known)
    line = "^" + "_".join(shown) + "$"
    return ({line[i:i + n] for n in (1, 2, 3, 4) for i in range(len(line) - n + 1)} | {"w:" + w for w in shown}
            | {f"b:{a}|{b}" for a, b in zip(shown, shown[1:])} | {f"N{min(len(unknown), 3)}"})


@cache
def _learned() -> tuple[frozenset[str], dict[str, float], dict[str, int], array, float]:
    saved = json.loads(gzip.decompress(WEIGHTS.read_bytes()))
    weights = array("b")
    weights.frombytes(b64decode(saved["weights"]))
    return frozenset(saved["words"]), saved["telling"], {m: i for i, m in enumerate(saved["marks"])}, weights, saved["scale"]


def familiar() -> frozenset[str]:
    """Words that several questions about whole figures use, with and without their particles."""
    return _learned()[0]


def unread(text: str) -> list[str]:
    """The stretches in which no familiar word is found."""
    return hide(text, _learned()[0])[1]


def names_a_part(word: str) -> bool:
    return word in _learned()[1]


def partial(text: str) -> tuple[float, list[str]]:
    """The chance that only a part, or somebody else, is meant, and the words that say so."""
    known, telling, places, weights, scale = _learned()
    _, unknown, read = hide(text, known)
    named = unknown or sorted((w for w in read if w in telling), key=lambda w: (-telling[w], w))
    if not named:
        return 0.0, []  # Nothing in it could name a part.
    found = [weights[places[m]] for m in marks(text, known) if m in places]
    score = sum(found) * scale / sqrt(len(found) or 1)
    return 1 / (1 + exp(-max(-30.0, min(30.0, score)))), named
