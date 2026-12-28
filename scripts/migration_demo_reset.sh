#!/usr/bin/env bash
# 차세대 전환 데모 초기화: LEGACY 모드 + 데이터 결함 2종 재현
#   1) 이관 결함: Oracle 의 박지훈(01012340003) 로밍요금 11000 -> 1100 (이관 배치 자릿수 절삭)
#   2) 채널 직접 변경: 대리점 채널이 레거시 원장에서 홍길동(01012345678) 카드를 바꿨고 차세대엔 미반영
# 이후 데모: CRM(:8090) 전환 관리 -> SHADOW -> 비교 40건 -> NEXTGEN 시도(차단) -> 대사 보정 -> 비교 -> NEXTGEN
set -euo pipefail
cd "$(dirname "$0")/.."
source .env

curl -sf -XPOST localhost:8090/api/crm/mode -H 'Content-Type: application/json' \
  -H @<(printf 'Authorization: Bearer %s' "$CRM_TOKEN_OPS") \
  -d '{"mode":"LEGACY"}' >/dev/null
docker exec -i oracle sqlplus -s "AICC/${AICC_DB_PASSWORD}@FREEPDB1" >/dev/null <<'SQL'
UPDATE TB_CUSTOMER SET ROAMING_FEE = 1100 WHERE PHONE = '01012340003';
COMMIT;
SQL
# 레거시 원장 직접 변경 (CRM 을 거치지 않는 전문 1건)
docker exec crm-api sh -c "printf '%-8s%-16s%-24s%-80s' UPD_CARD 01012345678 AGENCY-CH 4000123412341234 \
  | timeout 3 nc 10.10.2.71 7000 | head -c 100"; echo
echo "초기화 완료: 모드=LEGACY, 결함 2건 재현 -> http://localhost:8090"
