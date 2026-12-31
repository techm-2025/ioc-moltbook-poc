"""Hermes entry point of the ioc_protocol platform plugin (see adapter.py): the agent's side of ACCORD and CONCORD."""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def register(ctx) -> None:  # noqa: ANN001 - ctx is Hermes-typed
    from .adapter import PLATFORM_NAME, IocProtocolAdapter

    ctx.register_platform(
        name=PLATFORM_NAME,
        label="IoC protocols",
        adapter_factory=IocProtocolAdapter,
        check_fn=_dependency_check,
        platform_hint="ACCORD and CONCORD: build shared intent, then agree on one outcome, each from your own role; "
                      "answer in JSON.",
        emoji="🤝",
    )
    logger.info("%s platform registered", PLATFORM_NAME)


def _dependency_check() -> bool:
    """The platform runs only with aiohttp and the vendored protocol files it drives."""
    try:
        import aiohttp  # noqa: F401
        from .accord import _skill_body
        from .concord import default_script_path
        _skill_body()                 # vendor/accord: the ACCORD receiver handlers
        default_script_path()         # vendor/concord-0.2: the CONCORD receiver script
    except (ImportError, FileNotFoundError) as exc:
        logger.warning("ioc-protocol disabled: %s", exc)
        return False
    return True
