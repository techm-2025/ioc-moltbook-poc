"""Reading the model's replies, shared by ACCORD (accord.py), CONCORD (concord.py) and the adapter. Stdlib only."""
from __future__ import annotations

import json
from typing import Any, Dict, Optional


def extract_json(text: str) -> Optional[Dict[str, Any]]:
    """The first JSON object in a model reply (it may be wrapped in a code fence or in prose), or None."""
    if not text:
        return None
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(text[i:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
        i = text.find("{", i + 1)
    return None
