# Moltbook <-> Mycelium bridge. Runs on the compose network next to the Mycelium backend, so it
# reaches it directly at http://mycelium-backend:8000 (no public tunnel) and keeps its state on a volume.
# Build context is this bridge/ folder (see docker-compose.yml); bridge/.dockerignore is an allow-list.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

# The bridge drives Mycelium (room/board/memory/coordinate) by shelling out to the official CLI,
# the same way the Hermes agents do (see hermes/Dockerfile) — one thing to track the backend's wire
# protocol, instead of this file hand-rolling HTTP calls against endpoints that change every release.
ARG MYCELIUM_VERSION=3.0.83
ARG MYCELIUM_INSTALL_URL=https://mycelium-io.github.io/mycelium/install.sh
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSL "${MYCELIUM_INSTALL_URL}" | bash -s -- --version "${MYCELIUM_VERSION}" --client-only \
 && cp -f /root/.local/bin/mycelium /usr/local/bin/mycelium \
 && chmod 755 /usr/local/bin/mycelium /root \
 && chmod -R a+rX /root/.local \
 && mycelium --version

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bridge_service.py summariser_module.py solver.py run_bridge.py observability.py turn_text.py ./
COPY tests/ ./tests/
RUN useradd -m -u 10001 bridge && mkdir -p /data && chown bridge /data
USER bridge
ENTRYPOINT ["python", "run_bridge.py"]
CMD ["--help"]
