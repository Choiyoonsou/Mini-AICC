# Day 4 — Enterprise Java CTI/CRM + Oracle, 녹취 보안

Day 1~3 이 "통화를 받고(SBC/PBX) 듣는(STT)" 영역이었다면, Day 4 는 **업무계**다. 상담 이력을 Oracle 에 남기고,
상담원 화면에 고객 원장을 띄우고(Screen Pop), 녹취를 암호화해 허가된 사람만 듣게 한다.

![통합 상담 CRM](images/crm_screenpop_stt.png)

## 1. 구성

```
 PBX ──ARI──> STT (Python)  ──웹훅(비동기 큐, 마스킹본만)──>  crm-api (Java 21 / Spring Boot 3.3)  ──JDBC──>  Oracle 23ai Free
                 │                                             │  /api/cti/*   call-start · utterance · call-end
                 └─ recordings/*.wav ──(같은 볼륨)──────────────┘  /api/crm/*   고객원장 · 상담이력 · 감사로그
                                                                  /api/recordings/{id}/play   복호화 청취 (권한·감사)
                                                                  /actuator/prometheus         메트릭 -> Prometheus
```

| 구성요소 | 위치 | 내용 |
|---|---|---|
| crm-api | 10.10.2.72:8090 | Controller / Service / Client 계층, JdbcTemplate, Micrometer |
| oracle | 10.10.2.70:1521 (호스트는 127.0.0.1 만) | 스키마 6테이블, 인덱스 4, append-only 트리거, 과거 이력 5만 건 |
| STT 웹훅 | `stt/app/crm.py` | 단일 워커 큐(순서 보장), 상한 1000, 연속 3회 실패 시 30초 서킷 OPEN |
| 재적재 | `scripts/crm_replay.py` | STT 의 `recordings/*.json` 을 원장으로 누락분만 재전송 + 평문 녹취 암호화 (멱등) |
| 비밀값 | `.env` (600) | Oracle 비밀번호, 녹취 AES 키. 코드/이미지/compose 에 기본값 없음 (없으면 기동 실패) |

### 통화 1건의 업무계 흐름 (실측)

| 시점 | STT | crm-api / Oracle |
|---|---|---|
| 착신 + 포크 | `call-start` 이벤트 | TB_CALL_HISTORY INSERT(MERGE, 멱등), 상담원 agent1 → **BUSY**, 고객원장 조회(Screen Pop) |
| 발화마다 (11회) | `utterance` (마스킹된 텍스트, PII 태그, 지연) | TB_UTTERANCE INSERT, 의도 분류 → INTENT / 추천 답변 갱신 |
| 종료 | `call-end` (길이, WAV 경로) | 상담 요약 생성, 상담원 → **ACW**, WAV → AES-256-GCM `.wav.enc`, 평문 삭제, 감사로그 ENCRYPT_WAV |

결과: `pbx1-1796866221.0` → ENDED, 77초, 의도 `자동이체_카드변경`, PII 마스킹 2건, 🔒 암호화, 발화 11건 (CRM 이벤트 ok 13 / 유실 0).

## 2. 설계 원칙: 업무계 장애가 통화로 번지지 않게

Day 2 의 "STT 장애가 통화에 영향을 주면 안 된다"를 한 단계 더 확장했다. **통화(PBX) ⟂ 전사(STT) ⟂ 업무계(CRM)**.

- STT 는 `crm.emit()` 으로 큐에 넣기만 한다(`put_nowait`). CRM 응답을 기다리는 코드는 전사 경로에 없다.
- 큐 워커는 하나 → `call-start` 가 `utterance` 보다 먼저 도착한다. 발화 테이블의 FK(TB_UTTERANCE → TB_CALL_HISTORY)가 깨지지 않음.
- 큐 상한(1000)을 넘거나 서킷 OPEN 중이면 **버리고 메트릭만 남긴다**. 메모리 폭주 방지.
- 버려도 데이터는 잃지 않는다: STT 가 통화마다 JSON 을 남기므로, 복구 후 `crm_replay.py` 로 재적재.
- 원문은 STT 밖으로 나가지 않는다. CRM 에는 **마스킹본만** 전송 (`STORE_RAW_TEXT=0` 정책 유지).

## 3. Oracle

