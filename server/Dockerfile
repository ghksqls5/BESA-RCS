# BESA 램프 서버 (램프 보드 WSS 접속 + REST :8000)
# mDNS 로 보드를 찾으므로 network_mode: host 로 실행해야 한다 (deploy/docker-compose.yml)
FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api.py cli.py fleet.yaml ./
COPY vesalamp ./vesalamp
COPY cert ./cert

ENV PYTHONIOENCODING=utf-8 \
    PYTHONUNBUFFERED=1 \
    VESALAMP_PORT=8000 \
    VESALAMP_STATE=/data/state.json

EXPOSE 8000

CMD ["python", "api.py"]
