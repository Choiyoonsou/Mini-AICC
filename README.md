

https://github.com/user-attachments/assets/e1707d88-df82-4143-8197-ef86a3e8c91e

# mini Agentic AICC

**Agentic AICC(AI 컨택센터) 축소판.** AI 상담원이 전화를 먼저 받아 업무 위험도를 판단하고,
**금전·본인정보는 고정 시나리오 / 단순 안내는 LLM 에이전트 / 나머지는 담당 부서 상담원**으로 나눠 처리한다.
SBC·PBX 통화 경로부터 실시간 STT, CTI/CRM, 레거시 원장, 모니터링·장애 훈련까지 컨택센터 전 구간을 직접 구성했다.

![실시간 호 흐름](docs/images/voicebot_flow.png)

```mermaid
flowchart LR
  C["고객<br/>브라우저 · 휴대폰"] --> SBC["SBC<br/>Kamailio · rtpengine"] --> PBX["PBX 이중화<br/>Asterisk"]
  PBX --> O{"오케스트레이터<br/>업무 위험도 판정"}
  O -->|"금전 · 본인정보"| S["고정 시나리오"]
  O -->|"단순 안내"| A["LLM 에이전트<br/>자료 근거 + 답변 검증"]
  O -->|"해지 · 장애 · 분실 · 환불"| H["부서별 상담원"]
  S --> CRM["CTI/CRM<br/>Java · Oracle · C 레거시"]
  H -->|"대화 맥락 전달"| CRM
  H --> STT["실시간 STT<br/>개인정보 마스킹"] --> CRM
```

- **LLM 에 맡기지 않는 것을 먼저 정했다**: 금전 단어가 있으면 LLM 판단보다 앞선 규칙이 차단하고, 시나리오가 없으면 사람에게 넘긴다
- **LLM 답변은 검증 후 말한다**: 금액, 자료에 없는 숫자, 처리 약속이 섞이면 버리고 검수된 원문을 읽는다
- **전부 로컬에서 동작한다**: STT·LLM·TTS 모두 CPU, 통화 내용을 외부 API 로 보내지 않음

## 웹 화면 (데모는 브라우저 하나로)

| 화면 | 주소 | 내용 |
|---|---|---|
| **Agentic AICC (메인)** | http://localhost:8110 | 브라우저 전화(마이크 / 녹음 시나리오 A~G), 실시간 호 흐름도, 턴별 응답 지연 + 아래 화면을 탭으로 통합 |
| 데모 콘솔 | http://localhost:8000 | 실시간 구성도, 시나리오 버튼(통화 발신·장애 주입·복구), 알람, 이벤트 로그 + 아래 두 화면을 탭으로 통합 |
| 상담원 화면 | http://localhost:8080 | 고객/상담원 실시간 전사, 개인정보 마스킹 표시 |
| 통합 상담 CRM | http://localhost:8090 | 로그인 필요: `agent1` / `qa_supervisor` / `ops_admin`, 비밀번호는 `.env` 의 `CRM_PW_*`. Java/Oracle: Screen Pop 고객원장, CTI 상태, 상담이력·LLM 요약, 암호화 녹취 청취, 감사로그, 실행계획 비교, **차세대 전환 관리**(LEGACY→SHADOW→NEXTGEN, 게이트, 대사, 전문 원문) |
| 운영 대시보드 | http://localhost:3000 | Grafana: PBX 상태, 착신 분배, STT 지연/대기열, CPU, 알람, 로그 |
| 알람 규칙 | http://localhost:9091/alerts | Prometheus 알람 22종 |

## 모니터링 · 데이터 흐름

통화 한 건이 지나가는 경로와 그때의 지표를 실시간으로 볼 수 있다. 맨 위 사진이 AI 상담 통화의 호 흐름도이고, 아래는 상담원 구간과 운영 화면이다.

