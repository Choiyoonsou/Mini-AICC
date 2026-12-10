#!/usr/bin/env bash
# 테스트 음원 생성 (8kHz mono mu-law WAV) -> sipp/audio/
#   ./scripts/gen_audio.sh        # 상담 대화 TTS (stt/tools/dialog.json, gTTS 사용 - 인터넷 필요)
#   ./scripts/gen_audio.sh beep   # Day 1 비프음
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "${1:-tts}" = "beep" ]; then
  docker run --rm -v "$PWD/sipp/audio:/audio" mini-aicc-customer bash -c '
    sox -n -r 8000 -c 1 -e mu-law /audio/customer.wav synth 0.5 sine 440 pad 0 0.5 repeat 9
    sox -n -r 8000 -c 1 -e mu-law /audio/agent.wav    synth 0.3 sine 880 pad 0 0.7 repeat 9'
else
  docker run --rm -v "$PWD/sipp/audio:/audio" -v "$PWD/stt/tools:/srv/tools:ro" \
    mini-aicc-stt python /srv/tools/gen_tts.py /srv/tools/dialog.json /audio
fi
ls -l sipp/audio/
# 상담원 SIPp 는 상주 프로세스라 음원을 메모리에 캐시함 -> 재시작해야 새 음원 반영
docker compose restart agent >/dev/null 2>&1 && echo "agent(SIPp) restarted to reload audio" || true