### 스키마
| 테이블 | 용도 | 비고 |
|---|---|---|
| TB_CALL_HISTORY | 통화 이력 (PBX, SIP Call-ID, 의도, 요약, 녹취 경로, 암호화 여부) | 과거 이력 50,000건 적재 (고객 5,000명 × 90일) |
| TB_UTTERANCE | 발화 (화자, 시각, 마스킹 텍스트, PII 태그, 지연) | FK → TB_CALL_HISTORY |
| TB_CUSTOMER / TB_AGENT | 고객원장 / 상담원 CTI 상태 | |
| TB_AUDIT_LOG | 녹취 청취·암호화·카드 변경 감사 | **append-only 트리거** |
| TB_LEGACY_MIGRATION_LOG | C 레거시 ↔ Oracle 정합성 (Day 5) | |

### 인덱스 튜닝: "고객 번호로 최근 상담 이력 조회" (CRM 에서 가장 많이 도는 쿼리)

`SELECT ... FROM TB_CALL_HISTORY WHERE CALLER = :1 ORDER BY STARTED_AT DESC` — 5만 건, 20회 평균 (`/api/ops/explain-plan`, CRM 화면 ⚡ 탭)

| 실행 방식 | 실행계획 | Cost | 실측 |
|---|---|---|---|
| 기본 (옵티마이저가 인덱스 선택) | `INDEX RANGE SCAN IDX_CALL_CALLER_DT` → `TABLE ACCESS BY INDEX ROWID` | **12** | **0.7ms** |
| `/*+ FULL(t) */` 강제 | `TABLE ACCESS FULL` → **`SORT ORDER BY`** | 295 | 5.2ms |

![실행계획 비교](images/crm_explain_plan.png)

- 복합 인덱스를 `(CALLER, STARTED_AT DESC)` 로 만들어 **정렬 단계(SORT ORDER BY)가 실행계획에서 사라졌다**. 인덱스가 이미 최신순으로 정렬되어 있기 때문
- 5만 건에서는 차이가 5ms 수준이지만 FULL 은 건수에 비례한다. 콜센터 이력은 하루 수십만 건씩 쌓이므로 수천만 건이 되면 초 단위
- 통계 수집(`DBMS_STATS.GATHER_TABLE_STATS`)을 적재 직후에 수행했다. 통계가 없거나 오래되면 옵티마이저가 잘못된 계획을 고를 수 있음
- `EXPLAIN PLAN` 에 들어가는 고객번호는 문자열로 결합되므로 **숫자 외 문자를 제거한 뒤** 결합 (SQL injection 차단). 나머지 SQL 은 모두 바인드 변수

## 4. 녹취 보안 (컴플라이언스)

| 통제 | 구현 | 검증 |
|---|---|---|
| 저장 암호화 | AES-256-GCM, 파일마다 랜덤 IV(12B) | `.wav.enc` 헤더 `AENC 01 02 'k1'` 확인, 복호화 결과 `RIFF WAVE 16bit stereo 16kHz` |
| 평문 미보관 | 암호화 성공 후 WAV 삭제, `.tmp` → atomic rename (반쯤 쓰인 파일 방지) | `recordings/*/*.wav` 0건 (aicc_check 가 10분 이상 남은 평문을 WARN) |
| 바꿔치기 방지 | **call_id 를 GCM AAD 로 묶음** → 다른 통화의 `.enc` 를 가리키게 해도 복호화 실패 | DB 경로를 조작해 hist-1 → 다른 통화 파일: **409**, 감사로그 `PLAY_INTEGRITY_FAIL`, critical 알람 |
| 키 로테이션 대비 | 파일 헤더에 keyId 기록 → 어떤 키로 암호화됐는지 식별, 재암호화 대상 선별 가능 | 현재 키(k1)와 다르면 명확한 오류 |
| 약한 키 방지 | 키가 32바이트가 아니면 **기동 실패** (자르거나 0 패딩하지 않음), 기본값 없음 | |
| 청취 권한 | 허용 주체 목록 외 → **403** + 감사로그 `PLAY_DENIED` + 경고 알람 | `actor=intern99` → 403 |
| 감사로그 위변조 방지 | Oracle 트리거로 TB_AUDIT_LOG 의 UPDATE/DELETE 자체를 차단 | `DELETE` → `ORA-20001: TB_AUDIT_LOG is append-only` |

