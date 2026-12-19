"""LLM provider selection and HTTP completion used by the production sidecar."""

from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.request
from typing import Any

VALID_VERDICTS = {"accept", "pushback", "clarify"}

SETUP_MESSAGE = """\
steerdeck needs a real sidecar LLM in production. It will not silently fall back
to the canned regex reviewer.

Export one of:
  ANTHROPIC_API_KEY     optional STEERDECK_MODEL (default: claude-sonnet-4-5)
  OPENAI_API_KEY        optional OPENAI_BASE_URL for OpenRouter / Ollama / vLLM
                        optional STEERDECK_MODEL (default: gpt-4.1-mini)

Or run offline demo mode (regex sidecar, tests / 10-second evaluation only):
  steerdeck demo
  steerdeck supervise --demo
  steerdeck serve SESSION --sidecar mock
  steerdeck steer SESSION --mock --text "..."
"""

REVIEW_JSON_SCHEMA = """\
Return ONLY a JSON object (no markdown fences) with this schema:
{
  "verdict": "accept" | "pushback" | "clarify",
  "rationale": string,
  "citations": [{"file": string, "line": number | null, "excerpt": string}],
  "suggested_directive": string | null
}
Citations MUST be grounded in the provided git diff, numbered file snippets, or
command output. Do not invent files or line numbers.
Push back when the directive conflicts with the root goal, an active decision,
or the working tree. Accept when it is consistent. Clarify when evidence is
insufficient to decide.
"""


class SidecarSetupError(RuntimeError):
    """Missing credentials or an invalid production sidecar configuration."""


class SidecarResponseError(RuntimeError):
    """The model returned JSON that failed schema validation after retry."""


def resolve_llm_provider(explicit: str | None = None) -> str:
    """Pick anthropic, openai, or mock. Mock only when explicitly requested."""
    raw = (
        explicit
        if explicit is not None and str(explicit).strip()
        else os.environ.get("STEERDECK_SIDECAR") or os.environ.get("STEERDECK_REVIEWER") or "auto"
    )
    name = str(raw).strip().lower()
    if name in {"mock", "local", "deterministic", "demo"}:
        return "mock"
    if name in {"anthropic", "claude"}:
        return "anthropic"
    if name in {"openai", "openai-compat", "openrouter"}:
        return "openai"
    if name in {"", "auto", "default", "llm"}:
        if os.environ.get("ANTHROPIC_API_KEY", "").strip():
            return "anthropic"
        if os.environ.get("OPENAI_API_KEY", "").strip():
            return "openai"
        raise SidecarSetupError(SETUP_MESSAGE)
    raise SidecarSetupError(f"Unknown sidecar backend {name!r}. Use auto, anthropic, openai, or mock.")


def anthropic_model() -> str:
    return os.environ.get("STEERDECK_MODEL") or os.environ.get("STEERDECK_ANTHROPIC_MODEL") or "claude-sonnet-4-5"


def openai_model() -> str:
    return os.environ.get("STEERDECK_MODEL") or os.environ.get("STEERDECK_OPENAI_MODEL") or "gpt-4.1-mini"