**Grafana 운영 대시보드**: 각 서비스의 지표를 Prometheus 가 수집하고 Grafana 가 표시한다 (로그는 Loki).
PBX 2대의 착신 분배, STT 지연·대기열, CPU, RTP 손실률을 한 화면에서 본다.
아래는 동시 2콜 부하 시험 중 화면으로, STT 지연 p95 가 기준선(점선, 5초)을 넘어 `SttLatencyHigh` 알람이 발생한 상태다.

![Grafana 운영 대시보드](docs/images/grafana_live.png)

**데모 콘솔**: 왼쪽은 고객 → SBC → PBX → STT → CRM → 레거시 원장 순서의 구성도와 서비스별 상태, 오른쪽은 실시간 전사(전화번호·카드번호 마스킹)다.

![데모 콘솔](docs/images/console_live.png)

**상담원 CRM**: 봇이 상담원에게 넘기면 고객 원장과 봇 대화 내용, 이관 사유가 자동으로 뜬다.

![상담원 CRM](docs/images/crm_bot_handoff.png)

## 보안 점검

통화 경로를 8개 구간으로 나눠 취약점을 점검하는 도구 `secaudit` 을 만들고, 가장 취약하게 나온 CRM 부터 고쳤다. 결과는 Grafana 에서 본다.

| | 처음 | 수정 후 |
|---|---|---|
| CRM 구간 위험 점수 | 36 | **0** |
| 치명 취약점 | 3건 | **0건** |
| CRM 화면에서 실행된 공격 코드(XSS) | 38개 | **0개** |

- CRM 에 로그인과 역할별 권한을 넣고, 녹취 청취 권한과 감사로그를 실제 로그인한 사용자 기준으로 바꿨다
- 높음 등급 3건(데모 콘솔·STT 화면의 외부 사이트 요청 차단, Docker 소켓)은 아직 남아 있다
- 점수 기준, 수정 과정, 도구가 놓쳤던 것: [docs/day8.md](docs/day8.md)

![보안 취약점 대시보드](docs/images/grafana_security.png)

## 구성
| 서비스 | 역할 | 기술 |
|---|---|---|
| sbc | SBC 시그널링 (외부/내부망 분리, ACL, 플러딩 방어, PBX 헬스체크·페일오버) | Kamailio 5.7 |
| rtpengine | SBC 미디어 앵커링 | rtpengine 11.5 |
| pbx / pbx2 | PBX / IVR, Active-Active 이중화 | Asterisk 20 (PJSIP, ARI) |
| stt | 미디어 포크 수신 → 실시간 STT → 마스킹 → 상담원 화면, 녹취 | Python, faster-whisper, webrtcvad |
| customer / agent | 고객 / 상담원 단말, 부하 발생기 | SIPp 3.7 |
| prometheus / grafana | 메트릭 수집·알람 / 대시보드 | Prometheus 3, Grafana 11 |
| loki / alloy | 로그 수집·검색 (ELK 대체: 메모리 제약) | Loki 3, Grafana Alloy |
| cadvisor | 컨테이너 CPU/메모리 | cAdvisor |
| crm-api | CTI/CRM API: STT 이벤트 수신, Screen Pop, 상담이력, 녹취 AES-256-GCM 암호화·청취 통제 | Java 21, Spring Boot 3.3, JdbcTemplate |
| oracle | 상담이력·발화·고객원장·감사로그(append-only), 전환 모드 | Oracle Database 23ai Free |
| legacy-billing | 레거시 영업전산망 (TCP 128B/256B 고정길이 전문, 고정길이 레코드 원장 파일) | C (pthread, POSIX socket) |
| ollama | 통화 후 상담 요약 + 보이스봇 의도 분류·안내 답변 | qwen2.5 0.5B(요약) · EXAONE 3.5 2.4B(봇), CPU 4코어 |
| voicebot | AI 상담원: 오케스트레이터, 시나리오·에이전트·이관, 말 끊기(barge-in), DTMF 본인확인 | Python, ARI ExternalMedia, webrtcvad |
| tts | 오프라인 한국어 음성 합성 | VITS (ONNX, CPU) |
| sbc-lan | 휴대폰(Linphone) 전용 입구, 기본 꺼짐 (`scripts/linphone.sh`) | Kamailio, rtpengine |
| console | 데모 콘솔 (Docker API 로 시나리오 실행) | Python aiohttp |

