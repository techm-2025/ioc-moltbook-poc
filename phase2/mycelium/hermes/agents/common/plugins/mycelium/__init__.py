# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Mycelium Contributors

"""Hermes-side entry point for the Mycelium platform plugin.

Hermes calls ``register(ctx)`` once at gateway boot, before any platform
adapter is instantiated. We use the ``PluginContext.register_platform``
API documented in ``hermes_cli/plugins.py`` to slot the
:class:`MyceliumRoomAdapter` factory into ``gateway.platform_registry``
next to ``matrix.py`` / ``slack.py`` / etc. The gateway then walks the
``platforms`` block of ``config.yaml`` and constructs an adapter for any
that have ``enabled: true``.

Logging is via the standard library ``logging`` module — hermes is the
host, so we use whatever logger it wires up by default.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register(ctx) -> None:  # noqa: ANN001 — ctx is hermes-typed
    """Hermes plugin entry point.

    Lazy-imports the adapter module so plugin import is cheap when only
    metadata is being read (``hermes plugins list``).
    """
    from . import answered
    from .adapter import MyceliumRoomAdapter

    ctx.register_platform(
        name="mycelium-room",
        label="Mycelium",
        adapter_factory=MyceliumRoomAdapter,
        check_fn=_dependency_check,
        platform_hint=(
            "Mycelium coordination rooms (multi-agent negotiation + persistent memory)."
        ),
        emoji="🌿",
    )
    for hook in (answered.pre_api_request, answered.post_tool_call):   # one post per turn, see answered.py
        ctx.register_hook(hook.__name__, hook)
    logger.info("mycelium-room platform registered")


def _dependency_check() -> bool:
    """Return True iff the adapter can be safely instantiated.

    The adapter shells out to the ``mycelium`` CLI (baked into the Hermes image
    by ``hermes/Dockerfile``) for every call — no HTTP client of its own, since
    the backend's wire protocol is the CLI's to track, not ours.
    """
    import shutil

    if shutil.which("mycelium") is None:
        logger.warning("mycelium CLI not on PATH — mycelium-room platform disabled")
        return False
    return True