![감사 로그](images/crm_audit_log.png)

## 5. 장애 훈련 ④ — CTI/CRM 다운 (`python3 scripts/drill.py crm`)

| 시각 | 이벤트 |
|---|---|
| T+0s | 1콜 발신 |
| T+15s | 통화 중 (`pbx2-1796866486.435`, CRM 상태 ACTIVE). **crm-api 중지** |
| T+39s | `CrmApiDown` 알람 (for 15s + 수집 주기), `SttCrmWebhookFailing` 알람 |
| — | STT 로그: `CRM circuit OPEN 30s - 이벤트는 버리고 STT 는 계속 동작` |
| T+78s | 통화 종료: **성공 1 / 실패 0**, STT 전사 **11/11 정상**. CRM 유실: utterance error 6 + dropped 5, call-end dropped 1 |
| T+85s | crm-api 기동, 헬스 정상 (6.9s). 이 통화는 CRM 에 ACTIVE·발화 0건·**평문 WAV 잔존** 상태 |
| T+96s | `crm_replay.py` → **ENDED, 발화 11건, 암호화 Y**. 알람 해제 |

교훈: 업무계 장애는 "통화는 정상인데 이력이 비고 **녹취가 평문으로 남는다**"는 형태로 나타난다. 그래서 재적재가 암호화까지 수행하고,
일일 점검이 평문 잔존을 잡는다. 실제로 일일 점검이 Day 1 시절(암호화 도입 전) 평문 녹취 3건을 찾아냈고 재적재로 정리했다.

## 6. 공존 배치 영향 측정 (Oracle + JVM 을 같은 호스트에 올려도 되는가)

Oracle(메모리 2.3GB)과 JVM 이 STT 와 같은 8코어 PC 에 올라갔으므로 STT 지연에 영향이 있는지 A/B 측정. 동시 2통화, 발화 22건, 녹취 JSON 의 발화별 실측 지연.

| 조건 | p50 | p95 | 통화 중 CPU (oracle / crm-api) |
|---|---|---|---|
| A1. Oracle + CRM (JVM 기동 직후) | 4.9s | 5.7s | — |
| A2. Oracle + CRM (warm) | 5.2s | 5.9s | 0.04 / 0.01 코어 |
| B. Oracle + CRM 중지 | 4.9s | 5.9s | — |

- **업무계 추가에 따른 STT 영향은 측정 오차 수준**이다. 통화 중 Oracle 0.04코어, crm-api 0.01코어
- 그런데 Day 3 의 동시 2통화 p95(4.2s)보다 1.7s 나빠졌다. A/B 모두 같으므로 원인은 Day 4 가 아니라 **호스트 부하**(측정 시 load average 4~6: 같은 PC 의 다른 프로젝트 컨테이너, IDE, 브라우저)
- 운영 시사점: 동시 2통화는 SLO 경계에 걸려 있어 **주변 부하에 흔들린다**. 용량 산정은 한계치가 아니라 **여유율(예: 30%)을 둔 값**으로 해야 하고, STT 노드는 다른 워크로드와 분리(전용 노드, K8s 라면 nodeSelector/taint)해야 한다
- Prometheus 히스토그램 버킷(5s, 6s)으로 본 p95 는 6.0s 로 거칠게 보였다. 정확한 비교는 발화별 원시 데이터로 했다

## 7. 트러블슈팅 (Day 3 의 #18 에서 이어서)

