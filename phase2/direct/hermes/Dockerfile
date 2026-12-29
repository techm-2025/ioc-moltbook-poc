# syntax=docker/dockerfile:1
# Hermes agent image for the ACCORD / CONCORD panel. No coordination CLI is installed: the agent runs the
# `ioc_protocol` plugin (hermes/agents/common/plugins/ioc_protocol), which takes part in both protocols.
# The vendored protocol files (ACCORD handlers, the CONCORD 0.2 receiver script) are mounted read-only at
# /opt/vendor by docker-compose.yml and copied into the plugin by the boot-time seed script.
#
# Build:  docker compose build
# Pinned, so that a rebuild does not change Hermes between runs.
ARG HERMES_BASE=nousresearch/hermes-agent:v1.0.4@sha256:d4d5a7ccb8970eb225a094b96e310c3ab72f7ce271d79e9c54e91b5e7bf2bd7b
FROM ${HERMES_BASE}

USER root

# SCOPE tracing: the Observe SDK for the scope_observe plugin. Installed --no-deps on top of the
# OpenTelemetry 1.45 packages Hermes already ships (a full install adds ~80 packages); the venv has no pip,
# so ensurepip brings one in for this step and it is removed again. Does nothing unless OTLP_HTTP_ENDPOINT is set.
RUN /opt/hermes/.venv/bin/python -m ensurepip --default-pip \
 && /opt/hermes/.venv/bin/python -m pip install --no-cache-dir --no-deps --disable-pip-version-check --timeout 60 --retries 8 \
      "ioa-observe-sdk==1.0.56" "opentelemetry-exporter-otlp-proto-grpc==1.45.2" \
      "opentelemetry-instrumentation==0.66b2" "opentelemetry-instrumentation-logging==0.67b1" \
      "opentelemetry-instrumentation-threading==0.67b1" "opentelemetry-semantic-conventions-ai==0.5.1" \
      "opentelemetry-util-http==0.67b1" "colorama==0.4.6" "deprecated==3.0.1" "wrapt==2.5.2" \
 && /opt/hermes/.venv/bin/python -m pip uninstall -y --disable-pip-version-check pip \
 && /opt/hermes/.venv/bin/python -c "from ioa_observe.sdk import Observe; from ioa_observe.sdk.tracing.tracing import TracerWrapper"

# Boot-time seeding of the agent definition (SOUL.md, config.yaml, the ioc_protocol plugin) from
# hermes/agents, mounted read-only at /opt/agent-def. s6 runs /etc/cont-init.d/* in order on every
# container start, after 01-hermes-setup.
COPY agent-seed.sh /etc/cont-init.d/03-agent-seed
RUN sed -i 's/\r$//' /etc/cont-init.d/03-agent-seed \
 && chmod 755 /etc/cont-init.d/03-agent-seed
