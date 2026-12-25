"""The remote side is a real local shell, so encryption, transfer and restore all run."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/offsite_backup.py"
SECRET = "synthetic-counterparty-marker"


def _backup(folder: Path, when: datetime) -> Path:
    path = folder / f"company-{when:%Y%m%dT%H%M%SZ}.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE objects(body TEXT)")
        connection.executemany("INSERT INTO objects VALUES(?)", [(SECRET,)] * 3)
    connection.close()
    return path


@pytest.fixture
def site(tmp_path: Path) -> dict[str, str]:
    (tmp_path / "backups").mkdir()
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-subj", "/CN=test", "-days", "2",
                    "-keyout", key, "-out", cert], check=True, capture_output=True)
    return {**os.environ, "PRICE_COMPANY_BACKUP_DIR": str(tmp_path / "backups"), "PRICE_OFFSITE_CERT": str(cert),
            "PRICE_OFFSITE_KEY": str(key), "PRICE_OFFSITE_REMOTE": "sh -c", "PRICE_OFFSITE_DIR": str(tmp_path / "far away"),
            "PRICE_OFFSITE_STATUS": str(tmp_path / "status.json")}


def _run(site: dict[str, str]) -> tuple[int, dict[str, object]]:
    done = subprocess.run([sys.executable, str(SCRIPT)], env=site, capture_output=True, text=True)
    assert SECRET not in done.stdout + done.stderr
    return done.returncode, json.loads(Path(site["PRICE_OFFSITE_STATUS"]).read_text(encoding="utf-8"))


def test_remote_copy_is_encrypted_and_old_copies_are_pruned(site: dict[str, str]):
    far = Path(site["PRICE_OFFSITE_DIR"])
    far.mkdir()
    (far / "notes.txt").write_text("keep")
    for day in range(1, 32):
        (far / f"company-202601{day:02}T000000Z.sqlite3.cms").write_bytes(b"old")
    source = _backup(Path(site["PRICE_COMPANY_BACKUP_DIR"]), datetime.now(timezone.utc))
    code, status = _run(site)
    assert (code, status["ok"], status["backup"], status["copies"]) == (0, True, source.name, 30)
    copies = sorted(path.name for path in far.glob("*.cms"))
    assert len(copies) == 30 and copies[-1] == f"{source.name}.cms" and copies[0] == "company-20260103T000000Z.sqlite3.cms"
    assert SECRET.encode() not in (far / copies[-1]).read_bytes()
    assert (far / copies[-1]).stat().st_mode & 0o077 == 0
    assert (far / "notes.txt").read_text() == "keep"


def test_unreachable_machine_is_reported(site: dict[str, str]):
    _backup(Path(site["PRICE_COMPANY_BACKUP_DIR"]), datetime.now(timezone.utc))
    code, status = _run({**site, "PRICE_OFFSITE_REMOTE": "false"})
    assert code == 1 and status["ok"] is False and status["error"]


def test_old_backup_is_not_reported_as_todays(site: dict[str, str]):
    _backup(Path(site["PRICE_COMPANY_BACKUP_DIR"]), datetime.now(timezone.utc) - timedelta(hours=27))
    code, status = _run(site)
    assert code == 1 and "26시간" in str(status["error"])


def test_damaged_backup_is_not_sent(site: dict[str, str]):
    source = _backup(Path(site["PRICE_COMPANY_BACKUP_DIR"]), datetime.now(timezone.utc))
    source.write_bytes(b"not a database" * 100)
    code, status = _run(site)
    assert code == 1 and status["ok"] is False
    assert not Path(site["PRICE_OFFSITE_DIR"]).exists()


def test_copy_that_the_kept_key_cannot_open_is_reported(site: dict[str, str], tmp_path: Path):
    _backup(Path(site["PRICE_COMPANY_BACKUP_DIR"]), datetime.now(timezone.utc))
    other = tmp_path / "other.pem"
    subprocess.run(["openssl", "genrsa", "-out", other, "3072"], check=True, capture_output=True)
    code, status = _run({**site, "PRICE_OFFSITE_KEY": str(other)})
    assert code == 1 and status["ok"] is False
