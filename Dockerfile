# syntax=docker/dockerfile:1
FROM python:3.12-slim AS deps
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt requirements-pets.txt /tmp/
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/venv/bin/pip install --no-cache-dir \
        torch torchvision \
        --index-url https://download.pytorch.org/whl/cu130 \
    && /opt/venv/bin/pip install --no-cache-dir -r /tmp/requirements-pets.txt

FROM python:3.12-slim
ARG GIT_SHA=dev
LABEL org.opencontainers.image.source="https://github.com/danny-white/photo-culling" \
      org.opencontainers.image.revision="${GIT_SHA}"

RUN apt-get update && apt-get install -y --no-install-recommends \
        libimage-exiftool-perl \
        libgl1 \
        libglib2.0-0 \
        libgomp1 \
        findutils \
        hugin-tools \
        enblend \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/trial_out /app/review/cache /app/models \
    && chown -R 1000:1000 /app

COPY --from=deps /opt/venv /opt/venv
WORKDIR /app
COPY photo_cull.py gpu_queue.py hdr_merge.py linear_dng.py pano_hugin.py pano_render.py merge_pipeline.py ./
COPY eval/evalcommon.py ./eval/evalcommon.py
COPY review/ ./review/
COPY ops/ ./ops/
# Only its version, for /m/api/waiting: the plug-in itself runs in Lightroom on the Mac.
COPY lightroom-plugin/AICull.lrplugin/Info.lua ./lightroom-plugin/AICull.lrplugin/Info.lua

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONPATH="/app" \
    PYTHONUNBUFFERED=1 \
    OPENBLAS_NUM_THREADS=1 \
    GIT_SHA="${GIT_SHA}"

USER 1000:1000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/m/api/ping', timeout=3).close()"]
CMD ["python", "/app/review/server.py", "--db", "/app/trial_out/trial.db", "--log", "/app/trial_out/run.log", "--annotations", "/app/trial_out/annotations.db", "--folders", "/mnt/passport/Pictures/2024", "/mnt/passport/Pictures/2025", "--server-pidfile", "/app/trial_out/review-server.pid", "--host", "127.0.0.1", "--host", "100.82.57.4", "--port", "8000"]
