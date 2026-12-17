FROM python:3.12-slim

ENV DEBIAN_FRONTEND=noninteractive \
    HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH \
    POE2BRAIN_CACHE_DIR=/home/user/.cache/poe2brain \
    POE2BRAIN_REALM=international \
    PYTHONUNBUFFERED=1 \
    PORT=7860

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    build-essential \
    zlib1g-dev \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN useradd -m -u 1000 user

WORKDIR /app

# Bump POE2BRAIN_SYNC_REV (or upstream pyproject.toml version) to force-pull latest poe2brain main
ARG POE2BRAIN_SYNC_REV=540420a
ADD https://raw.githubusercontent.com/lifan-builds/poe2brain/main/pyproject.toml /tmp/poe2brain-pyproject.toml
RUN echo "poe2brain_sync=${POE2BRAIN_SYNC_REV}" \
    && git clone --depth 1 https://github.com/lifan-builds/poe2brain.git /app/poe2brain \
    && git -C /app/poe2brain rev-parse --short HEAD

COPY requirements.txt /app/requirements.txt

RUN pip install --no-cache-dir -e /app/poe2brain \
    && pip install --no-cache-dir -r /app/requirements.txt \
    && mkdir -p /home/user/.cache/poe2brain \
    && chown -R user:user /app /home/user/.cache/poe2brain

USER user

RUN bash /app/poe2brain/scripts/bootstrap_pob2.sh \
    && python -c "from poe2brain.config import get_pob2_paths; p = get_pob2_paths(); assert p.is_ready, p"

COPY --chown=user:user agent_bridge.py /app/agent_bridge.py
COPY --chown=user:user app.py /app/app.py
COPY --chown=user:user static /app/static

RUN python -c "import asyncio, app, agent_bridge; agent_bridge.ensure_default_realm(); print('Startup OK:', agent_bridge.POE2_PATCH, len(asyncio.run(agent_bridge.get_tool_specs('core'))), len(asyncio.run(agent_bridge.get_tool_specs('full'))))"

EXPOSE 7860 8080

CMD ["sh", "-c", "exec uvicorn app:app --host 0.0.0.0 --port ${PORT:-7860}"]