def anthropic_url() -> str:
    base = (os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com").rstrip("/")
    if base.endswith("/v1"):
        return f"{base}/messages"
    return f"{base}/v1/messages"


def openai_url() -> str:
    base = (os.environ.get("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/")
    if base.endswith("/chat/completions"):
        return base
    return f"{base}/chat/completions"


def require_api_key(provider: str) -> str:
    if provider == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise SidecarSetupError(
                "ANTHROPIC_API_KEY is not set. Export it, or pass --sidecar mock / --demo.\n\n" + SETUP_MESSAGE
            )
        return key
    if provider == "openai":
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            raise SidecarSetupError(
                "OPENAI_API_KEY is not set. Export it, or pass --sidecar mock / --demo.\n\n" + SETUP_MESSAGE
            )
        return key
    raise SidecarSetupError(SETUP_MESSAGE)


def post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: float = 45) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
        data = json.loads(body)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise SidecarResponseError(f"Sidecar HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise SidecarResponseError(f"Sidecar request failed: {exc.reason}") from exc
    except TimeoutError as exc:
        raise SidecarResponseError(f"Sidecar request timed out: {exc}") from exc
    except http.client.HTTPException as exc:
        raise SidecarResponseError(f"Sidecar HTTP error: {exc}") from exc
    except OSError as exc:
        raise SidecarResponseError(f"Sidecar request failed: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise SidecarResponseError(f"Sidecar returned non-UTF-8 body: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SidecarResponseError(f"Sidecar returned invalid JSON: {exc}") from exc
    except ValueError as exc:
        raise SidecarResponseError(f"Sidecar request failed: {exc}") from exc
    except RuntimeError as exc:
        raise SidecarResponseError(f"Sidecar request failed: {exc}") from exc
    if not isinstance(data, dict):
        raise SidecarResponseError("Sidecar returned a non-object JSON body.")
    return data


def complete_chat(
    provider: str,
    user: str,
    *,
    system: str | None = None,
    max_tokens: int = 1200,
) -> str:
    """Return the assistant text from Anthropic Messages or OpenAI Chat Completions."""
    if provider == "anthropic":
        api_key = require_api_key("anthropic")
        payload: dict[str, Any] = {
            "model": anthropic_model(),
            "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": user}],
        }
        if system:
            payload["system"] = system
        data = post_json(
            anthropic_url(),
            payload,
            {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
        )
        text = ""
        for block in data.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "text":
                text += block.get("text") or ""
        return text
    if provider == "openai":
        api_key = require_api_key("openai")
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})
        payload = {
            "model": openai_model(),
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        headers = {"authorization": f"Bearer {api_key}", "content-type": "application/json"}
        extra = os.environ.get("OPENAI_HTTP_HEADERS", "").strip()
        if extra:
            for item in extra.split(","):
                if ":" in item:
                    key, value = item.split(":", 1)
                    headers[key.strip()] = value.strip()
        data = post_json(openai_url(), payload, headers)
        return str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
    raise SidecarSetupError(f"Unknown LLM provider {provider!r}. Use anthropic or openai.")


def extract_json_object(text: str) -> dict[str, Any] | None:
    text = (text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return None
        return data if isinstance(data, dict) else None


def complete_json(
    provider: str,
    user: str,
    *,
    system: str | None = None,
    max_tokens: int = 1200,
    retries: int = 1,
    validate: Any | None = None,
) -> dict[str, Any]:
    """Call the provider and parse a JSON object.

    Retries once on invalid JSON *or* failed schema validation when `validate`
    is provided (a callable that returns True for an acceptable payload).
    """
    last_text = ""
    last_reason = "invalid JSON"
    prompt = user
    for _attempt in range(retries + 1):
        last_text = complete_chat(provider, prompt, system=system, max_tokens=max_tokens)
        payload = extract_json_object(last_text)
        if payload is None:
            last_reason = "invalid JSON"
            prompt = (
                "Your previous reply was not valid JSON. "
                "Reply with a single JSON object and no other text.\n\n"
                f"Previous reply:\n{last_text[:2000]}\n\nOriginal request:\n{user}"
            )
            continue
        if validate is not None and not validate(payload):
            last_reason = "JSON that did not match the required schema"
            prompt = (
                "Your previous reply was valid JSON but did not match the required schema. "
                "Reply with a single JSON object that satisfies the schema and no other text.\n\n"
                f"Previous reply:\n{last_text[:2000]}\n\nOriginal request:\n{user}"
            )
            continue
        return payload
    raise SidecarResponseError(
        f"Sidecar returned {last_reason} after retry. Last response starts with: {(last_text or '')[:240]!r}"
    )
