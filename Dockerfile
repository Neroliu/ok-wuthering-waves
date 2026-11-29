# OK-WW Headless Cloud Gaming Container (Linux)
#
# Reference: StarRailAssistant Dockerfile architecture.
# Zero-invasion plugin deployment: runs ok-wuthering-waves with Headless Chromium
# against https://mc.kurogames.com/cloud/#/ and exposes Web Console + REST API on :5074.
#
# Build: docker build -t ok-ww-headless .
# Run:   docker compose up -d --build

FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OKWW_HOST=0.0.0.0 \
    OKWW_PORT=5074 \
    OKWW_HEADLESS=true \
    OKWW_MUTE_AUDIO=true \
    OKWW_BROWSER_PATH=/usr/bin/chromium \
    TZ=Asia/Shanghai

# System Chromium + CJK fonts (required for Chinese cloud game UI & OCR) + OpenCV/ONNX libs + tini
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates \
        chromium \
        fonts-noto-cjk \
        libatomic1 \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
        libnss3 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libdrm2 \
        libxkbcommon0 \
        libxcomposite1 \
        libxdamage1 \
        libxfixes3 \
        libxrandr2 \
        libgbm1 \
        libasound2 \
        tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install cross-platform dependencies + ok-script without Windows-only packages
COPY plugins/headless_cloud/requirements.txt /tmp/requirements-headless.txt
RUN pip install --no-cache-dir -r /tmp/requirements-headless.txt \
    && pip install --no-cache-dir --no-deps ok-script==3.0.15b2 \
    && rm -f /tmp/requirements-headless.txt

# Copy repository source, assets, templates, models, and headless plugin
COPY config.py main_headless.py ./
COPY src ./src
COPY assets ./assets
COPY icons ./icons
COPY i18n ./i18n
COPY ok_templates ./ok_templates
COPY plugins ./plugins

COPY scripts/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Persistent volumes: task & plugin configs, Chromium login profiles, and logs/screenshots
VOLUME ["/app/configs", "/app/cache/playwright_headless", "/app/logs"]

EXPOSE 5074

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/docker-entrypoint.sh"]
