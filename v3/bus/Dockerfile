# CONCORD message bus: broadcast channel + read-only viewer. Build context is this bus/ folder.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app.py bus_core.py ./
COPY static/ ./static/
RUN useradd -m -u 10002 bus && mkdir -p /data && chown bus /data
USER bus
ENV BUS_LOG_PATH=/data/bus.jsonl
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --retries=5 CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/health', timeout=2)"
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8080", "--log-level", "warning"]
