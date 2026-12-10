# 오프라인 한국어 TTS: VITS(piper/mimic3, KSS 음성) + espeak-ng 음소 변환 + onnxruntime (CPU)
#  - MeloTTS(KR) 도 시험했으나 CPU 4스레드에서 RTF 1.0 (4초 음성에 4초), 메모리 1.9GB -> 실시간 응답 불가
#  - 이 모델: RTF ~0.06 (4초 음성에 0.27초), 모델 60MB
#  - 모델은 빌드 시 받아 이미지에 포함 -> 런타임 외부 호출 없음 (폐쇄망 전제)
#  ※ KSS 데이터셋 라이선스는 CC BY-NC-SA 4.0 (비상업). 상용은 라이선스 확보된 음성/엔진 필요
FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends curl bzip2 && rm -rf /var/lib/apt/lists/*
RUN pip install piper-phonemize==1.1.0 onnxruntime==1.20.1 "numpy<2.3" aiohttp==3.11.11
WORKDIR /srv
RUN curl -fsSL https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-mimic3-ko_KO-kss_low.tar.bz2 \
      | tar xj && mv vits-mimic3-ko_KO-kss_low model && rm -rf model/espeak-ng-data
COPY server.py .
EXPOSE 8100
CMD ["python", "server.py"]
