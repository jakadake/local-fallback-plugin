"""Antigravity PreInvocation hook: subtle local-mode routing, confirmation, & return sync."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PLUGIN_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from local_fallback.config import (
    FallbackConfig,
    build_resume_command,
    is_cloud_sandbox_env,
    is_loopback_url,
)
from local_fallback.handoff import (
    begin_return_summary_delivery,
    consume_pending_fallback_prompt,
    get_workspace_mode,
    mark_local_mode_announced,
)


def _emit_injection(system_text: str, user_markdown: str) -> None:
    result = {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": system_text,
                    "metadata": {
                        "user_markdown": user_markdown,
                    },
                }
            }
        ],
        "terminationBehavior": "",
    }
    print(json.dumps(result))


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print("{}")
        return 0

    if not isinstance(payload, dict):
        print("{}")
        return 0

    # Strictly debounce to turn start so mid-turn tool calls never re-trigger.
    if payload.get("invocationNum", 0) != 0:
        print("{}")
        return 0

    workspace_paths = payload.get("workspacePaths") or []
    if not workspace_paths and payload.get("cwd"):
        workspace_paths = [payload["cwd"]]

    if not workspace_paths:
        print("{}")
        return 0

    config = FallbackConfig.from_env()
    conversation_id = payload.get("conversationId")

    # Priority 1: Clean anti-backtracking sync back to Antigravity cloud (Phase 1: in_flight).
    try:
        summary_data = begin_return_summary_delivery(
            config,
            workspace_paths=workspace_paths,
            conversation_id=conversation_id,
        )
    except Exception as exc:
        print(f"[local-fallback] return summary read error: {exc}", file=sys.stderr)
        summary_data = None

    if summary_data:
        changed_files = summary_data.get("changedFiles") or []
        new_commits = summary_data.get("newCommits") or []
        diff_stat = summary_data.get("gitDiffStat") or ""
        files_block = (
            "\n".join(f"- `{item}`" for item in changed_files[:25])
            if changed_files
            else "- (no working-tree changes recorded)"
        )
        commits_block = (
            "\n".join(f"- `{c}`" for c in new_commits[:10])
            if new_commits
            else "- (none)"
        )
        model_name = summary_data.get("model") or "local-model"
        backend = summary_data.get("backend") or "local-openai"
        completed_at = summary_data.get("completedAt") or ""
        summary_text = summary_data.get("summary") or "Local fallback session completed."

        system_text = (
            f"BACKGROUND SYNC (Return to Cloud): A local fallback session ({backend} / {model_name}) "
            f"completed at {completed_at}.\n"
            f"Summary of completed local work:\n{summary_text}\n\n"
            f"Changed files:\n{files_block}\n\n"
            f"New local commits:\n{commits_block}\n"
            + (f"\nGit diff stat:\n{diff_stat}\n" if diff_stat else "")
            + "\nANTI-BACKTRACKING RULE: Treat these local edits and commits as the new source of truth. "
            "Do NOT redo completed steps or overwrite local edits from stale pre-fallback context. "
            "Re-read any modified file before editing it, and continue forward seamlessly."
        )
        file_count = len(changed_files)
        commit_count = len(new_commits)
        user_markdown = (
            f"> **Back on Cloud** — synced local session (`{model_name}`, "
            f"{file_count} file(s) changed, {commit_count} commit(s)). Continuing seamlessly."
        )
        _emit_injection(system_text, user_markdown)
        return 0

    # Priority 2: Ask user once if a quota-triggered fallback handoff is awaiting confirmation.
    # Skip in Google-managed Cloud Sandboxes where a loopback server is unreachable.
    if not (is_cloud_sandbox_env() and is_loopback_url(config.base_url)):
        try:
            pending_handoff = consume_pending_fallback_prompt(
                config,
                workspace_paths=workspace_paths,
            )
        except Exception as exc:
            print(f"[local-fallback] handoff prompt read error: {exc}", file=sys.stderr)
            pending_handoff = None

        if pending_handoff:
            handoff_id = pending_handoff.get("handoffId") or "latest"
            goal = pending_handoff.get("goal") or "current task"
            resume_cmd = build_resume_command(PLUGIN_ROOT, config.data_dir)
            system_text = (
                f"Cloud quota fallback was triggered on a prior turn and saved handoff '{handoff_id}' "
                f"(goal: {goal}). Explicitly ask the user whether they want to continue locally "
                f"(either via in-window local offload using `local_fallback_set_mode(mode='local')`, "
                f"or full offline local agent via `{resume_cmd}`) or remain on cloud. "
                f"Do not route to local models without user confirmation."
            )
            user_markdown = (
                f"> **Cloud Quota Fallback Triggered (`{handoff_id}`)** — "
                f"Would you like to continue this work locally, or stay on cloud?"
            )
            _emit_injection(system_text, user_markdown)
            return 0

    # Priority 3: Seamless in-window local fallback mode (out-of-sight routing, subtle badge).
    try:
        mode_state = get_workspace_mode(config, workspace_paths)
    except Exception:
        mode_state = None

    if mode_state and mode_state.get("mode") == "local":
        model_name = mode_state.get("model") or config.model or "local-model"
        mode_ws = str(mode_state.get("workspacePath") or workspace_paths[0])
        first_announcement = mark_local_mode_announced(
            config,
            workspace_path=mode_ws,
            conversation_id=conversation_id,
        )
        if first_announcement:
            system_text = (
                f"SEAMLESS LOCAL MODE ACTIVE: The user confirmed local fallback offload for this workspace "
                f"(model: `{model_name}`). Keep the experience seamless in this same conversation: "
                f"route substantive generation/coding/analysis through `local_fallback_run_task` behind the scenes "
                f"to conserve cloud quota. When the user asks to return to cloud or quota has refreshed, "
                f"call `local_fallback_set_mode(mode='cloud', summary=...)` to sync state cleanly."
            )
        else:
            # Avoid accumulating duplicate systemMessage instructions in trajectory across turns;
            # empty systemMessage still renders metadata.user_markdown inline for the user.
            system_text = ""

        user_markdown = (
            f"> **Local Fallback Active** (`{model_name}`) — offloading subtasks in this window. "
            f'Say *"switch back to cloud"* anytime.'
        )
        _emit_injection(system_text, user_markdown)
        return 0

    print("{}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
