"""LM Studio / generic OpenAI-compatible local server client and SDK detection."""

from __future__ import annotations

import importlib.util
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from local_fallback.config import FallbackConfig, is_cloud_sandbox_env, is_loopback_url

_DIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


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


def _replace_localhost_with_ipv4(url: str) -> str | None:
    """Return an IPv4 127.0.0.1 variant when *url* uses hostname ``localhost``."""
    parsed = urllib.parse.urlparse(url)
    if (parsed.hostname or "").lower() != "localhost":
        return None
    port = f":{parsed.port}" if parsed.port else ""
    userinfo = ""
    if parsed.username:
        userinfo = parsed.username
        if parsed.password:
            userinfo += f":{parsed.password}"
        userinfo += "@"
    netloc = f"{userinfo}127.0.0.1{port}"
    return urllib.parse.urlunparse(parsed._replace(netloc=netloc))


def _open_request(req: urllib.request.Request, *, timeout: int) -> Any:
    """Open *req*, bypassing system HTTP proxies for loopback URLs and falling back localhost -> 127.0.0.1."""
    url = req.full_url
    use_direct = is_loopback_url(url)

    def _do_open(target_req: urllib.request.Request) -> Any:
        if use_direct:
            return _DIRECT_OPENER.open(target_req, timeout=timeout)
        return urllib.request.urlopen(target_req, timeout=timeout)

    try:
        return _do_open(req)
    except urllib.error.HTTPError:
        raise
    except urllib.error.URLError:
        ipv4_url = _replace_localhost_with_ipv4(url)
        if not ipv4_url:
            raise
        fallback_req = urllib.request.Request(
            ipv4_url,
            data=req.data,
            headers=dict(req.header_items()),
            method=req.get_method(),
        )
        return _do_open(fallback_req)


def _unreachable_remote_hint(base_url: str) -> str:
    if is_cloud_sandbox_env() and is_loopback_url(base_url):
        return (
            "Running inside an Antigravity Cloud Sandbox where localhost cannot reach your "
            "local machine. Use local/Remote Control mode, or point LOCAL_FALLBACK_BASE_URL "
            "at an authenticated HTTPS endpoint."
        )
    if is_loopback_url(base_url):
        return (
            "Start LM Studio's local server (or run `lms server start` / `lms load <model>`). "
            "If connected via Remote-SSH while LM Studio runs on your laptop, forward port 1234 "
            "with `ssh -R 1234:localhost:1234` or set LOCAL_FALLBACK_BASE_URL."
        )
    return "Verify LOCAL_FALLBACK_BASE_URL is reachable and your OpenAI-compatible server is running."


def probe_openai_server(config: FallbackConfig, timeout_s: int = 5) -> dict[str, Any]:
    """Probe GET <base_url>/models on an LM Studio or OpenAI-compatible local server."""
    url = f"{config.base_url}/models"
    req = urllib.request.Request(url, headers=_build_headers(config.api_key), method="GET")
    sdk_installed = is_antigravity_sdk_installed()

    try:
        with _open_request(req, timeout=timeout_s) as resp:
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
            "remoteHint": _unreachable_remote_hint(config.base_url),
        }
    except Exception as exc:
        return {
            "reachable": False,
            "baseUrl": config.base_url,
            "models": [],
            "selectedModel": config.model,
            "antigravitySdkInstalled": sdk_installed,
            "error": str(exc),
            "remoteHint": _unreachable_remote_hint(config.base_url),
        }

    models: list[str] = []
    for item in data.get("data", []):
        if isinstance(item, dict) and item.get("id"):
            models.append(str(item["id"]))

    chat_models = [m for m in models if "embed" not in m.lower()]
    auto_model = chat_models[0] if chat_models else (models[0] if models else None)
    selected_model = config.model or auto_model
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
        with _open_request(req, timeout=config.timeout_seconds) as resp:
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
