#!/usr/bin/env python3
"""Offline test: the scope_observe plugin reports the whole prompt as gen_ai.usage.input_tokens, with
the cached share separately, from Hermes' usage summary (where `input_tokens` is only the uncached part).

    docker exec -i ioc-protocol-hermes-financeguard python3 - < hermes/tests/test_scope_usage.py
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else ""
CANDIDATES = [os.path.join(HERE, "..", "agents", "common", "plugins", "scope_observe", "__init__.py"),
              "/opt/agent-def/common/plugins/scope_observe/__init__.py"]
path = next(p for p in CANDIDATES if p and os.path.exists(p))
spec = importlib.util.spec_from_file_location("scope_observe", path)
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)

# Hermes' CanonicalUsage as post_api_request passes it (asdict + prompt_tokens + total_tokens).
HERMES = {"input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 8000, "cache_write_tokens": 0,
          "reasoning_tokens": 120, "request_count": 1, "prompt_tokens": 9200, "total_tokens": 9500}
OPENAI = {"prompt_tokens": 500, "completion_tokens": 50, "total_tokens": 550}


def main() -> int:
    a = plugin._usage_attrs(HERMES)
    b = plugin._usage_attrs(OPENAI)
    c = plugin._usage_attrs({"input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 10})
    checks = [
        ("hermes: input is the whole prompt", a["gen_ai.usage.input_tokens"] == 9200),
        ("hermes: cached share reported", a["gen_ai.usage.cache_read.input_tokens"] == 8000),
        ("hermes: output", a["gen_ai.usage.output_tokens"] == 300),
        ("hermes: total", a["gen_ai.usage.total_tokens"] == 9500),
        ("hermes: reasoning", a["gen_ai.usage.reasoning.output_tokens"] == 120),
        ("openai shape: input", b["gen_ai.usage.input_tokens"] == 500 and b["gen_ai.usage.output_tokens"] == 50),
        ("openai shape: no cache", b["gen_ai.usage.cache_read.input_tokens"] == 0),
        ("no prompt_tokens: summed from parts", c["gen_ai.usage.input_tokens"] == 1000 and c["gen_ai.usage.total_tokens"] == 1010),
        ("empty usage: zeros", plugin._usage_attrs({})["gen_ai.usage.input_tokens"] == 0),
    ]
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {name}")
    failed = sum(not ok for _, ok in checks)
    print(f"\n{len(checks) - failed}/{len(checks)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
