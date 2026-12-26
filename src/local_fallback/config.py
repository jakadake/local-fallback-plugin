"""Configuration resolution, data-dir discovery, and remote environment helpers."""

from __future__ import annotations

import os
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BASE_URL = "http://localhost:1234/v1"
DEFAULT_API_KEY = "lm-studio"
DEFAULT_TIMEOUT_SECONDS = 120
PLUGIN_DIR_NAME = "local-fallback"

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def default_data_dir() -> Path:
    """Return the default standalone persistent data directory."""
    return Path.home() / ".gemini" / PLUGIN_DIR_NAME


def is_loopback_url(url: str) -> bool:
    """Return True if *url* targets a loopback address (localhost, 127.0.0.1, ::1)."""
    try:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        return host in _LOOPBACK_HOSTS or host.startswith("127.")
    except Exception:
        return False


def is_cloud_sandbox_env() -> bool:
    """Heuristic check for Google-managed Antigravity Cloud Sandboxes."""
    for var in ("ANTIGRAVITY_CLOUD_SANDBOX", "ANTIGRAVITY_REMOTE_SANDBOX", "CLOUD_SANDBOX"):
        if os.environ.get(var, "").strip().lower() in {"1", "true", "yes"}:
            return True
    # Antigravity Cloud Sandboxes stage user uploads under /home/antigravity/upload.
    if os.name != "nt" and Path("/home/antigravity/upload").is_dir():
        return True
    return False


def _candidate_plugin_data_dirs() -> list[Path]:
    """Known persistent data directories used by Antigravity hooks/MCP and standalone CLI."""
    home = Path.home()
    return [
        default_data_dir(),
        home / ".gemini" / "antigravity" / "plugin_data" / PLUGIN_DIR_NAME,
        home / ".gemini" / "antigravity-cli" / "plugin_data" / PLUGIN_DIR_NAME,
        home / ".gemini" / "antigravity-ide" / "plugin_data" / PLUGIN_DIR_NAME,
        home / ".gemini" / "config" / "plugin_data" / PLUGIN_DIR_NAME,
    ]


def discover_cli_data_dir(handoff_path: str | None = None) -> Path:
    """Resolve the best data directory for standalone CLI invocations.

    Prevents split-brain between Antigravity hooks (which receive ``PLUGIN_DATA``)
    and a user's standalone terminal (which typically does not have ``PLUGIN_DATA`` set):
    1. If ``--handoff <path>`` sits inside ``<data_dir>/handoffs/<file>.json``,
       infer ``<data_dir>`` so the return summary lands alongside the handoff.
    2. Otherwise scan known Antigravity plugin data dirs and ``~/.gemini/local-fallback``
       for the newest ``handoffs/latest.json`` (or ``handoffs/pending_*.json``).
    3. Fall back to ``~/.gemini/local-fallback``.
    """
    if handoff_path:
        resolved = Path(handoff_path).expanduser().resolve()
        if resolved.parent.name == "handoffs":
            return resolved.parent.parent

    best_dir: Path | None = None
    best_mtime = -1.0
    for candidate in _candidate_plugin_data_dirs():
        handoffs_dir = candidate / "handoffs"
        if not handoffs_dir.is_dir():
            continue
        markers = [handoffs_dir / "latest.json", *handoffs_dir.glob("pending_*.json")]
        for marker in markers:
            if marker.is_file():
                try:
                    mtime = marker.stat().st_mtime
                except OSError:
                    continue
                if mtime > best_mtime:
                    best_mtime = mtime
                    best_dir = candidate

    return best_dir or default_data_dir()


def build_resume_command(
    plugin_root: Path,
    data_dir: Path,
    *,
    handoff_path: Path | None = None,
) -> str:
    """Build a copy-pasteable CLI resume command that works from any working directory."""
    cli_script = (plugin_root / "scripts" / "local_fallback_cli.py").resolve()
    parts = ["python", f'"{cli_script}"', "resume"]
    if handoff_path is not None:
        parts.extend(["--handoff", f'"{handoff_path.resolve()}"'])
    try:
        is_default = data_dir.resolve() == default_data_dir().resolve()
    except OSError:
        is_default = False
    if not is_default:
        parts.extend(["--data-dir", f'"{data_dir.resolve()}"'])
    return " ".join(parts)


@dataclass(frozen=True)
class FallbackConfig:
    """Resolved runtime configuration for local OpenAI-compatible fallback."""

    base_url: str
    model: str | None
    api_key: str
    timeout_seconds: int
    data_dir: Path

    @classmethod
    def from_env(
        cls,
        *,
        data_dir_override: str | Path | None = None,
        discover_for_cli: bool = False,
        handoff_path: str | None = None,
    ) -> "FallbackConfig":
        base_url = os.environ.get("LOCAL_FALLBACK_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL
        base_url = base_url.rstrip("/")

        model = os.environ.get("LOCAL_FALLBACK_MODEL", "").strip() or None
        api_key = os.environ.get("LOCAL_FALLBACK_API_KEY", DEFAULT_API_KEY).strip() or DEFAULT_API_KEY

        raw_timeout = os.environ.get("LOCAL_FALLBACK_TIMEOUT", str(DEFAULT_TIMEOUT_SECONDS)).strip()
        try:
            timeout_seconds = max(5, int(raw_timeout))
        except ValueError:
            timeout_seconds = DEFAULT_TIMEOUT_SECONDS

        if data_dir_override is not None and str(data_dir_override).strip():
            data_dir = Path(os.path.expanduser(str(data_dir_override).strip()))
        else:
            data_dir_env = (
                os.environ.get("LOCAL_FALLBACK_DATA_DIR", "").strip()
                or os.environ.get("PLUGIN_DATA", "").strip()
            )
            if data_dir_env:
                data_dir = Path(os.path.expanduser(data_dir_env))
            elif discover_for_cli:
                data_dir = discover_cli_data_dir(handoff_path=handoff_path)
            else:
                data_dir = default_data_dir()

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
