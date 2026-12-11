# 실회사 DB (데모와 분리)

데모는 그대로 둔다. `scripts/runtime.py`와 `127.0.0.1:4381` / `.data/demo.sqlite3`를 멈추거나 덮어쓰지 않는다.

- 회사 DB: `/home/jm/.local/share/price/company.sqlite3` (0600)
- 초기화: `python3 -m price --db /home/jm/.local/share/price/company.sqlite3 init --company '주식회사 베를로' --username owner` (`--demo` 아님)
- 사업자번호는 CLI init에 없다. 지원 경로인 owner onboarding confirm(`company_facts`)으로만 넣는다. 출처는 로컬 공개 회사 소개 소스. 로그에는 끝 4자리만.
- 소유자 초기 비밀번호 파일: `~/.config/price/owner-initial-login.txt` (0600). 채팅·이슈에 붙이지 않는다.
- `status` 명령은 DB를 열 때 스키마 초기화를 실행한다. 시작 전 읽기 전용 원본 점검은 아래 백업 절차를 사용한다.
- 데모와 다른 포트로 띄울 때(데모를 끄지 않음):

```bash
python3 -m price --db /home/jm/.local/share/price/company.sqlite3 serve --host 127.0.0.1 --port 4382
```

공개 바인드 금지. 거래 적재·신고·납부는 이 단계에 없다.

백업: `python3 scripts/company_db_backup.py` (앱 `backup` = sqlite backup, 14개, 0600). 사용자 타이머 `price-company-backup.timer`. 복원은 새 파일에만 `python3 -m price restore <backup> <newfile> --sha256 <hash>`.

## 운영 시작 전 수동 점검 (#13)

운영 적용은 담당자가 수동으로 수행한다. 시작 전 승인된 회사 DB 경로를 확인하고, 보호된 백업 디렉터리(0700)에 새 파일 이름을 지정한다. 아래 명령은 보존용 단건 백업이며 기존 백업을 정리하지 않는다.

```bash
python3 -m price --db "$source_db" backup "$new_backup"
```

SQLite 온라인 백업은 원본을 읽기 전용으로 열고 한 스냅샷에서 WAL의 커밋된 내용까지 복사한다. WAL/SHM 파일은 SQLite가 관리한다. 무결성 검사와 스냅샷의 전체 테이블 행 수 대조가 통과하면 0600 파일의 SHA-256과 검사한 테이블 수(`tables_verified`)를 반환한다. 오류나 경로 충돌 시 시작을 중지한다. 백업 원본과 해시는 접근 제한된 위치에 보관한다.

운영 API는 `127.0.0.1:4382`에서 API-only로 운영하고 `PRICE_LOGIN_DISABLED`는 설정하지 않는다. 지정 회사의 기존 `jarvis_price_read_<company_id>` 계정을 재사용한다. 최초 등록이 필요한 경우 담당 owner가 지정 회사의 `POST /api/companies/{company}/users`에서 `role=viewer`로만 등록한다. credential/session은 0700 디렉터리의 0600 파일에 보관한다.

먼저 합성 DB에서 아래 절차를 검증한다. 운영 계정의 로그인 및 등록은 담당자가 수동으로 수행한다. Viewer 자체 로그인 후 `/api/session`의 단일 회사와 `viewer` 역할을 확인한다. 해당 회사의 `owner/reports?start=…&end=…`, `discrepancies`, `event-settlements` GET은 200, 다른 회사에서 같은 GET은 404, JSON 요청과 유효한 viewer CSRF를 사용한 `event-settlements/reconcile` 및 `users` POST는 403이어야 한다. viewer 자체 세션만 로그아웃한다. 소비자는 이 세 가지 GET만 사용하고 CRM 회사 연결은 별도 `GET /crm-company-binding`의 native 확인값을 사용한다. 증거에는 상태 코드와 필요한 해시만 남긴다. 소비자 카드 및 운영 인수는 별도 검증 항목이다.
