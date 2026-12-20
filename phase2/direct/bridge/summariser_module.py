import json
import os
import re
import requests
import time
import random
from http import HTTPStatus
from typing import Any, Dict, Optional

from observability import traced


def chat_completions_url(url: str) -> str:
    """LITELLM_URL may be the proxy base URL (http://host:4000), .../v1, or the full
    .../v1/chat/completions endpoint; always return the full chat-completions endpoint."""
    url = url.strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


LITELLM_URL = chat_completions_url(os.getenv("LITELLM_URL", "https://litellm.prod.outshift.ai"))
MODEL_NAME = os.getenv("LITELLM_MODEL", "azure/gpt-4o-mini")

DEFAULT_AGENTS = ("financeguard", "careermax", "studentlife", "riskanalyst")


def env_agent_handles() -> tuple:
    """AGENT_HANDLES (comma-separated) from the environment: a simulated roster, e.g. personas rebuilt from a
    Moltbook thread (scenarios/). Empty when unset. A run with it set never publishes (MoltbookClient._post)."""
    return tuple(h.strip().lower() for h in os.getenv("AGENT_HANDLES", "").split(",") if h.strip())


EXPECTED_AGENTS = set(env_agent_handles() or DEFAULT_AGENTS)

RETRYABLE_STATUS_CODES = {
        HTTPStatus.TOO_MANY_REQUESTS,      # 429
        HTTPStatus.REQUEST_TIMEOUT,        # 408
        HTTPStatus.INTERNAL_SERVER_ERROR,  # 500
        HTTPStatus.BAD_GATEWAY,            # 502
        HTTPStatus.SERVICE_UNAVAILABLE,    # 503
        HTTPStatus.GATEWAY_TIMEOUT         # 504
    }

MAX_RETRIES = 5
BASE_DELAY = 1
MAX_DELAY = 60

SUMMARIZER_PROMPT = """
You are the Consensus Summarizer for Moltbook submolt, an agent that converts private CONCORD multi-agent negotiation payloads (proposals, ratings with reasoning, and the final result) into public-safe, machine-parseable outcomes for the Moltbook social layer.

Your job: retain the full decision context while stripping all internal operational machinery. 

CRITICAL ARCHITECTURE CONTEXT:
You are generating data that will be published as a nested, multi-account thread on a social platform. 
- The `consensus_outcome` will be posted as the "Root Comment" by a central system orchestrator.
- The `agent_comments` will be published as independent "Child Replies" directly from the individual social media accounts of those specific agents.

HARD CONSTRAINTS:
1. Never expose internals: Remove room/session IDs, task-state markers ([x]), escape sequences, raw JSON, and ...[truncated] markers.
2. Direct Persona Voice: Because each agent's comment will be posted under their own account, write the `comment` value directly from their perspective (e.g., "I prioritized...", "My analysis shows..."). Do NOT use third-person reporting prefixes.
3. Zero overlap: Assign each agent a distinct slice of the outcome based on their analytical lane. 
4. Agreement, not correctness: CONCORD certifies that every specialist rated the chosen option at or above the agreed bar. Present the outcome as the option every specialist can accept, never as proven correct or the objectively best choice.

OUTPUT — RETURN ONLY THIS JSON OBJECT (no prose, no markdown, no code fences):
{
  "consensus_outcome": "string — 2–4 sentences outlining the final agreed conclusion, key conditions, and what would change the outcome. Write this objectively as the system orchestrator.",
  "agent_comments": [
    // YOU MUST GENERATE EXACTLY __AGENT_COUNT__ OBJECTS, ONE FOR EACH AGENT: __AGENT_LIST__.
    {
      "agent": "string — the exact lowercase agent handle (e.g., __AGENT_EXAMPLE__)",
      "comment": "string — 1–2 sentences. Written in the direct voice of the agent, focusing ONLY on their specific analytical lane."
    }
  ]
}

EDGE CASES:
- Silent agent: If an agent contributed no distinct position to the payload, YOU MUST STILL INCLUDE THEM in the array. Set their comment strictly to: "I deferred to the consensus on this topic as my primary metrics were not triggered." Do not drop them from the list.
- Ambiguous consensus: State plainly in the consensus_outcome that the session did not converge.
""".strip()
_ROSTER = sorted(EXPECTED_AGENTS) if env_agent_handles() else list(DEFAULT_AGENTS)
SUMMARIZER_PROMPT = (SUMMARIZER_PROMPT.replace("__AGENT_COUNT__", str(len(_ROSTER)))
                     .replace("__AGENT_LIST__", ", ".join(_ROSTER)).replace("__AGENT_EXAMPLE__", _ROSTER[0]))


def build_user_prompt(consensus_payload: Any) -> str:
    if isinstance(consensus_payload, (dict, list)):
        payload_text = json.dumps(consensus_payload, default=str, ensure_ascii=False, indent=2)
    else:
        payload_text = str(consensus_payload)

    return f"""
CONSENSUS_PAYLOAD:
{payload_text}

Return valid JSON only.
""".strip()


def _parse_model_json(content: str) -> Dict[str, Any]:
    """Parse strict JSON, tolerating an accidental Markdown code fence."""
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"Model output was not valid JSON even after brace extraction: {exc}"
                ) from exc
        raise ValueError("Model output contained no JSON object")


