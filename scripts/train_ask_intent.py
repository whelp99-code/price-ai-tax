"""Learn ask_weights.json.gz and ask_scope_weights.json.gz from price/ask_examples.jsonl. The same examples give the same files."""
import hashlib
import gzip
import json
import random
import sys
from base64 import b64encode
from collections import Counter
from datetime import date
from math import exp, sqrt
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from price import ask_scope
from price.ask import _parse, _period, heard, plain, read_by_words
from price.ask_intent import EXAMPLES, WEIGHTS, marks

EPOCHS, RATE, SHRINK, SEEN = 15, 0.3, 1e-4, 2
FAMILIAR, TELLING = 3, 2


def by_words(question: str) -> str:
    phrase = "".join(c for c in heard(question).replace("{party}", "").lower() if c not in " \t?!？！,~.")
    try:
        phrase = _period(phrase, date(2026, 12, 24))[0]
    except ValueError:
        pass
    return read_by_words(phrase)


def save_weights(path, model):
    raw = (json.dumps(model, ensure_ascii=False) + "\n").encode("utf-8")
    path.write_bytes(gzip.compress(raw, compresslevel=9, mtime=0))


def learn(items: list[tuple[set[str], str]], seen: int = SEEN) -> tuple[list[str], list[str], list[list[float]]]:
    """Multinomial logistic regression by adaptive gradient steps."""
    counts = Counter(m for found, _ in items for m in found)
    names = sorted(m for m, n in counts.items() if n >= seen)
    intents = sorted({intent for _, intent in items})
    place, size = {m: i for i, m in enumerate(names)}, len(intents)
    weights = [[0.0] * size for _ in names]
    spent = [[1e-6] * size for _ in names]
    rows = [(sorted(place[m] for m in found if m in place), intents.index(intent)) for found, intent in items]
    order = random.Random(7)
    for _ in range(EPOCHS):
        order.shuffle(rows)
        for used, right in rows:
            pull = 1 / sqrt(len(used))
            scores = [sum(column) * pull for column in zip(*(weights[i] for i in used))]
            top = max(scores)
            odds = [exp(s - top) for s in scores]
            whole = sum(odds)
            miss = [(o / whole - (k == right)) * pull for k, o in enumerate(odds)]
            for i in used:
                w, g = weights[i], spent[i]
                for k in range(size):
                    step = miss[k] + SHRINK * w[k]
                    g[k] += step * step
                    w[k] -= RATE * step / sqrt(g[k])
    return intents, names, weights


def pack(columns: list[list[float]]) -> tuple[float, str]:
    scale = max(abs(v) for row in columns for v in row) / 127
    return scale, b64encode(bytes(round(v / scale) & 255 for row in columns for v in row)).decode()


def learn_scope(examples: list[tuple[str, bool]]) -> dict:
    """examples: question and whether it asks for a part. Words of at least FAMILIAR whole questions are known."""
    spread = Counter(w for text, part in examples if not part for w in ask_scope.words(text))
    known = {w for w, n in spread.items() if n >= FAMILIAR}
    # Words that stand in questions about a part clearly more often than in questions about the whole.
    parts = Counter(w for text, part in examples if part for w in ask_scope.words(text))
    share = sum(part for _, part in examples) / max(1, sum(not part for _, part in examples))
    often = lambda w: parts[w] > TELLING * share * spread[w] or bool(ask_scope.CLOCK.search(w))
    # Money words name the sum itself, a filler names nothing, and a plain word stays plain with a particle.
    telling = {w: round(parts[w] / (share * spread[w]), 2) for w in sorted(known)
               if often(w) and not _parse(w)[0] and not plain(w) and (not (stem := ask_scope.stem(w)) or stem not in known or often(stem) and not plain(stem))}
    # A question must not vouch for its own words, or unknown words would never be seen in whole questions.
    barely = {w for w in known if spread[w] == FAMILIAR}
    items = [(ask_scope.marks(text, known if part else known - (ask_scope.words(text) & barely)), "part" if part else "whole")
             for text, part in examples]
    (part, whole), names, weights = learn(items, FAMILIAR)
    assert (part, whole) == ("part", "whole")
    scale, packed = pack([[a - b] for a, b in weights])
    return dict(words=sorted(known), telling=telling, marks=names, scale=scale, weights=packed)


def main() -> None:
    raw = EXAMPLES.read_bytes()
    examples = [json.loads(line) for line in raw.decode().splitlines()]
    intents, names, weights = learn([(marks(heard(x["q"]), by_words(x["q"])), x["intent"]) for x in examples if x["intent"] != "part"])
    scale, packed = pack(weights)
    save_weights(WEIGHTS, dict(examples=hashlib.sha256(raw).hexdigest(), intents=intents, scale=scale, marks=names,
                                       weights=packed))
    scope = learn_scope([(heard(x["q"]), x["intent"] == "part") for x in examples if x["intent"] not in ("refuse", "outside")])
    save_weights(ask_scope.WEIGHTS, dict(examples=hashlib.sha256(raw).hexdigest(), **scope))
    print(json.dumps(dict(examples=len(examples), marks=len(names), scope_marks=len(scope["marks"]), words=len(scope["words"]),
                          bytes=[p.stat().st_size for p in (WEIGHTS, ask_scope.WEIGHTS)])))


if __name__ == "__main__":
    main()
