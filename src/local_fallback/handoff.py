"""Handoff snapshots, workspace mode state, and two-phase return-to-cloud sync."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from local_fallback.config import FallbackConfig

QUOTA_ERROR_PATTERNS = (
    r"\b429\b",
    r"resource[_\s-]?exhausted",
    r"quota",
    r"rate[\s_-]?limit",
    r"too many requests",
    r"limit[\s_-]?exceeded",
    r"token[\s_-]?budget",
    r"credits?[\s_-]?exhausted",
)

_QUOTA_REGEX = re.compile("|".join(QUOTA_ERROR_PATTERNS), re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def is_quota_error(termination_reason: str | None, error_text: str | None) -> bool:
    """Return True if a Stop hook payload indicates quota or token-budget exhaustion."""
    reason = (termination_reason or "").strip().upper()
    if reason == "MAX_TOKEN_BUDGET_EXCEEDED":
        return True
    if error_text and _QUOTA_REGEX.search(error_text):
        return True
    return False


def workspace_key(workspace_path: str) -> str:
    """Stable short hash for a normalized workspace path."""
    normalized = str(Path(workspace_path).resolve()).replace("\\", "/").lower().rstrip("/")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]


def _run_git(workspace_path: str, args: list[str], timeout_s: int = 3) -> str:
    path = Path(workspace_path)
    if not path.is_dir():
        return ""
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(path),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.stdout if proc.returncode == 0 else ""
    except Exception:
        return ""


def collect_git_status(workspace_path: str, timeout_s: int = 3) -> list[str]:
    """Best-effort short git status lines for a workspace."""
    out = _run_git(workspace_path, ["status", "--short"], timeout_s=timeout_s)
    return [line.rstrip() for line in out.splitlines() if line.strip()][:50]


def collect_git_head(workspace_path: str, timeout_s: int = 3) -> str:
    """Best-effort current git HEAD short SHA."""
    return _run_git(workspace_path, ["rev-parse", "--short", "HEAD"], timeout_s=timeout_s).strip()


def collect_git_diff_stat(workspace_path: str, timeout_s: int = 3) -> str:
    """Best-effort concise working-tree diff stat."""
    return _run_git(workspace_path, ["diff", "--stat"], timeout_s=timeout_s).strip()


def collect_git_commits_since(workspace_path: str, base_sha: str, timeout_s: int = 3) -> list[str]:
    """Best-effort list of commits created since base_sha."""
    if not base_sha:
        return []
    out = _run_git(workspace_path, ["log", f"{base_sha}..HEAD", "--oneline"], timeout_s=timeout_s)
    return [line.strip() for line in out.splitlines() if line.strip()][:20]


def read_transcript_tail(transcript_path: str | None, max_entries: int = 8) -> list[str]:
    """Extract compact recent context snippets from a JSONL transcript file."""
    if not transcript_path:
        return []
    path = Path(transcript_path)
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return []

    snippets: list[str] = []
    for raw in lines[-max_entries * 3 :]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            text = (
                obj.get("text")
                or obj.get("message")
                or obj.get("content")
                or obj.get("userInput")
                or obj.get("summary")
            )
            if isinstance(text, str) and text.strip():
                role = obj.get("role") or obj.get("type") or "entry"
                compact = " ".join(text.strip().split())
                if len(compact) > 300:
                    compact = compact[:297] + "..."
                snippets.append(f"[{role}] {compact}")
    return snippets[-max_entries:]


def _pending_handoff_path(config: FallbackConfig, workspace_path: str) -> Path:
    return config.handoffs_dir / f"pending_{workspace_key(workspace_path)}.json"


def _mode_state_path(config: FallbackConfig, workspace_path: str) -> Path:
    return config.data_dir / "modes" / f"{workspace_key(workspace_path)}.json"


def get_workspace_mode(config: FallbackConfig, workspace_paths: list[str]) -> dict[str, Any] | None:
    """Return active workspace routing mode ('local' or 'cloud') if set."""
    for ws in workspace_paths:
        if not ws:
            continue
        path = _mode_state_path(config, ws)
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and data.get("mode") in {"local", "cloud"}:
            return data
    return None


def set_workspace_mode(
    config: FallbackConfig,
    *,
    workspace_path: str,
    mode: str,
    model: str | None = None,
    base_url: str | None = None,
    reason: str = "",
) -> dict[str, Any]:
    """Persist per-workspace routing mode ('local' or 'cloud')."""
    if mode not in {"local", "cloud"}:
        raise ValueError("mode must be 'local' or 'cloud'")
    modes_dir = config.data_dir / "modes"
    modes_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "version": 1,
        "workspacePath": workspace_path,
        "mode": mode,
        "model": model or config.model or "",
        "baseUrl": base_url or config.base_url,
        "reason": reason,
        "updatedAt": utc_now_iso(),
        "gitHeadAtSwitch": collect_git_head(workspace_path),
    }
    _mode_state_path(config, workspace_path).write_text(
        json.dumps(payload, indent=2), encoding="utf-8"
    )
    if mode == "cloud":
        clear_pending_handoff(config, workspace_path)
    return payload


def clear_pending_handoff(config: FallbackConfig, workspace_path: str) -> None:
    """Mark any pending quota handoff for this workspace as resolved so it never re-prompts."""
    pending = _pending_handoff_path(config, workspace_path)
    if pending.is_file():
        try:
            pending.unlink()
        except Exception:
            pass

    latest = config.handoffs_dir / "latest.json"
    if latest.is_file():
        try:
            data = json.loads(latest.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                ws_keys = {workspace_key(w) for w in (data.get("workspacePaths") or []) if w}
                if workspace_key(workspace_path) in ws_keys:
                    data["awaitingUserConfirmation"] = False
                    data["confirmationPromptShown"] = True
                    data["resolvedAt"] = utc_now_iso()
                    latest.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass


def save_handoff(
    config: FallbackConfig,
    *,
    workspace_paths: list[str],
    goal: str,
    trigger: str = "manual",
    conversation_id: str | None = None,
    last_user_input: str | None = None,
    pending_steps: list[str] | None = None,
    notes: str | None = None,
    recent_context: list[str] | None = None,
    error: str | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Persist a handoff snapshot, per-workspace pending pointer, and latest pointer."""
    config.handoffs_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    conv_prefix = re.sub(r"[^a-zA-Z0-9_-]", "", (conversation_id or "manual"))[:24] or "manual"
    handoff_id = f"{conv_prefix}_{ts}"

    modified_files: list[str] = []
    git_heads: dict[str, str] = {}
    for ws in workspace_paths:
        head = collect_git_head(ws)
        if head:
            git_heads[ws] = head
        for line in collect_git_status(ws):
            modified_files.append(f"{ws}: {line}" if len(workspace_paths) > 1 else line)

    payload: dict[str, Any] = {
        "version": 1,
        "handoffId": handoff_id,
        "conversationId": conversation_id or "",
        "createdAt": utc_now_iso(),
        "trigger": trigger,
        "awaitingUserConfirmation": trigger == "quota_exhausted",
        "confirmationPromptShown": False,
        "workspacePaths": workspace_paths,
        "gitHeadAtHandoff": git_heads.get(workspace_paths[0], "") if workspace_paths else "",
        "lastUserInput": last_user_input or goal,
        "goal": goal,
        "pendingSteps": pending_steps or [],
        "notes": notes or "",
        "recentContext": recent_context or [],
        "modifiedFiles": modified_files,
        "error": error or "",
    }

    target = config.handoffs_dir / f"{handoff_id}.json"
    encoded = json.dumps(payload, indent=2)
    target.write_text(encoded, encoding="utf-8")
    (config.handoffs_dir / "latest.json").write_text(encoded, encoding="utf-8")

    if trigger == "quota_exhausted":
        for ws in workspace_paths:
            if ws:
                _pending_handoff_path(config, ws).write_text(encoded, encoding="utf-8")

    return target, payload


