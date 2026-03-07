# ──────────────────────────────────────────────────────────────────────────
# tooloo-danger-room  —  Standalone Danger Room CI Service [DR-3]
# Wave 25, 2026-03-03
#
# Usage:
#   docker build -f DMZ/danger_room/Dockerfile -t tooloo-danger-room .
#   docker run -p 8001:8001 \
#     -e DANGER_ROOM_API_KEY=your-secret \
#     -e DANGER_ROOM_MODE=service \
#     tooloo-danger-room
#
# The service exposes the DangerRoomService FastAPI application on port 8001.
# Endpoints:
#   POST /ci/run          — run the test suite (requires Bearer auth)
#   GET  /ci/health       — liveness probe (no auth)
#   GET  /ci/last-result  — last CI result (requires Bearer auth)
# ──────────────────────────────────────────────────────────────────────────

# ── Stage 1: Builder ──────────────────────────────────────────────────────
FROM python:3.12-slim AS builder

WORKDIR /build

# Install build deps
RUN pip install --upgrade pip

# Copy only requirements first for layer caching
COPY pyproject.toml ./
RUN pip install --no-cache-dir \
    fastapi \
    uvicorn[standard] \
    httpx \
    pytest \
    pytest-asyncio \
    ruff \
    && pip install --no-cache-dir -e . 2>/dev/null || true

# ── Stage 2: Runtime ─────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy only the files needed by DangerRoomService
COPY core/ ./core/
COPY backend/ ./backend/
COPY tooloo-dna/ ./tooloo-dna/

# Environment defaults (overridden in docker-compose / Railway / Fly)
ENV DANGER_ROOM_MODE=service \
    DANGER_ROOM_API_KEY="" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8001

# Health check — calls the unauthenticated liveness endpoint
HEALTHCHECK --interval=30s --timeout=10s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://localhost:8001/ci/health')" || exit 1

CMD ["uvicorn", "core.engine.danger_room_service:app", \
     "--host", "0.0.0.0", "--port", "8001", "--workers", "1"]
