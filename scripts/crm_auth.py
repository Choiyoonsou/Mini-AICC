"""운영 스크립트용 CRM 인증 헤더. 토큰은 환경변수 또는 .env 의 CRM_TOKEN_OPS"""
import os
from pathlib import Path


def headers():
    token = os.environ.get("CRM_TOKEN_OPS", "")
    env = Path(__file__).resolve().parent.parent / ".env"
    if not token and env.is_file():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("CRM_TOKEN_OPS="):
                token = line.split("=", 1)[1].strip()
    if not token:
        raise SystemExit("CRM_TOKEN_OPS 없음 - ./scripts/init_env.sh 를 먼저 실행")
    return {"Authorization": "Bearer " + token}
