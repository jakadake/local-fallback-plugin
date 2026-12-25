"""Configuration resolution for the local-fallback plugin."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BASE_URL = "http://localhost:1234/v1"
DEFAULT_API_KEY = "lm-studio"
DEFAULT_TIMEOUT_SECONDS = 120


@dataclass(frozen=True)
class FallbackConfig:
    """Resolved runtime configuration for local OpenAI-compatible fallback."""

    base_url: str
    model: str | None
    api_key: str
    timeout_seconds: int
    data_dir: Path

    @classmethod
    def from_env(cls) -> "FallbackConfig":
        base_url = os.environ.get("LOCAL_FALLBACK_BASE_URL", DEFAULT_BASE_URL).strip()
        base_url = base_url.rstrip("/")

        model = os.environ.get("LOCAL_FALLBACK_MODEL", "").strip() or None
        api_key = os.environ.get("LOCAL_FALLBACK_API_KEY", DEFAULT_API_KEY).strip() or DEFAULT_API_KEY

        raw_timeout = os.environ.get("LOCAL_FALLBACK_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS)).strip()
        try:
            timeout_seconds = max(5, int(raw_timeout))
        except ValueError:
            timeout_seconds = DEFAULT_TIMEOUT_SECONDS

        data_dir_env = (
            os.environ.get("LOCAL_FALLBACK_DATA_DIR", "").strip()
            or os.environ.get("PLUGIN_DATA", "").strip()
        )
        if data_dir_env:
            data_dir = Path(os.path.expanduser(data_dir_env))
        else:
            data_dir = Path.home() / ".gemini" / "local-fallback"

        return cls(
            base_url=base_url,
            model=model,
            api_key=api_key,
            timeout_seconds=timeout_seconds,
            data_dir=data_dir,
        )

    @property
    def handoffs_dir(self) -> Path:
        return self.data_dir / "handoffs"

    @property
    def returns_dir(self) -> Path:
        return self.data_dir / "returns"