## 실행
필요한 것: Linux, Docker + Docker Compose, 메모리 16GB (전체 기동 시 약 11GB 사용), Python 3.8 이상. 보안 점검은 PyYAML 도 필요 (`pip install pyyaml`).
비밀번호와 토큰은 저장소에 없다. `init_env.sh` 가 받은 사람의 PC 에서 새로 만들고, CRM 로그인 비밀번호는 `grep CRM_PW .env` 로 확인한다.

```bash
git clone https://github.com/Choiyoonsou/Mini-AICC.git && cd Mini-AICC
# 최초 1회: 비밀값 생성 (.env 는 공유 금지. 운영은 Vault/KMS 주입)
./scripts/init_env.sh                  # CRM 로그인 비밀번호(CRM_PW_*)와 서비스 토큰도 함께 생성
docker compose up -d --build
./scripts/gen_audio.sh                 # 상담 대화 TTS 음원 생성 (최초 1회)
docker exec ollama ollama pull qwen2.5:0.5b      # 통화 요약 (최초 1회)
docker exec ollama ollama pull exaone3.5:2.4b    # AI 상담원 (최초 1회)
# -> http://localhost:8110
```

## CLI
```bash
docker build -t aicc-e2e - <<< $'FROM mcr.microsoft.com/playwright/python:v1.49.0-jammy\nRUN pip install -q playwright==1.49.0'   # 최초 1회
docker run --rm --network host -v $PWD/scripts:/s aicc-e2e python /s/bot_e2e.py A   # AI 상담 E2E (A~G, 실제 수신 음성까지 검사)
docker run --rm --network none -v $PWD:/w:ro aicc-e2e python /w/scripts/crm_xss_e2e.py   # CRM 화면 XSS 회귀 테스트 (DB 사용 안 함)
docker exec voicebot python -m voicebot.route_eval   # 오케스트레이터 분기 평가
./scripts/linphone.sh up|info|down     # 휴대폰으로 걸기

./scripts/call.sh                      # 1콜 (상담 대화 76초)
CPS=4 ./scripts/call.sh 4 4            # 동시 4콜
python3 scripts/aicc_check.py          # 일일 점검 (종료코드 0/1/2 = OK/WARN/CRIT)
python3 -m secaudit --live --publish   # 보안 취약점 점검 + Grafana "보안 취약점" 갱신, 상세 http://localhost:8120 (종료코드 0/1/2)
python3 scripts/loadtest.py 1,2,3,4,6  # 용량 측정 -> docs/capacity_raw.md
python3 scripts/drill.py pbx|stt|loss|crm|legacy  # 장애 훈련 + 타임라인
python3 scripts/crm_replay.py [YYYYMMDD]   # CRM 장애 중 누락된 상담이력 재적재 + 평문 녹취 암호화 (멱등)
./scripts/migration_demo_reset.sh          # 차세대 전환 데모 초기화 (LEGACY + 데이터 결함 2종 재현)
docker run --rm --network mini-aicc_core_net -v $PWD:/w:ro python:3.12-slim \
  python -I /w/scripts/eval_llm.py qwen2.5:0.5b qwen2.5:1.5b   # 요약 LLM 모델 비교 평가
docker exec stt python /srv/tools/eval_asr.py   # ASR 설정별 인식률(CER) 비교

./scripts/capture.sh start mycall      # SBC 외부/내부망 패킷 캡처
./scripts/capture.sh stop              # -> captures/mycall.pcap
./scripts/capture.sh sngrep            # 실시간 SIP 래더 (q 로 종료)
```

