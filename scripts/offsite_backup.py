#!/usr/bin/env python3
"""Send the newest nightly backup, encrypted, to another machine and prove that copy restores.

Only the certificate is needed to encrypt. The private key is used for the restore proof and must also
be kept away from the machine that holds the encrypted copies. The status file is written on every run,
failed runs included, so that a reader can alert on a failure and on a run that never happened.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEDULED = re.compile(r"company-(\d{8}T\d{6}Z)\.sqlite3")
MAX_AGE = timedelta(hours=26)
KEEP = 30


class OffsiteError(Exception):
    pass


def run(command: list[str], *, data: bytes | None = None) -> bytes:
    done = subprocess.run(command, input=data, capture_output=True, timeout=300)
    if done.returncode:
        raise OffsiteError(f"{Path(command[0]).name} 실행 실패 (코드 {done.returncode})")
    return done.stdout


def newest(folder: Path, now: datetime) -> Path:
    found = sorted((match[1], path) for path in folder.iterdir() if (match := SCHEDULED.fullmatch(path.name)))
    if not found:
        raise OffsiteError("매일 백업 파일이 없습니다")
    stamp, path = found[-1]
    if now - datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc) > MAX_AGE:
        raise OffsiteError("최근 26시간 안에 만든 매일 백업이 없습니다")
    return path


def table_counts(database: Path) -> dict[str, int]:
    connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
    try:
        if connection.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise OffsiteError("백업 파일이 손상되었습니다")
        names = [row[0] for row in connection.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")]
        return {name: connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0] for name in names}
    except sqlite3.DatabaseError as error:
        raise OffsiteError("백업 파일을 데이터베이스로 열 수 없습니다") from error
    finally:
        connection.close()


def send(source: Path, certificate: Path, private_key: Path, remote: list[str], remote_dir: str) -> dict[str, object]:
    folder, name = shlex.quote(remote_dir), f"{source.name}.cms"
    expected = table_counts(source)
    with tempfile.TemporaryDirectory(prefix="price-offsite-") as scratch:
        sealed, returned, opened = (Path(scratch) / part for part in ("sealed", "returned", "opened"))
        run(["openssl", "cms", "-encrypt", "-binary", "-aes-256-gcm", "-in", str(source), "-outform", "DER",
             "-out", str(sealed), str(certificate)])
        body = sealed.read_bytes()
        run([*remote, f"umask 077 && mkdir -p {folder} && cat > {folder}/{name}.part && mv {folder}/{name}.part {folder}/{name}"], data=body)
        returned.write_bytes(run([*remote, f"cat {folder}/{name}"]))
        if returned.read_bytes() != body:
            raise OffsiteError("다른 장비에 저장된 사본이 보낸 파일과 다릅니다")
        run(["openssl", "cms", "-decrypt", "-binary", "-in", str(returned), "-inform", "DER", "-inkey", str(private_key), "-out", str(opened)])
        if table_counts(opened) != expected or opened.read_bytes() != source.read_bytes():
            raise OffsiteError("다른 장비의 사본을 복구한 결과가 원본과 다릅니다")
    kept = sorted(line for line in run([*remote, f"ls -1 {folder}"]).decode().splitlines()
                  if line.endswith(".cms") and SCHEDULED.fullmatch(line.removesuffix(".cms")))
    for old in kept[:-KEEP]:
        run([*remote, f"rm -- {folder}/{old}"])
    return {"backup": source.name, "sha256": hashlib.sha256(body).hexdigest(), "copies": min(len(kept), KEEP), "tables": len(expected)}


def write_status(path: Path, status: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    part.chmod(0o600)
    part.replace(path)


def main() -> int:
    now = datetime.now(timezone.utc)
    status_path = Path(os.environ["PRICE_OFFSITE_STATUS"])
    status: dict[str, object] = {"ok": False, "checkedAt": now.isoformat(timespec="seconds")}
    try:
        source = newest(Path(os.environ["PRICE_COMPANY_BACKUP_DIR"]), now)
        status |= send(source, Path(os.environ["PRICE_OFFSITE_CERT"]), Path(os.environ["PRICE_OFFSITE_KEY"]),
                       shlex.split(os.environ["PRICE_OFFSITE_REMOTE"]), os.environ["PRICE_OFFSITE_DIR"])
        status["ok"] = True
    except (OffsiteError, OSError, subprocess.TimeoutExpired) as error:
        status["error"] = str(error) if isinstance(error, OffsiteError) else type(error).__name__
    write_status(status_path, status)
    print(json.dumps(status, ensure_ascii=False))
    return 0 if status["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
