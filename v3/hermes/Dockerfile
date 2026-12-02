# syntax=docker/dockerfile:1
# Hermes agent image for the CONCORD panel. No coordination CLI is installed: the agent runs the
# `concord_room` plugin (hermes/agents/common/plugins/concord_room), which carries the protocol node.
# The vendored ioc_concord library (stdlib only) is mounted read-only at /opt/vendor by docker-compose.yml
# and copied into the plugin by the boot-time seed script.
#
# Build:  docker compose build
ARG HERMES_BASE=nousresearch/hermes-agent:latest
FROM ${HERMES_BASE}

USER root

# Boot-time seeding of the agent definition (SOUL.md, config.yaml, the concord_room plugin) from
# hermes/agents, mounted read-only at /opt/agent-def. s6 runs /etc/cont-init.d/* in order on every
# container start, after 01-hermes-setup.
COPY agent-seed.sh /etc/cont-init.d/03-agent-seed
RUN sed -i 's/\r$//' /etc/cont-init.d/03-agent-seed \
 && chmod 755 /etc/cont-init.d/03-agent-seed
