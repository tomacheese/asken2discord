FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    STATE_FILE=/state/state.json \
    COOKIE_FILE=/state/cookies.json \
    VERIFICATION_CODE_FILE=/data/verification_code.txt \
    VERIFICATION_POLL_INTERVAL_SECONDS=60 \
    VERIFICATION_POLL_TIMEOUT_SECONDS=10800 \
    CHROMIUM_PATH=/usr/bin/chromium \
    DATA_DIR=/data \
    ASKEN_TRACK_DAYS=2 \
    INTERVAL_SECONDS=1800

# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends chromium \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY entrypoint.sh .
RUN chmod +x entrypoint.sh

# uid 1000 は一般的なシングルユーザーのホストの既定値に合わせている。これにより
# --user を指定しなくても、バインドマウントした state / data ディレクトリに書き込める。
RUN useradd --create-home --uid 1000 app \
    && mkdir -p /state /data \
    && chown -R app:app /state /data
USER app

ENTRYPOINT ["./entrypoint.sh"]
