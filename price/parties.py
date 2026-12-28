"""Who a ledger row really is, read from the original invoice and bank export.

Ledger titles may name a job. The tax invoice carries the business number and the
representative, and the bank row carries the payee and the kind of transfer.
"""
import re
from collections import defaultdict
from functools import lru_cache

from .bank_entries import korean_time, trade_name, without_card_numbers
from .casework import normalized_id

Row = dict


@lru_cache(maxsize=65536)
def pieces(value) -> frozenset[str]:
    """Names inside a title such as \'홍길동(한빛법무\' or \'한빛_수리\'."""
    parts = re.split(r"[()_,.]", re.sub(r"\(주\)|㈜", "", normalized_id(value)))
    return frozenset(p for p in map(trade_name, [value, *parts]) if len(p) > 1)


def invoice_identity(item: Row) -> Row:
    side = "contractor" if item["type"] == "SALES" else "supplier"
    return dict(party_id=without_card_numbers(item.get(f"{side}RegNumber") or ""), party=without_card_numbers(item.get(f"{side}CompanyName") or ""),
                person=without_card_numbers(item.get(f"{side}Name") or ""))


def bank_identity(item: Row) -> Row:
    printed = dict.fromkeys(without_card_numbers(n) for n in (item.get("transactionName"), item.get("transactionDescription")) if n)
    return dict(names=list(printed), guess=without_card_numbers(item.get("businessEntityName") or ""), transfer=without_card_numbers(item.get("transactionType") or ""),
                label="" if item.get("isUnclassified") else without_card_numbers(item.get("category") or ""),
                at=korean_time(item.get("transactionAt") or ""), balance=None if item.get("afterBalance") is None else int(item["afterBalance"]))


def _movement(item: Row) -> tuple[str, int, str]:
    side, amount = ("receipt", item["inAmount"]) if item["inAmount"] else ("payment", item["outAmount"])
    return side, int(amount), korean_time(item["transactionAt"])[:10]


def identify(transactions, approvals, bank_ids, invoices, bank_rows) -> dict[str, Row]:
    """Ledger row id to identity. Rows without one original stay out."""
    issued = {i["id"].replace("-", ""): i for i in invoices}
    moved, unlike = {}, set()
    for b in bank_rows:
        first = moved.setdefault(str(b["transactionId"]), b)
        if (_movement(first), first.get("afterBalance"), first.get("transactionAt")) != (_movement(b), b.get("afterBalance"), b.get("transactionAt")):
            unlike.add(str(b["transactionId"]))
    found, taken = {}, set(unlike)  # One number with two stories tells nothing.
    waiting = defaultdict(list)
    for tx in transactions:
        if tx["kind"] == "invoice":
            item = issued.get((approvals.get(tx["id"]) or "").replace("-", ""))
            if item:
                found[tx["id"]] = invoice_identity(item)
        elif tx["kind"] == "bank":
            item = moved.get((bank_ids.get(tx["id"]) or "").removeprefix("clobe-tx:"))
            if item and str(item["transactionId"]) in unlike:
                continue
            if item and _movement(item) != (tx["direction"], tx["gross"], tx["event_date"]):
                taken.add(str(item["transactionId"]))  # Same number, other movement: it explains neither this row nor another.
            elif item:
                taken.add(str(item["transactionId"]))
                found[tx["id"]] = bank_identity(item)
            else:
                waiting[tx["direction"], tx["gross"], tx["event_date"]].append(tx)
    spare = defaultdict(list)
    for ident, b in moved.items():
        if ident not in taken:
            spare[_movement(b)].append(b)
    for key, group in waiting.items():
        options = spare.get(key, [])
        for tx in list(group):
            named = [b for b in options if any(pieces(n) & pieces(tx["counterparty"]) for n in bank_identity(b)["names"])]
            if len(named) == 1:
                found[tx["id"]] = bank_identity(named[0])
                options = [b for b in options if b is not named[0]]
                group.remove(tx)
        # The same payee on every remaining original makes the pairing irrelevant.
        if group and len(group) == len(options) and len({tuple(bank_identity(b)["names"]) for b in options}) == 1:
            found.update((tx["id"], bank_identity(b)) for tx, b in zip(group, options))
    return found