## 운영 명령
```bash
docker exec sbc kamcmd dispatcher.list           # PBX 헬스 상태 (AP=정상, I*=비활성)
docker exec sbc kamcmd rtpengine.show all        # rtpengine 연결 상태
docker exec pbx asterisk -rx "pjsip show contacts"
docker logs -f sbc | grep -E "INBOUND|DISPATCH|FAILOVER|ACL|PIKE"
docker logs -f stt | grep -vE "httpx"           # 포크/인식 결과/지연
curl -s localhost:8080/healthz                    # STT 상태 (ASR 로딩, PBX 별 ARI 연결)
ls recordings/$(date +%Y%m%d)/                    # 녹취(*.wav.enc 암호화) + 전사(JSON, 마스킹본)
curl -s localhost:8090/actuator/health            # CRM API + Oracle 연결
source .env; curl -s -H "Authorization: Bearer $CRM_TOKEN_OPS" localhost:8090/api/crm/cutover-readiness  # NEXTGEN 전환 게이트 (SHADOW 일치율)

# K8s (kind) — crm-api 를 K8s 에도 배포 (http://localhost:8091, compose 판 8090 과 같은 Oracle 공유)
sed "s#__REPO__#$PWD#" k8s/kind-config.yaml | kind create cluster --config - && docker network connect --ip 10.10.2.80 mini-aicc_core_net aicc-control-plane
./scripts/ci_local.sh --deploy                    # CI(테스트·C 전문·매니페스트) 통과 시 배포
./scripts/k8s_deploy.sh v9                        # 배포: 롤아웃 게이트 + 스모크 + 실패 시 자동 롤백
./scripts/k8s_deploy.sh v10 --fault db            # 장애 릴리스 재현 (crash | db) -> 자동 롤백
python3 scripts/k8s_rolling_probe.py --seconds 60 # 배포 중 무중단 측정 (다른 터미널에서 배포)
kubectl --context kind-aicc -n aicc get pods -L version
docker exec crm-api sh -c "printf '%-128s' HEALTH | nc 10.10.2.71 7000"   # C 레거시 HEALTH 전문
source .env && docker exec -it oracle sqlplus AICC/$AICC_DB_PASSWORD@FREEPDB1
```

## 진행
- [x] Day 1 — 착신 호 경로 (SBC/PBX/IVR/상담원), 패킷 분석 → [docs/day1.md](docs/day1.md)
- [x] Day 2 — 통화 음성 포크 → 실시간 STT → 상담원 화면, 녹취, 개인정보 마스킹 → [docs/day2.md](docs/day2.md)
- [x] Day 3 — PBX 이중화, 관측성(Prometheus/Grafana/Loki), 용량 산정, 장애 훈련, 운영 자동화, 데모 콘솔 → [docs/day3.md](docs/day3.md)
- [x] Day 4 — Java Spring CTI/CRM + Oracle, STT 연동(비동기·장애 격리), 녹취 암호화·접근 통제·감사, 인덱스 튜닝, CRM 장애 훈련/재적재 → [docs/day4.md](docs/day4.md)
- [x] Day 5 — C 레거시 전문 데몬, Strangler Fig 전환(SHADOW·게이트·대사·롤백), 레거시 장애 훈련(서킷브레이커), CPU LLM 요약(모델 평가·환각 검증·STT 부하 연동) → [docs/day5.md](docs/day5.md)
- [x] Day 6 — kind K8s 배포(crm-api), 무중단 롤링(preStop·graceful 유무 2.5%→0%), 장애 릴리스 자동 롤백, startupProbe 로 설정오류 차단(34%→0%), CI(GitHub Actions + 로컬 러너) → [docs/day6.md](docs/day6.md)
- [x] Day 7 — AI 보이스봇(WebRTC·오프라인 TTS·의도 분류·DTMF 본인확인), 부서별 상담원 연결, 실시간 호 흐름도 → [docs/day7.md](docs/day7.md)
- [x] Day 8 — 보안 점검 도구(정적 31종 + 실측 6종), CRM 인증·권한·파일 경로·XSS 수정(위험 점수 36→0) → [docs/day8.md](docs/day8.md)
