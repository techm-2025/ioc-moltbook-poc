"""Record every finished SCOPE span to a JSONL file, so a run can be replayed into SCOPE later
with `scripts/replay_to_scope.py`, with no model call.

Layout: `<OBSERVE_RECORD_DIR>/<session.id>/<source>.jsonl`, one OTLP/JSON span export request per
line; each process writes its own file. Off unless OBSERVE_RECORD_DIR is set; best effort, never
raises.

Kept identical to hermes/agents/common/plugins/scope_observe/span_recorder.py.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import threading
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_ID_FIELDS = ("traceId", "spanId", "parentSpanId")


def record_dir() -> str:
    return (os.getenv("OBSERVE_RECORD_DIR") or "").strip()


def _safe(name: str) -> str:
    return _SAFE.sub("_", name).strip("._") or "unnamed"


def _hex_ids(node: Any) -> None:
    """protobuf's JSON mapping writes bytes as base64; OTLP/JSON wants trace and span ids as hex."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key in _ID_FIELDS and isinstance(value, str) and value:
                node[key] = base64.b64decode(value).hex()
            else:
                _hex_ids(value)
    elif isinstance(node, list):
        for item in node:
            _hex_ids(item)


def _shared_folder(folder: str) -> None:
    """Create the session folder writable by everyone: the bridge and the agents run as different
    users, and whichever records first creates it for all of them."""
    if os.path.isdir(folder):
        return
    try:
        os.makedirs(folder)
    except FileExistsError:
        return
    try:
        os.chmod(folder, 0o777)
    except OSError:
        pass


def span_to_otlp_json(span: Any) -> Dict[str, Any]:
    """One SDK ReadableSpan as an OTLP/JSON ExportTraceServiceRequest dict."""
    from google.protobuf.json_format import MessageToDict
    from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans

    data = MessageToDict(encode_spans([span]), use_integers_for_enums=True)
    _hex_ids(data)
    return data


class JsonlSpanRecorder:
    """A SpanProcessor that appends each ended span with a session to `<root>/<session.id>/<source>.jsonl`."""

    def __init__(self, root: str, source: str) -> None:
        self.root = root
        self.source = _safe(source)
        self._lock = threading.Lock()
        self._warned = False

    # SpanProcessor interface
    def on_start(self, span: Any, parent_context: Any = None) -> None:
        pass

    def _on_ending(self, span: Any) -> None:  # newer SDKs call this; nothing to do
        pass

    def on_end(self, span: Any) -> None:
        try:
            session = (span.attributes or {}).get("session.id")
            if not session:
                return
            line = json.dumps(span_to_otlp_json(span), ensure_ascii=False, separators=(",", ":"))
            folder = os.path.join(self.root, _safe(str(session)))
            with self._lock:
                _shared_folder(folder)
                with open(os.path.join(folder, f"{self.source}.jsonl"), "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
        except Exception as exc:  # never break tracing or the run
            if not self._warned:
                self._warned = True
                logger.warning("span recorder: could not record a span (%s); later failures are not logged", exc)

    def shutdown(self) -> None:
        pass

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True


_installed: Dict[str, JsonlSpanRecorder] = {}


def install(source: str, provider: Any = None) -> Optional[JsonlSpanRecorder]:
    """Add a recorder to `provider` (default: the global tracer provider, which the Observe SDK sets up).

    Call after `Observe.init`. No-op (None) unless OBSERVE_RECORD_DIR is set; safe to call repeatedly."""
    root = record_dir()
    if not root:
        return None
    if source in _installed:
        return _installed[source]
    try:
        if provider is None:
            from opentelemetry import trace

            provider = trace.get_tracer_provider()
        recorder = JsonlSpanRecorder(root, source)
        provider.add_span_processor(recorder)
    except Exception as exc:
        logger.warning("span recorder: not installed (%s)", exc)
        return None
    _installed[source] = recorder
    logger.info("span recorder: %s spans -> %s/<session>/%s.jsonl", source, root, recorder.source)
    return recorder
