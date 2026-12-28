"""Preview card JSON; only --apply writes after a verified backup."""
import argparse
import importlib.util
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from price.card_uses import import_card_uses, news, purchases
from price.db import Database, DomainError, backup_database, uid
from price.service import Service

spec = importlib.util.spec_from_file_location("notion_finance_ingest", Path(__file__).with_name("notion_finance_ingest.py"))
assert spec and spec.loader
ingest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ingest)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("--db", "--file", "--backup-dir"):
        parser.add_argument(flag, type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    path = ingest.refuse_demo(args.db)
    items = json.loads(args.file.read_text(encoding="utf-8-sig"))
    rows = purchases(items)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as c:
        owners = c.execute("SELECT m.company_id FROM memberships m JOIN users u ON u.id=m.user_id "
                           "WHERE m.role='owner' AND u.disabled=0").fetchall()
        if len(owners) != 1:
            parser.error("expected exactly one owner membership")
        known = {ident: json.loads(body) for ident, body in c.execute(
            "SELECT id,body FROM objects WHERE company_id=? AND kind='card_use'", owners[0])}
    pending = len(news(rows, known))
    result = dict(applied=args.apply, pending=pending, created=0, unchanged=len(rows) - pending)
    if args.apply and pending:
        target = args.backup_dir / (uid("pre-card") + ".sqlite3")
        backup_database(path, target)
        db = Database(path)
        company, actor = ingest.owner_actor(db)
        if company != owners[0][0]:
            parser.error("company changed since preview")
        result.update(import_card_uses(Service(db), actor, company, items))
        result["backup"] = str(target)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except DomainError as error:
        raise SystemExit(error.message) from error