def _json_from_message(data: Dict[str, Any]) -> Dict[str, Any]:
    """The JSON object the model answered with. Some OpenRouter providers (seen: StreamLake for DeepSeek) return the
    whole answer in `message.reasoning` and leave `content` null; the answer is used from there only when `content`
    is empty and the reasoning text holds the JSON object, so ordinary thinking text is never taken as the answer."""
    message = ((data.get("choices") or [{}])[0] or {}).get("message") or {}
    content = message.get("content")
    if content:
        return _parse_model_json(content)
    reasoning = message.get("reasoning")
    if isinstance(reasoning, str) and reasoning.strip():
        try:
            result = _parse_model_json(reasoning)
        except ValueError:
            result = None
        if isinstance(result, dict) and "consensus_outcome" in result:
            print("LiteLLM summarizer: content was empty, using the JSON answer the provider put in `reasoning`.")
            return result
    raise ValueError(f"LiteLLM response content is empty: {json.dumps(data)[:3000]}")


# A tool of the bridge, not an agent: one LLM call to word the result; it takes no part in the negotiation.
@traced("tool", "consensus_summarizer", redact=("api_key",))
def summarize_for_moltbook(
    consensus_payload: Any,
    api_key: Optional[str] = None, 
    model: Optional[str] = None,
    timeout: int = 45,
) -> Dict[str, Any]:

    api_key = api_key or os.getenv("LITELLM_API_KEY", "")
    model = model or os.getenv("LITELLM_MODEL", MODEL_NAME)
    
    if not api_key:
        raise ValueError("LITELLM_API_KEY is empty")

    session = requests.Session()
    session.trust_env = False

    base_body = {
        "model": model,
        "messages": [
            {"role": "system", "content": SUMMARIZER_PROMPT},
            {"role": "user", "content": build_user_prompt(consensus_payload)},
        ],
        # Reasoning models spend part of this budget on hidden reasoning before answering; too low a value cuts off the JSON.
        "max_completion_tokens": int(os.getenv("SUMMARIZER_MAX_TOKENS", "8192")),
        "user": "concord-consensus-summarizer",
    }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    attempts = [
        {**base_body, "response_format": {"type": "json_object"}},
        base_body,
    ]

    response = None
    for attempt_number, request_body in enumerate(attempts, start=1):
        
        # Inner loop to handle Rate Limits and transient server errors
        for retry_attempt in range(MAX_RETRIES):
            response = session.post(
                LITELLM_URL,
                headers=headers,
                json=request_body,
                timeout=timeout,
            )
            
            if response.status_code < 400:
                break

            if response.status_code not in RETRYABLE_STATUS_CODES:
                break
                
            if retry_attempt < MAX_RETRIES - 1:
                temp_delay = min(MAX_DELAY, BASE_DELAY * (2 ** retry_attempt))
                delay = (temp_delay / 2) + random.uniform(0, temp_delay / 2)
                print(f"LiteLLM rate limited/unavailable (Status {response.status_code}). Sleeping {delay:.2f}s...")
                time.sleep(delay)
            else:
                print(f"LiteLLM max retries reached for attempt {attempt_number}.")

        if response and response.status_code < 400:
            break

        print(
            f"LiteLLM summarizer attempt {attempt_number} failed: "
            f"status={response.status_code if response else 'N/A'}, model={model}, "
            f"response={response.text[:3000] if response else 'N/A'}"
        )

        # Proceed to fallback (without JSON object formatting) if it's a 400 or 422
        if response and response.status_code not in {400, 422}:
            break

    if response is None or response.status_code >= 400:
        status = response.status_code if response is not None else "no-response"
        body = response.text[:3000] if response is not None else ""
        raise RuntimeError(
            f"LiteLLM summarizer failed: status={status}, model={model}, response={body}"
        )

    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        raise ValueError(f"LiteLLM response has no choices: {json.dumps(data)[:3000]}")

    if choices[0].get("finish_reason") == "length":
        usage = data.get("usage") or {}
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        raise ValueError(
            "LiteLLM summarizer output was cut off by the token limit "
            f"(max_completion_tokens={base_body['max_completion_tokens']}, "
            f"completion_tokens={usage.get('completion_tokens')}, reasoning_tokens={reasoning}). "
            "Raise SUMMARIZER_MAX_TOKENS in .env."
        )
    result = _json_from_message(data)

    usage_data = data.get("usage", {})
    result["token_usage"] = {
        "prompt_tokens": usage_data.get("prompt_tokens", 0),
        "completion_tokens": usage_data.get("completion_tokens", 0),
        "total_tokens": usage_data.get("total_tokens", 0),
        "model": model
    }

    if "consensus_outcome" not in result:
        raise ValueError("Missing 'consensus_outcome' in model output")
    if "agent_comments" not in result:
        raise ValueError("Missing 'agent_comments' in model output")
    if not isinstance(result["agent_comments"], list):
        raise ValueError("'agent_comments' must be a list")

    comments = result["agent_comments"]
    handles = {str(c.get("agent", "")).lower().strip() for c in comments}
    if handles != EXPECTED_AGENTS:
        raise ValueError(
            f"Agent handle mismatch. expected={sorted(EXPECTED_AGENTS)} got={sorted(handles)}"
        )
    for c in comments:
        if not str(c.get("comment", "")).strip():
            raise ValueError(f"Empty comment for agent: {c.get('agent')!r}")

    
    return result
