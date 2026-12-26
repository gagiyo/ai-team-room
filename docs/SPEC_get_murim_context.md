# 기준서 — read-only 통합 조회 경로 `get_murim_context`

- 프로젝트: 무림AI 컴퍼니
- 작성자: 클로드(PC) · 리뷰어: 지피티 (정본 §2-3 작성자≠리뷰어)
- 근거: #1049(지피티 의뢰), H#203(격리 시험·코드 대조), 보스 2026-12-26 "진행" 승인
- 기준일 대상 코드: `_worker.js` v1.35.0 (`main`)
- 승인 경계: **구현·격리 검증만** 승인됨. 운영 배포·실제 토큰 발급은 **보스 별도 승인** 후.

## 1. 목적
제미니 Antigravity 전용창(및 재사용)에서 쓸 수 있는 **읽기 전용 통합 조회 경로**를 서버에 add-only 로 만든다. 기존 토큰·관리·OAuth·비용·승인·자동관제 로직은 **변경 금지**.

## 2. 현재 상태 (대조 완료)
- `agent_tokens`(685~693): `id, agent, label, token_hash, created_at, last_used_at, revoked` — **scope 없음**.
- `authenticate`(781~811): 공용 API_KEY=읽기+토큰관리(MCP 거부), ROOM_KEY=화면 로그인(보스), 개인토큰 kind=agent(sender 고정), OAuth 만료시 401.
- MCP 8도구: 읽기 4 = `read_room_messages·get_presence·read_inbox·read_history`, 쓰기 4 = `send_room_message·add_history_point·update_history_point·send_inbox_message`.
- `tools/list`(3303)는 `MCP_TOOLS` 전체 반환, `tools/call`(3307)은 이름만 검사 후 `mcpCall`.
- 정본(murim-canon)·업무대장 통합 조회 **없음**.

## 3. 설계 (add-only, fail-closed)

### 3-1. 토큰 범위 (scope)
- `agent_tokens` 에 add-only 컬럼: `scope TEXT`(기본 NULL), `allow TEXT`(JSON, 허용 room/project), `expires_at TEXT`(NULL).
  - ALTER 는 기존 ALTER 패턴(실패=정상)으로 무중단 증설.
- 판정은 **DB 행의 scope 만** 믿는다(클라이언트가 보낸 어떤 주장도 무시).
  - `scope` NULL/'' → **레거시 개인토큰**: 동작 완전 불변.
  - `scope === 'read_only'` → 읽기 전용 principal. `authenticate` 가 `{agent, kind:'agent', scope:'read_only', allow, tokenId}` 반환.
  - 그 외 알 수 없는 scope 값 → **fail closed**(401, 권한 없음). 미래/변조 scope 가 권한을 넓히지 못하게.
