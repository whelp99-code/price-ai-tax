from __future__ import annotations

import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from price import cli
from price.api import PLAIN_WRITES, create_app
from price.auth import Actor
from price.db import DomainError
from price.sql_types import read_row, row_value
from tests.conftest import PASSWORD, World


def test_every_write_requires_step_up_or_documented_exception(w: World) -> None:
    app = create_app(w.db.path)
    token, actor = w.svc.auth.login(w.owner.username, PASSWORD)
    with TestClient(app) as client:
        client.cookies.set("price_session", token)
        for route in app.routes:
            for method in (getattr(route, "methods", None) or set()) - {"GET", "HEAD", "OPTIONS"}:
                path = getattr(route, "path", None)
                assert isinstance(path, str)
                if PLAIN_WRITES.get((method, path), "").strip():
                    continue
                url = re.sub(r"\{[^}]+\}", "1", path.replace("{company}", w.company))
                response = client.request(method, url, headers={"x-csrf-token": actor.csrf}, json={})
                assert response.status_code == 403 and response.json()["code"] == "STEP_UP_REQUIRED", path


def test_bank_answer_is_plain_but_not_rule_review(w: World) -> None:
    tx = w.tx(kind="bank", direction="payment", net=1100, tax=0)
    token, actor = w.svc.auth.login(w.owner.username, PASSWORD)
    with TestClient(create_app(w.db.path)) as client:
        client.cookies.set("price_session", token)
        headers = {"x-csrf-token": actor.csrf}
        prefix = f"/api/companies/{w.company}"
        response = client.post(f"{prefix}/transactions/{tx['id']}/bank-nature", headers=headers,
                               json={"expected_revision": 1, "value": "unknown"})
        assert response.json() == {"id": tx["id"], "revision": 2, "answer": "모르겠어요"}
        review = client.post(f"{prefix}/bank-rules/sample/review", headers=headers, json={})
        assert review.json()["code"] == "STEP_UP_REQUIRED"


@pytest.fixture
def bank_client(w: World):
    token, actor = w.svc.auth.login(w.owner.username, PASSWORD)
    with TestClient(create_app(w.db.path), base_url=f"http://testserver/api/companies/{w.company}/owner/") as client:
        client.cookies.set("price_session", token)
        client.headers["x-csrf-token"] = actor.csrf
        yield client


def _selected(rows):
    return [{"id": row["id"], "expected_revision": row["expected_revision"]} for row in rows]


def test_stale_last_bank_row_rolls_back_facts_cases_and_audit(w: World, bank_client):
    for amount in (1200, 900):
        w.tx(kind="bank", direction="payment", net=amount, gross=amount, tax=0)
    rows = _selected(bank_client.get("bank-questions").json()["groups"][0]["rows"])
    rows[-1]["expected_revision"] += 1
    result = bank_client.post("bank-questions", json={"rows": rows, "answer": "모르겠어요"})
    assert result.json()["code"] == "STALE_VERSION"
    with w.db.connect() as c:
        assert [tx["revision"] for tx in w.db.list(c, w.company, "transaction")] == [1, 1]
        assert not w.db.list(c, w.company, "case")
        assert not c.execute("SELECT 1 FROM audit WHERE action='transaction.nature_answered'").fetchone()


def test_bank_hint_requires_three_and_one_difference_splits_group(w: World, bank_client):
    for _ in range(6):
        w.tx(kind="bank", direction="payment", net=1100, tax=0)
    for index, answer in enumerate(["직원 월급"] * 3 + ["모르겠어요"]):
        group, = bank_client.get("bank-questions").json()["groups"]
        assert group["suggestion"] == ("직원 월급" if index == 3 else None)
        assert bool(group["reason"]) == (index == 3)
        result = bank_client.post("bank-questions", json={"rows": _selected(group["rows"][:1]), "answer": answer})
        assert result.json() == {"saved": 1, "needs_review": index == 3}
    groups = bank_client.get("bank-questions").json()["groups"]
    assert [(g["count"], g["suggestion"]) for g in groups] == [(1, None), (1, None)]
    combined = _selected([g["rows"][0] for g in groups])
    assert bank_client.post("bank-questions", json={"rows": combined, "answer": "직원 월급"}).status_code == 409
    with w.db.connect() as c:
        assert w.db.list(c, w.company, "case")[0]["state"] == "BLOCKED_SCOPE"