def load_handoff(
    config: FallbackConfig,
    handoff_path: str | None = None,
    workspace_path: str | None = None,
) -> dict[str, Any] | None:
    """Load a specific handoff snapshot, workspace-scoped pending handoff, or latest."""
    candidates: list[Path] = []
    if handoff_path:
        candidates.append(Path(handoff_path))
    else:
        if workspace_path:
            candidates.append(_pending_handoff_path(config, workspace_path))
        candidates.append(config.handoffs_dir / "latest.json")

    for target in candidates:
        if not target.is_file():
            continue
        try:
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return None


def list_handoffs(config: FallbackConfig, limit: int = 10) -> list[dict[str, Any]]:
    """List saved handoff snapshots newest first."""
    if not config.handoffs_dir.is_dir():
        return []
    files = sorted(
        (
            p
            for p in config.handoffs_dir.glob("*.json")
            if p.name != "latest.json" and not p.name.startswith("pending_")
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    results: list[dict[str, Any]] = []
    for path in files[:limit]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data["_path"] = str(path)
                results.append(data)
        except Exception:
            continue
    return results


def save_return_summary(
    config: FallbackConfig,
    *,
    workspace_path: str,
    summary: str,
    backend: str,
    model: str,
    changed_files: list[str] | None = None,
    handoff_id: str | None = None,
    conversation_id: str | None = None,
    base_git_head: str = "",
) -> tuple[Path, dict[str, Any]]:
    """Save a return-to-cloud summary (pending two-phase ack) and clear stale handoff prompts."""
    config.returns_dir.mkdir(parents=True, exist_ok=True)
    key = workspace_key(workspace_path)
    current_head = collect_git_head(workspace_path)
    diff_stat = collect_git_diff_stat(workspace_path)
    new_commits = collect_git_commits_since(workspace_path, base_git_head)

    payload: dict[str, Any] = {
        "version": 2,
        "handoffId": handoff_id or "",
        "conversationId": conversation_id or "",
        "workspacePath": workspace_path,
        "completedAt": utc_now_iso(),
        "backend": backend,
        "model": model,
        "summary": summary,
        "changedFiles": changed_files if changed_files is not None else collect_git_status(workspace_path),
        "gitHeadAtHandoff": base_git_head,
        "gitHeadAtReturn": current_head,
        "gitDiffStat": diff_stat,
        "newCommits": new_commits,
        "deliveryState": "pending",
        "consumed": False,
    }
    target = config.returns_dir / f"{key}.json"
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    # Prevent backtracking: once local work finished, never re-prompt the stale quota handoff.
    clear_pending_handoff(config, workspace_path)
    return target, payload


def consume_pending_fallback_prompt(
    config: FallbackConfig,
    *,
    workspace_paths: list[str],
) -> dict[str, Any] | None:
    """Return workspace-scoped quota handoff once if awaiting user confirmation."""
    for ws in workspace_paths:
        if not ws:
            continue
        pending = _pending_handoff_path(config, ws)
        if not pending.is_file():
            continue
        try:
            data = json.loads(pending.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        if not data.get("awaitingUserConfirmation") or data.get("confirmationPromptShown"):
            continue

        data["confirmationPromptShown"] = True
        encoded = json.dumps(data, indent=2)
        pending.write_text(encoded, encoding="utf-8")

        handoff_id = data.get("handoffId")
        if handoff_id:
            specific = config.handoffs_dir / f"{handoff_id}.json"
            if specific.is_file():
                try:
                    specific.write_text(encoded, encoding="utf-8")
                except Exception:
                    pass
        return data
    return None


def begin_return_summary_delivery(
    config: FallbackConfig,
    *,
    workspace_paths: list[str],
    conversation_id: str | None = None,
) -> dict[str, Any] | None:
    """Phase 1 of two-phase ack: mark a pending return summary 'in_flight' and return it.

    If the cloud turn subsequently fails with a quota error, rollback_in_flight_return_summaries
    restores it to 'pending' so local progress is never lost on a flaky quota refresh.
    """
    if not config.returns_dir.is_dir():
        return None

    for ws in workspace_paths:
        if not ws:
            continue
        path = config.returns_dir / f"{workspace_key(ws)}.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue

        state = data.get("deliveryState")
        if state is None:
            state = "acknowledged" if data.get("consumed") else "pending"

        if state != "pending":
            continue

        data["deliveryState"] = "in_flight"
        data["inFlightAt"] = utc_now_iso()
        if conversation_id:
            data["inFlightConversationId"] = conversation_id
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return data
    return None


def finalize_return_summary_delivery(
    config: FallbackConfig,
    *,
    workspace_paths: list[str],
    conversation_id: str | None = None,
    rollback: bool = False,
) -> int:
    """Phase 2 of two-phase ack: acknowledge on clean stop, or rollback to pending on quota error."""
    if not config.returns_dir.is_dir():
        return 0

    updated = 0
    for ws in workspace_paths:
        if not ws:
            continue
        path = config.returns_dir / f"{workspace_key(ws)}.json"
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict) or data.get("deliveryState") != "in_flight":
            continue

        in_flight_conv = data.get("inFlightConversationId")
        if conversation_id and in_flight_conv and in_flight_conv != conversation_id:
            continue

        if rollback:
            data["deliveryState"] = "pending"
            data["consumed"] = False
            data["lastRollbackAt"] = utc_now_iso()
        else:
            data["deliveryState"] = "acknowledged"
            data["consumed"] = True
            data["consumedAt"] = utc_now_iso()
            if conversation_id:
                data["consumedByConversationId"] = conversation_id
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        updated += 1
    return updated


def consume_return_summary(
    config: FallbackConfig,
    *,
    workspace_paths: list[str],
    conversation_id: str | None = None,
) -> dict[str, Any] | None:
    """Immediate single-step consumption helper (kept for backwards compatibility)."""
    data = begin_return_summary_delivery(
        config,
        workspace_paths=workspace_paths,
        conversation_id=conversation_id,
    )
    if data:
        finalize_return_summary_delivery(
            config,
            workspace_paths=workspace_paths,
            conversation_id=conversation_id,
            rollback=False,
        )
    return data