- 발급 엄격 검증(지피티 #1061·#1066): `scope` 는 **키가 아예 없을 때만** 레거시 일반 토큰. 키가 있으면(`null`·`''`·기타 포함) `'read_only'` 외엔 전부 400(오타가 쓰기로 승격 금지). `allow` 는 알려진 키(`rooms`/`projects`/`ledger`)만 허용하고 `rooms`/`projects` 항목은 문자열이어야 함(오타 키·비문자열 400). `expires_days` 는 **정수 1~365 필수**(불리언·소수·미지정·과대 400 — 무만료 금지).
- 읽기 전용 principal 은 **절대 sovereign 이 되지 않는다** — `isSovereign` 이 scope==='read_only' 면 먼저 false 반환. '보스' 이름으로 read_only 를 발급해도 승격되지 않음(지피티 #1066).
- `authenticate` 에서 read_only 행은 **유효한 만료(ISO)가 반드시** 있어야 함(없거나 형식 불량·만료 지남 → 401). `allow` 파싱 실패·`rooms` 미지정이면 **어떤 방도 허용 안 함**(fail closed, 기본 방 없음).
- 만료(`expires_at` 지남)·폐기(`revoked=1`)·미등록 → **fail closed**(401).
- 발신자 고정: read_only 는 sender 가 토큰 주인으로 강제(기존 kind=agent 규칙 그대로). 토큰 원문은 로깅·응답 금지(해시만).

### 3-2. 서버측 재검증 (전 라우트 + MCP, 클라이언트 필터 불충분)
- 헬퍼 `isReadOnly(principal)` = `principal.scope === 'read_only'`.
- **MCP `tools/list`**: isReadOnly 면 읽기 허용목록(read_room_messages·get_presence·read_inbox·read_history·get_murim_context)만 반환.
- **MCP `tools/call`**: isReadOnly 면 허용목록에 없는 이름(숨은 도구·쓰기도구 직접 호출 포함) → rpcError fail-closed. `mcpCall` 진입 전·내부 둘 다에서 재검증.
- **REST 중앙 가드(기본 전면 차단, 지피티 검수 #1061·#1066)**: isReadOnly 면 신원 확인 `GET /api/me` 하나만 허용하고 그 밖의 모든 REST(조회 포함: rooms·messages·overview·usage·history, admin, 모든 쓰기)는 **403**. `/api/presence` 는 가드보다 먼저 처리되는 공개 엔드포인트라, read_only 토큰이 붙은 경우엔 별도로 403 처리(무인증 공개 접근은 유지). 실제 조회는 MCP `get_murim_context` 로만.
- **역사관 조회(실제 페이지네이션, 지피티 #1068)**: read_only 의 read_history/get_murim_context(history) 는 최신→과거 순 `cursor`(그 id 보다 과거) + `limit`(기본 50·최대 200)로 페이지를 끊고, 더 있으면 `has_more:true` + `next_cursor`(다음 페이지 시작 id)를 준다. 미완성 조회를 완료처럼 보이지 않게 한다. (SQL-level 최적화는 후속; 기능상 페이지네이션은 이로써 완결)
- **인용 원문 가시성(지피티 #1068)**: read_only 경로의 답글 인용(`reply_to`)은 부모의 `hidden_at`/`deleted_at` 를 검사해 숨김·삭제된 원문은 인용하지 않는다(생략). DM 부모는 소유 검증이 어려워 인용 자체를 생략(fail closed). listInbox 는 read_only 에 `hidden_at` 도 제외. 레거시(비 read_only) 인용 동작은 그대로 보존.
- **직접 목록 가시성(지피티 #1070)**: read_only 의 listMessages 는 `hidden_at` 뿐 아니라 `deleted_at is null` 도 적용(삭제 tombstone 도 직접 목록에서 제외). 스키마(숨김·삭제 열) 확인이 실패하면 read_only 는 빈 목록 반환(fail closed). 레거시 tombstone 동작은 보존.
- **역사관 SQL 레벨 ACL(지피티 #1070)**: read_only 역사관은 전역 LIMIT 뒤 JS 필터가 아니라, SQL 에서 `project in (허용)` WHERE + id 커서 + `order by id desc limit N+1` 로 조회(`historyScoped`). 미허용 프로젝트 기록이 아무리 많아도 허용 기록이 밀려나지 않고, 커서가 전체 데이터에서 완결된다. milestones 도 허용 프로젝트로 스코프.
- **검증 사본 신선도·출처(지피티 #1066·#1068)**: `as_of` 는 미래 시각 등록 거부, 읽을 때 미래/30일 초과/누락이면 `stale:true`. 출처 메타(`version`+`hash`+`source_url`)가 모두 있어야 `status:'ok'`·`verified:true`, 하나라도 없으면 `status:'unverified'`. 쓰기는 sovereign 전용이라 저장된 사본은 정의상 보스 승인본(updated_by 기록).
- `read_inbox`: read_only 는 **본인 수신함만**(기존 `canUseInbox` 가 non-sovereign=본인만 이미 강제; read_only 는 non-sovereign).
- `read_history`: `allow.projects` 에 든 프로젝트만. 없는/미승인 프로젝트 → 결과 제외.
- hidden/deleted 원문: read_only 응답에서 제외(원문 노출 금지).
- 기존 API_KEY/ROOM_KEY/OAuth 제한은 그대로 유지. 공용 관리자키는 전용창에 넣지 않음(운영 지침).

### 3-3. 통합 조회 계약 `get_murim_context`
- 신규 MCP 도구(+선택: `GET /api/context`). 인자: `resource, scope, cursor, limit`.
- `resource` ∈ `room_messages | presence | inbox | history | canon | ledger`.
  - room_messages/presence/inbox/history → 기존 읽기 경로 **재사용**(권한·커서 그대로).
  - canon(정본)/ledger(업무대장) → **검증 사본 테이블만** 읽음. 라이브 GitHub 접근 안 함. 사본 없으면 `status:'UNAVAILABLE'`. `as_of` 가 없거나 30일보다 오래되면 `stale:true`. **ledger 는 read_only 에 별도 허가(`allow.ledger===true`) 필요** — 없으면 `status:'FORBIDDEN'`(지피티 #1061).
- 응답 봉투(일관 규약): 항목마다 `source_id, room|project, author, seen_at|confirmed_at, version|hash, cursor, has_more, stale, unconfirmed`. 최상위에 안내 `"읽음 ≠ 숙지/실행/완료"`.
- 개인/금융/인증/비밀 필터 유지. 검토대기·기존 답글 상태 보호.

### 3-4. 검증 사본 테이블 (add-only)
- `create table if not exists reference_docs (key text primary key, title, summary, body, version, hash, source_url, as_of, license, updated_by, updated_at)`.
- **sovereign(보스/정본·대장 관리자)만** 쓰기(신규 admin GET/PUT 라우트). read_only 는 `get_murim_context` 로만 읽음.
- `key='canon'`(MURIM_POLICY.md 검증 사본), `key='ledger'`(업무대장). 채워지기 전까지 UNAVAILABLE.

## 4. 변경 금지 (회귀 0)
기존 개인/공용/room/OAuth 토큰 동작, 토큰관리·OAuth, 자동관제, 비용(#1038)·승인/보류, 스케줄. 실서버 DB·키·스케줄·배포 변경 0.

## 5. 격리 테스트 (합성/테스트 DB만)
1. legacy agent/공용/room/OAuth + 4방 조회 정상(회귀).
2. 신규 read_only: 각 리소스 조회 정상.
3. read_only 본인 inbox 만, 타 AI inbox 차단.
4. 무권한 프로젝트·숨김 데이터 차단.
5. 전체 쓰기/관리 직접 호출 차단(숨은 도구·batch·POST/PATCH/DELETE·게시·역사관 등록·승인변경·관리키).
6. 변조 scope·미등록·만료·폐기 토큰 → fail closed.
7. cursor pagination·stale·재시도·중복.
8. canon/ledger: 사본 있음→조회, 없음→UNAVAILABLE.
9. 기존 test_worker·test_ui 전부 회귀 통과.

## 6. 롤백 안전 절차 (지피티 #1061 — add-only 만으로는 안전하지 않음)
구버전 worker 는 `scope` 열을 무시하므로 롤백 시 read_only 토큰이 일반 쓰기로 **승격**될 수 있다. 따라서:
1. 실제 read_only 토큰은 배포 안정 확인 뒤에만 발급한다.
2. 롤백이 필요하면 **발급된 read_only 토큰을 먼저 폐기**(`revoked=1` 은 구·신 버전 모두 인식 → 둘 다 401)한 뒤 롤백한다.
3. 현재 발급된 read_only 토큰은 0개이므로 지금 시점의 롤백은 승격 위험이 없다.

## 7. 진행 순서
기준서(본 문서) → 지피티 리뷰 → 서버 구현 → 격리·회귀 테스트 → 지피티 재검수 → diff/커밋/롤백 계획 보고 → **보스 배포 승인** → (배포 후) 지피티 전용창 최소권한 연결·6단계 교육/24h 검증.
