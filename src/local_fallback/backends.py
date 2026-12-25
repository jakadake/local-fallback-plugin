"""LM Studio / generic OpenAI-compatible local server client and SDK detection."""

from __future__ import annotations

import importlib.util
import json
import urllib.error
import urllib.request
from typing import Any

from local_fallback.config import FallbackConfig


def is_antigravity_sdk_installed() -> bool:
    """Return True if the official google-antigravity Python SDK is importable."""
    try:
        return importlib.util.find_spec("google.antigravity") is not None
    except ModuleNotFoundError:
        return False


def _build_headers(api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def probe_openai_server(config: FallbackConfig, timeout_s: int = 5) -> dict[str, Any]:
    """Probe GET <base_url>/models on an LM Studio or OpenAI-compatible local server."""
    url = f"{config.base_url}/models"
    req = urllib.request.Request(url, headers=_build_headers(config.api_key), method="GET")
    sdk_installed = is_antigravity_sdk_installed()

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
    except urllib.error.URLError as exc:
        return {
            "reachable": False,
            "baseUrl": config.base_url,
            "models": [],
            "selectedModel": config.model,
            "antigravitySdkInstalled": sdk_installed,
            "error": f"Could not connect to {url}: {exc.reason}",
        }
    except Exception as exc:
        return {
            "reachable": False,
            "baseUrl": config.base_url,
            "models": [],
            "selectedModel": config.model,
            "antigravitySdkInstalled": sdk_installed,
            "error": str(exc),
        }

    models: list[str] = []
    for item in data.get("data", []):
        if isinstance(item, dict) and item.get("id"):
            models.append(str(item["id"]))

    selected_model = config.model or (models[0] if models else None)
    return {
        "reachable": True,
        "baseUrl": config.base_url,
        "models": models,
        "selectedModel": selected_model,
        "antigravitySdkInstalled": sdk_installed,
        "error": "" if models else "Server is reachable, but no models are currently loaded.",
    }


def resolve_model(config: FallbackConfig, override_model: str | None = None) -> str:
    """Resolve an explicit model or auto-select the first loaded model from /models."""
    if override_model and override_model.strip():
        return override_model.strip()
    if config.model:
        return config.model

    status = probe_openai_server(config)
    if not status["reachable"]:
        raise RuntimeError(status["error"])
    if not status["selectedModel"]:
        raise RuntimeError(
            f"No loaded models found at {config.base_url}/models. "
            "Load a model in LM Studio or set LOCAL_FALLBACK_MODEL."
        )
    return str(status["selectedModel"])


def chat_completion(
    config: FallbackConfig,
    *,
    messages: list[dict[str, str]],
    model: str | None = None,
    temperature: float = 0.2,
    max_tokens: int | None = None,
) -> dict[str, Any]:
    """Run a single OpenAI-compatible POST /chat/completions request."""
    target_model = resolve_model(config, override_model=model)
    url = f"{config.base_url}/chat/completions"

    body: dict[str, Any] = {
        "model": target_model,
        "messages": messages,
        "temperature": temperature,
        "stream": False,
    }
    if max_tokens is not None:
        body["max_tokens"] = max_tokens

    encoded = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers=_build_headers(config.api_key),
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=config.timeout_seconds) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Local server HTTP {exc.code} at {url}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach local server at {url}: {exc.reason}") from exc

    choices = data.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        message = choices[0].get("message") or {}
        content = str(message.get("content") or "")

    return {
        "model": data.get("model") or target_model,
        "content": content,
        "usage": data.get("usage") or {},
    }
