# syntax=docker/dockerfile:1
# Hermes agent image with the Mycelium CLI pre-installed.
#
# Why: the model runs `mycelium` commands directly as its own terminal tool calls (board,
# memory, respond, ...), and the `mycelium-room` platform plugin shells out to `mycelium await`/
# `respond` itself (see hermes/agents/common/plugins/mycelium/adapter.py) — installing it inside
# each running container takes real time and is lost on container recreate. Baking it into the
# image means one download at build time, shared by every agent built from this image.
#
# Build (this runs the official Mycelium installer script, pinned to MYCELIUM_VERSION):
#   docker compose build
ARG HERMES_BASE=nousresearch/hermes-agent:latest
FROM ${HERMES_BASE}

ARG MYCELIUM_VERSION=3.0.83
ARG MYCELIUM_INSTALL_URL=https://mycelium-io.github.io/mycelium/install.sh

USER root

# Install the CLI (pinned, --client-only skips its "is Docker installed" check — this container
# only ever talks to a backend that's already running elsewhere, never brings one up itself),
# expose it (and the venv it runs from) to every user, and fail the build if it does not run.
RUN curl -fsSL "${MYCELIUM_INSTALL_URL}" | bash -s -- --version "${MYCELIUM_VERSION}" --client-only \
 && cp -f /root/.local/bin/mycelium /usr/local/bin/mycelium \
 && chmod 755 /usr/local/bin/mycelium /root \
 && chmod -R a+rX /root/.local \
 && mycelium --version

# Boot-time seeding of the agent definition (SOUL.md, config.yaml, Mycelium plugin + CLI config)
# from hermes/agents, mounted read-only at /opt/agent-def by docker-compose.yml. s6 runs
# /etc/cont-init.d/* in order on every container start, after 01-hermes-setup.
COPY agent-seed.sh /etc/cont-init.d/03-agent-seed
RUN sed -i 's/\r$//' /etc/cont-init.d/03-agent-seed \
 && chmod 755 /etc/cont-init.d/03-agent-seed