def test_bank_questions_order_and_plain_vocabulary(w: World, bank_client):
    for direction in ("receipt", "payment", "payment"):
        w.tx(kind="bank", direction=direction, net=1100, tax=0)
    result = bank_client.get("bank-questions")
    assert [(g["direction"], g["total"]) for g in result.json()["groups"]] == [("payment", 2200), ("receipt", 1100)]
    assert not re.search("세금|부가세|공제|차변|대변|계정|보험료|tax|vat|debit|credit|account", result.text)


def test_reviewer_answers_are_not_owner_suggestions(w: World, bank_client):
    from price.bank_entries import NatureAnswer

    for _ in range(3):
        tx = w.tx(kind="bank", direction="payment", net=1100, tax=0)
        w.svc.record_bank_nature(w.reviewer, w.company, tx["id"], NatureAnswer(value="wage", expected_revision=1))
    w.tx(kind="bank", direction="payment", net=1100, tax=0)
    group, = bank_client.get("bank-questions").json()["groups"]
    assert group["suggestion"] is None and not group["reason"]


def test_bank_questions_owner_only(w: World, bank_client):
    token, actor = w.svc.auth.login(w.reviewer.username, PASSWORD)
    bank_client.cookies.set("price_session", token)
    bank_client.headers["x-csrf-token"] = actor.csrf
    assert bank_client.get("bank-questions").status_code == 403
    body = {"rows": [{"id": "sample", "expected_revision": 1}], "answer": "모르겠어요"}
    assert bank_client.post("bank-questions", json=body).status_code == 403