| # | 증상 | 원인 | 조치 |
|---|---|---|---|
| 19 | (협업 코드 리뷰) init SQL 주석은 "APP_USER 로 실행" | gvenzl 이미지는 initdb 스크립트를 `sqlplus / as sysdba` 로 **CDB$ROOT** 에서 실행 (entrypoint 확인). 그대로면 테이블이 CDB 의 SYS 스키마에 생성 | 스크립트 첫 줄에서 `ALTER SESSION SET CONTAINER=FREEPDB1; CURRENT_SCHEMA=AICC`, `WHENEVER SQLERROR EXIT` |
| 20 | (협업 코드) 레거시 데몬 기본 주소 10.10.2.60 | Day 3 에 Prometheus 가 쓰고 있는 IP | 10.10.2.71 로 변경 (oracle .70 / legacy .71 / crm-api .72) |
| 21 | (협업 코드) AES 키를 32B 로 자르거나 0 패딩, 기본 키가 설정 파일에 | 키를 잘못 넣어도 **약한 키로 조용히 동작** | 32B 아니면 기동 실패, 기본값 제거 → `.env`(600) |
| 22 | 바꿔치기 공격 시 HTTP 500 + 스택트레이스, 감사 기록 없음 | `AEADBadTagException` 미처리 | 409 + `PLAY_INTEGRITY_FAIL` 감사 + critical 알람 |
| 23 | 재적재한 Day 1 통화의 PBX 가 `null` 로 표시 | Day 1 JSON 엔 pbx_node 가 없어 `''` 전송 → **Oracle 은 빈 문자열을 NULL 로 저장** | 명시값(`pbx1`, 당시 단일 PBX) 전송. Oracle 이관 시 `'' = NULL` 의미 차이는 단골 함정 |
| 24 | 재적재 통화가 목록 맨 위에 (Day 1 통화가 오늘 통화처럼) | STARTED_AT 이 DB 기본값(적재 시각) | call-start 에 `started`(통화 시각) 전달. **이력의 시각은 적재 시각이 아니라 발생 시각** |
| 25 | 재적재 2회차에 ENCRYPTED_YN 이 N 으로 돌아감 | call-end 가 경로만 갱신, 플래그는 암호화 수행 시에만 Y | 경로가 `.enc` 면 Y (`CASE WHEN ? LIKE '%.enc'`). 재실행 시 skip 확인으로 멱등성 검증 |
| 26 | 화면을 열기만 했는데 감사로그에 PLAY_RECORDING 6건 | `<audio>` 가 기본 preload 로 녹취를 미리 받음 = 복호화 요청 → **감사로그 오염** | `preload="none"`: 재생 버튼을 눌러야 요청. 감사로그는 "실제로 들었는가"를 남겨야 의미가 있음 |
| 27 | 동시 2통화 SttLatencyHigh (p95 5.9s) | §6 — 업무계 아님, 호스트 부하 | A/B 로 원인 배제, 용량 여유율 필요성 문서화 |

## 8. 남은 한계 (운영이라면)

| 항목 | 현재 (데모) | 운영 |
|---|---|---|
| 청취자 인증 | `?actor=` 파라미터 신뢰 | SSO/JWT 에서 주체 추출, 역할(RBAC) 기반 |
| 키 관리 | `.env` 파일 | KMS/HSM, 봉투 암호화(파일별 DEK + KEK), 정기 로테이션 |
| 감사로그 | 트리거로 DML 차단 (DBA 는 트리거 비활성 가능) | Oracle Unified Auditing, WORM 스토리지/외부 SIEM 이중 적재 |
| STT→CRM 전달 | 메모리 큐 (STT 재기동 시 큐 내용 유실 → 재적재로 보완) | Kafka 등 영속 큐 / Outbox 패턴 |
| 전사 JSON | 마스킹본이지만 평문 파일 | 함께 암호화하거나 DB 에만 보관 |
| 카드 변경 | `@Transactional` 안에서 레거시 TCP 호출 (Day 5) | 분산 트랜잭션 회피: Oracle 커밋 후 레거시 반영 + 정합성 대사(SHADOW 로그) |

## 9. 설계 판단 요약

- **Java/Oracle 연동** → Spring Boot 로 CTI/CRM API 를 만들어 실시간 STT 와 연동했고, Oracle 에서 실행계획으로 복합 인덱스 효과(정렬 제거, cost 295→12)를 확인했다
- **업무 시스템 장애 시 콜센터 영향** → 통화·전사·업무계를 비동기 큐와 서킷브레이커로 분리. 훈련에서 CRM 다운 중에도 통화 100%, 전사 100%. 누락 이력은 원장(JSON)에서 멱등 재적재
- **녹취 보안** → 암호화만이 아니라 평문 미보관, 파일 바꿔치기 방지(AAD), 청취 권한 + 거부까지 감사, 감사로그 위변조 차단, 그리고 이것들이 **지켜지고 있는지 점검**(평문 잔존 체크, 알람)
- **Oracle 이관 주의점** → `'' = NULL`, 시각 컬럼의 의미(발생 vs 적재), 통계 수집, 바인드 변수
