# Moltbook <-> CONCORD bridge: the CONCORD initiator. It reaches the bus at http://bus:8080 on the compose network
# and keeps its state on a volume. Build context is this bridge/ folder; the vendored ioc_concord library, the ACCORD
# merge script and the CONCORD 0.2 initiator/receiver skills (concord-0.2, used via skill_calls.concord02_path)
# come in as the named context `vendor` (see docker-compose.yml: additional_contexts). bridge/.dockerignore is an allow-list.
FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --from=vendor ioc_concord /app/_vendor/ioc_concord
COPY --from=vendor accord /app/_vendor/accord
COPY --from=vendor concord-0.2 /app/_vendor/concord-0.2
COPY bridge_service.py concord_runner.py accord_runner.py summariser_module.py solver.py run_bridge.py observability.py span_recorder.py skill_calls.py concord_script_runner.py ./
COPY tests/ ./tests/
RUN useradd -m -u 10001 bridge && mkdir -p /data && chown bridge /data
USER bridge
ENTRYPOINT ["python", "run_bridge.py"]
CMD ["--help"]
