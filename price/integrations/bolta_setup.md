# Bolta 샌드박스 검증

[#40](https://github.com/whelp99-code/price-ai-tax/issues/40)의 조사 인벤토리
`bolta-contract.md`를 기준으로 작성했다. 저장소 루트에서 합성 테스트를 실행한다.

```bash
python -m pytest -q tests/test_bolta_client.py tests/test_bolta_webhook.py
```

테스트는 HTTPX의 `MockTransport`와 FastAPI의 인프로세스 테스트 클라이언트를
사용한다. 키, 외부 API 연결, 수신 포트가 필요 없다.

## 클라이언트

`BoltaClient`에 테스트 자격 증명과 전송 객체를 명시적으로 전달한다.
`from_env`는 `BOLTA_TEST_API_KEY`를 읽고 `test_` 형식만 받는다. 예외에는
고정된 사유와 가능한 경우 HTTP 상태만 담긴다. 공급자 응답, 승인 URL,
인증 헤더는 로그에 남기지 않는다. 요청 본문에는 호출자가 준비한 공식
필드를 그대로 전달하며, 금액은 정수 원 단위로 준비한다.

발급 계열의 참조값은 키별로 고유한 작업 식별자로 저장한다. 응답 유실,
서버 오류, 또는 HTTP 400 `INVALID_REQUEST`가 발생하면 클라이언트는
같은 참조로 상태를 조회한다. 조회가 실패하면 원래 오류를 반환한다.
호출자는 발급 결과가 불명확할 때 같은 POST를 다시 보내지 말고
`lookup_reference`로 상태를 확인한다.

기재사항 착오정정 응답의 발급 키와 취소 발급 키를 둘 다 보존한다.
참조 조회로 복구한 결과는 `recovered_by_reference`가 참이며, 조회에서
얻을 수 없는 취소 키는 비어 있다. 두 문서의 상태는 별개다.
발급 요청의 응답 키는 접수 증거다. 최종 발급 여부는 검증된 성공 이벤트,
국세청 승인번호가 포함된 조회 또는 역발행 `ISSUED` 상태로 확인한다.
공급자 승인 URL은 공급자만 사용한다.

## 웹훅

`create_bolta_router(verifier, inbox)`는 독립 라우터를 반환한다. 합성
테스트 앱에 연결하면 `POST /integrations/bolta/webhook`을 확인할 수 있다.
서명 비밀은 `BOLTA_TEST_WEBHOOK_SECRET`에서 읽거나, 키 교체 시 복수의
`whsec_` 비밀을 검증기에 직접 전달한다.

`EventInbox.accept` 구현은 계정 및 환경별로 범위를 분리하고,
`webhook-id`를 고유 키로 사용해 이벤트 저장 또는 큐 입력을 한
트랜잭션에서 처리해야 한다. 저장이 완료된 중복은 성공으로 응답한다.
수동 재전송에 대비해 자동 재시도 기간 이후에도 중복 기록을 유지한다.
업무 처리에는 이벤트 종류와 발급 키도 적용해 중복 및 순서 뒤바뀜에
대비한다. 합성 테스트용 인메모리 구현은 테스트에만 있다.
