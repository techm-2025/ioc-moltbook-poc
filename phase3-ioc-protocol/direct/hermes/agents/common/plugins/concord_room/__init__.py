"""Hermes entry point of the concord_room platform plugin (see adapter.py)."""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register(ctx) -> None:  # noqa: ANN001 - ctx is Hermes-typed
    from .adapter import ConcordRoomAdapter

    ctx.register_platform(
        name="concord-room",
        label="CONCORD",
        adapter_factory=ConcordRoomAdapter,
        check_fn=_dependency_check,
        platform_hint="CONCORD multi-agent negotiation: rate options honestly from your own role and answer in JSON.",
        emoji="🤝",
    )
    logger.info("concord-room platform registered")


def _dependency_check() -> bool:
    try:
        import aiohttp  # noqa: F401
        from . import node  # noqa: F401  (puts the vendored ioc_concord on sys.path and imports it)
    except ImportError as exc:
        logger.warning("concord-room disabled: %s", exc)
        return False
    return True