def test_passwordless_login_never_verifies_even_with_password(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRICE_LOGIN_DISABLED", "1")
    with w.db.transaction() as c:
        c.execute("UPDATE memberships SET role='viewer' WHERE user_id=?", (w.other_owner.id,))
    with TestClient(create_app(w.db.path), base_url="http://127.0.0.1") as client:
        login = client.post("/api/login", json={"username": w.owner.username, "password": PASSWORD})
        headers = {"x-csrf-token": login.json()["csrf"]}
        url = f"/api/companies/{w.company}/users"
        assert client.post(url, headers=headers, json={}).json()["code"] == "STEP_UP_REQUIRED"
        assert client.post("/api/session/step-up", headers=headers, json={"password": PASSWORD}).status_code == 200
        assert client.post(url, headers=headers, json={}).status_code == 422
        assert client.post("/api/logout", headers=headers, json={}).status_code == 200
        login = client.post("/api/login", json={})
        headers = {"x-csrf-token": login.json()["csrf"]}
        assert client.post(url, headers=headers, json={}).json()["code"] == "STEP_UP_REQUIRED"


def test_step_up_is_session_local_and_expires(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    auth = w.svc.auth
    token, actor = auth.login(w.owner.username, PASSWORD)
    other, _ = type(auth)(w.db).login(w.owner.username, PASSWORD)
    monkeypatch.setattr("price.auth.time.monotonic", lambda: 100)
    auth.step_up(actor, PASSWORD)
    assert auth.session(token).verified and not auth.session(other).verified
    assert not type(auth)(w.db).session(token).verified
    monkeypatch.setattr("price.auth.time.monotonic", lambda: 700)
    assert not auth.session(token).verified


def test_step_up_shares_login_lockout(w: World) -> None:
    token, actor = w.svc.auth.login(w.owner.username, PASSWORD)
    with w.db.transaction() as c:
        c.execute("UPDATE users SET failures=9 WHERE id=?", (actor.id,))
    with TestClient(create_app(w.db.path)) as client:
        client.cookies.set("price_session", token)
        headers = {"x-csrf-token": actor.csrf}
        response = client.post("/api/session/step-up", json={"password": "wrong"}, headers=headers)
        assert response.status_code == 401 and response.json()["code"] == "INVALID_LOGIN"
        assert client.post("/api/session/step-up", json={"password": PASSWORD}, headers=headers).status_code == 429
        assert client.post("/api/login", json={"username": actor.username, "password": PASSWORD}).status_code == 429


def test_step_up_does_not_authorize_the_author(w: World) -> None:
    journal = w.analyze(w.tx())["journal"]
    assert isinstance(journal, dict)
    token, actor = w.svc.auth.login(w.owner.username, PASSWORD)
    with TestClient(create_app(w.db.path)) as client:
        client.cookies.set("price_session", token)
        headers = {"x-csrf-token": actor.csrf}
        assert client.post("/api/session/step-up", json={"password": PASSWORD}, headers=headers).status_code == 200
        response = client.post(f"/api/companies/{w.company}/journals/{journal['id']}/approve",
                               json={"expected_revision": journal["revision"], "reason": "독립 검토"}, headers=headers)
        assert response.json()["code"] == "SELF_APPROVAL"


def test_cli_password_change_revokes_and_audits(w: World, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    token, actor = w.svc.auth.login(w.owner.username, PASSWORD)
    w.svc.auth.step_up(actor, PASSWORD)
    replacement = "Synthetic-replacement-42"
    monkeypatch.setattr("sys.argv", ["price", "--db", str(w.db.path), "set-password", "--username", actor.username])
    monkeypatch.setattr("getpass.getpass", lambda prompt: replacement)
    cli.main()
    assert json.loads(capsys.readouterr().out) == {"sessions_revoked": 1}
    with pytest.raises(DomainError):
        w.svc.auth.session(token)
    with pytest.raises(DomainError):
        w.svc.auth.login(actor.username, PASSWORD)
    assert w.svc.auth.login(actor.username, replacement)[1].id == actor.id
    with w.db.connect() as c:
        row = c.execute("SELECT detail FROM audit WHERE action='member.password_set' AND entity_id=?", (actor.id,)).fetchone()
        assert json.loads(row[0]) == {"sessions_revoked": 1}
        assert w.db.verify_audit(c, w.company)["valid"]


def http_client(candidate: object) -> httpx.Client:
    # Starlette's installed compatibility path uses the declared httpx dependency.
    if not isinstance(candidate, httpx.Client):
        raise TypeError("Expected the native httpx client")
    return candidate


def test_disable_revokes_live_sessions_blocks_login_and_preserves_other_users(w: World) -> None:
    token_one, _ = w.svc.auth.login(w.viewer.username, PASSWORD)
    token_two, _ = w.svc.auth.login(w.viewer.username, PASSWORD)
    other_token, _ = w.svc.auth.login(w.preparer.username, PASSWORD)
    with TestClient(create_app(w.db.path)) as native_client:
        client = http_client(native_client)
        for token in (token_one, token_two):
            client.cookies.set("price_session", token)
            assert client.get("/api/session").status_code == 200
        result = w.svc.auth.disable_user(w.owner, w.company, w.viewer.id)
        assert result == {"id": w.viewer.id, "disabled": True, "sessions_revoked": 2}
        for token in (token_one, token_two):
            client.cookies.set("price_session", token)
            assert client.get("/api/session").status_code == 401
        response = client.post("/api/login", json={"username": w.viewer.username, "password": PASSWORD})
        assert response.status_code == 429
        assert response.json()["code"] == "LOGIN_LOCKED"
        client.cookies.set("price_session", other_token)
        assert client.get("/api/session").status_code == 200
        assert client.post("/api/login", json={"username": w.preparer.username, "password": PASSWORD}).status_code == 200
    with w.db.connect() as c:
        assert c.execute("SELECT count(*) FROM sessions WHERE user_id=?", (w.viewer.id,)).fetchone()[0] == 0
        audit = read_row(c.execute(
            "SELECT actor,detail FROM audit WHERE company_id=? AND action='member.disabled' AND entity_id=?",
            (w.company, w.viewer.id),
        ))
        assert audit is not None
        assert audit["actor"] == w.owner.id
        detail = row_value(audit, "detail", str)
        assert json.loads(detail) == {"sessions_revoked": 2}
        assert w.db.verify_audit(c, w.company)["valid"]


def test_cli_disable_user_uses_native_owner_and_clears_its_admin_session(
    w: World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    token, _ = w.svc.auth.login(w.viewer.username, PASSWORD)
    monkeypatch.setattr("sys.argv", [
        "price", "--db", str(w.db.path), "disable-user",
        "--company", w.company, "--user", w.viewer.id, "--admin", w.owner.username,
    ])
    def password_input(_prompt: str) -> str:
        return PASSWORD

    monkeypatch.setattr("getpass.getpass", password_input)
    cli.main()
    assert json.loads(capsys.readouterr().out) == {
        "id": w.viewer.id, "disabled": True, "sessions_revoked": 1,
    }
    with pytest.raises(DomainError) as revoked:
        _ = w.svc.auth.session(token)
    assert revoked.value.status == 401
    with w.db.connect() as c:
        assert c.execute("SELECT count(*) FROM sessions WHERE user_id=?", (w.owner.id,)).fetchone()[0] == 0


@pytest.mark.parametrize("actor_name,status", [("viewer", 403), ("preparer", 403), ("reviewer", 403), ("other_owner", 404)])
def test_disable_requires_native_company_owner_without_mutation(w: World, actor_name: str, status: int) -> None:
    token, _ = w.svc.auth.login(w.viewer.username, PASSWORD)
    with pytest.raises(DomainError) as denied:
        actors = {"viewer": w.viewer, "preparer": w.preparer, "reviewer": w.reviewer, "other_owner": w.other_owner}
        _ = w.svc.auth.disable_user(actors[actor_name], w.company, w.viewer.id)
    assert denied.value.status == status
    assert w.svc.auth.session(token).id == w.viewer.id
    with w.db.connect() as c:
        assert c.execute("SELECT disabled FROM users WHERE id=?", (w.viewer.id,)).fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM audit WHERE action='member.disabled'").fetchone()[0] == 0


def test_disable_worker_foreign_user_and_shared_account_are_denied(w: World) -> None:
    worker = Actor(w.owner.id, w.owner.username, worker=True)
    for actor, target in ((worker, w.viewer.id), (w.owner, w.other_owner.id)):
        with pytest.raises(DomainError) as denied:
            _ = w.svc.auth.disable_user(actor, w.company, target)
        assert denied.value.status == 403
    with w.db.transaction() as c:
        _ = c.execute("INSERT INTO memberships(company_id,user_id,role) VALUES(?,?,'viewer')", (w.other_company, w.viewer.id))
    token, _ = w.svc.auth.login(w.viewer.username, PASSWORD)
    with pytest.raises(DomainError) as denied:
        _ = w.svc.auth.disable_user(w.owner, w.company, w.viewer.id)
    assert denied.value.status == 404
    assert w.svc.auth.session(token).id == w.viewer.id
    with w.db.connect() as c:
        assert c.execute("SELECT disabled FROM users WHERE id=?", (w.viewer.id,)).fetchone()[0] == 0
        assert c.execute("SELECT count(*) FROM audit WHERE action='member.disabled'").fetchone()[0] == 0


def test_viewer_reads_company_reports_but_cannot_write_or_read_foreign_company(w: World) -> None:
    with w.db.transaction() as c:
        _ = c.execute(
            "INSERT INTO objects(company_id,kind,id,revision,body,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
            (w.company, "expert_review", "active-review-source-test", 1,
             json.dumps({"state": "UNASSIGNED", "event_id": "missing-source-event",
                         "source_context_hash": "missing-source", "fact_context_hash": "missing-facts"}),
             "2026-10-07T00:00:00Z", "2026-10-07T00:00:00Z"),
        )
    with TestClient(create_app(w.db.path)) as native_client:
        client = http_client(native_client)
        login = client.post("/api/login", json={"username": w.viewer.username, "password": PASSWORD})
        assert login.status_code == 200
        headers = {"x-csrf-token": login.json()["csrf"]}
        for suffix in ("owner/reports?start=2026-09-01&end=2026-09-30", "discrepancies", "event-settlements"):
            assert client.get(f"/api/companies/{w.company}/{suffix}").status_code == 200
            assert client.get(f"/api/companies/{w.other_company}/{suffix}").status_code == 404
        inbox = client.get(f"/api/companies/{w.company}/discrepancies")
        assert inbox.json()["items"][0]["id"] == "active-review-source-test"
        assert inbox.json()["items"][0]["freshness"] == "STALE"
        body = {"username": "revocation-test-new-user", "password": PASSWORD, "role": "viewer"}
        assert client.post("/api/session/step-up", json={"password": PASSWORD}, headers=headers).status_code == 200
        assert client.post(f"/api/companies/{w.company}/users", json=body, headers=headers).status_code == 403