class Directory:
    """Parties of one side, found by business number, name or representative."""

    def __init__(self, transactions=(), identities=None):
        self.names, self.people, self.label = defaultdict(set), defaultdict(set), {}
        # A name that carries one business number anywhere in the books is that company everywhere.
        numbers = defaultdict(set)
        for t in transactions:
            who = (identities or {}).get(t["id"], {})
            if t["kind"] == "invoice" and who.get("party_id"):
                numbers[trade_name(who.get("party") or t["counterparty"])].add(who["party_id"])
        self.numbers = {name: next(iter(ids)) for name, ids in numbers.items() if len(ids) == 1}

    def key(self, name: str, identity: Row | None) -> str:
        who = identity or {}
        shown = trade_name(who.get("party") or name)
        return who.get("party_id") or self.numbers.get(shown) or shown

    def add(self, name: str, identity: Row | None) -> str:
        who = identity or {}
        shown = who.get("party") or name
        key = self.key(name, identity)
        self.label.setdefault(key, shown)
        self.names[key] |= {p for p in pieces(shown) if len(p) > 2 or p == trade_name(shown)}
        if who.get("person"):
            self.people[key].add(trade_name(who["person"]))
        return key

    def find(self, name: str, identity: Row | None) -> list[str]:
        """What the bank printed decides, then the collector's guess, the ledger title, and a representative's name."""
        who = identity or {}
        titles = [who.get("names", []), [who["guess"]] if who.get("guess") else [], [name]]
        parts = [set().union(*(pieces(t) for t in some)) for some in titles]
        return next(filter(None, map(self._named, parts)), None) or [
            k for k, people in self.people.items() if people & set().union(*parts)]

    def named(self, name: str, identity: Row | None) -> list[str]:
        """Found by the company's own name, not only by its representative's."""
        who = identity or {}
        titles = [*who.get("names", []), *([who["guess"]] if who.get("guess") else []), name]
        return self._named(set().union(*map(pieces, titles)))

    def exact(self, name: str) -> list[str]:
        return [k for k, names in self.names.items() if trade_name(name) in names | {trade_name(self.label[k])}]

    def related(self, key: str) -> list[str]:
        mine = trade_name(self.label[key])
        names = {k: trade_name(v) for k, v in self.label.items() if k != key}
        return [k for k, n in names.items() if min(len(n), len(mine)) > 2 and (n.startswith(mine) or mine.startswith(n))]

    def _named(self, parts: set[str]) -> list[str]:
        same = [k for k, names in self.names.items() if names & parts]
        # A bank cuts long payees, and a ledger title may continue after the name.
        return same or [k for k, names in self.names.items() if any(
            len(a) > 2 and a in b or len(b) > 3 and a.startswith(b) for a in names for b in parts)]


def _identities(service, c, company: str, invoices, bank_rows) -> tuple[list[tuple[Row | None, Row]], list[str]]:
    """What would be written, and the rows whose printed facts changed since they were first read."""
    db = service.db
    keys = lambda namespace: dict(c.execute(
        "SELECT object_id,external_id FROM external_ids WHERE company_id=? AND namespace=?", (company, namespace)).fetchall())
    # A cancelled invoice is still read, with the one that cancelled it, so its company matters too.
    rows, bank_ids = [t for t in db.list(c, company, "transaction", include_cancelled=True) if t["kind"] == "invoice" or t.get("state") != "CANCELLED"], keys("transaction:clobe")
    found = identify(rows, keys("hometax-approval"), bank_ids, invoices, bank_rows)
    listed = {str(b["transactionId"]) for b in bank_rows}
    kept = {i["transaction_id"]: i for i in db.list(c, company, "row_identity")}
    conflicts = [t["id"] for t in rows if t["kind"] == "bank" and t["id"] not in found
                 and (bank_ids.get(t["id"]) or "").removeprefix("clobe-tx:") in listed]
    changes = []
    for ident, who in sorted(found.items()):
        old = kept.get(ident)
        if old and all(old.get(k) == v for k, v in who.items()):
            continue
        # A bank does not reprint a balance or a time. The first reading stays until a person looks.
        if old and any(old.get(k) not in (None, "") and old[k] != who.get(k) for k in ("at", "balance")):
            conflicts.append(ident)
            continue
        changes.append((old, dict(transaction_id=ident, **who)))
    return changes, sorted(conflicts)


def remember(service, actor, company: str, invoices, bank_rows, before_write=None) -> tuple[int, list[str]]:
    """Keep each row's identity beside the ledger row. The row itself does not change."""
    db = service.db
    with db.connect() as c:
        service.auth.guard(c, actor, company, ("owner", "preparer"))
        changes, conflicts = _identities(service, c, company, invoices, bank_rows)
    if not changes:
        return 0, conflicts
    if before_write:
        before_write()
    with db.transaction() as c:
        service.auth.guard(c, actor, company, ("owner", "preparer"))
        changes, conflicts = _identities(service, c, company, invoices, bank_rows)
        for old, body in changes:
            rec = db.replace(c, company, "row_identity", old["id"], body, old["revision"]) if old else db.create(c, company, "row_identity", body)
            db.audit(c, company, actor.id, "row.identified", rec["id"], {"transaction_id": body["transaction_id"]})
    return len(changes), conflicts
