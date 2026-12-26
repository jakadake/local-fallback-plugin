"""Antigravity Stop hook: two-phase return ack/rollback + quota handoff capture."""

from __future__ import annotations

import json
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PLUGIN_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from local_fallback.config import FallbackConfig
from local_fallback.handoff import (
    clear_pending_handoff,
    finalize_return_summary_delivery,
    is_clean_stop,
    is_quota_error,
    read_transcript_tail,
    save_handoff,
)


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        print(json.dumps({"decision": "stop"}))
        return 0

    if not isinstance(payload, dict):
        print(json.dumps({"decision": "stop"}))
        return 0

    termination_reason = payload.get("terminationReason", "")
    error_text = payload.get("error", "")
    conversation_id = payload.get("conversationId")

    workspace_paths = payload.get("workspacePaths") or []
    if not workspace_paths and payload.get("cwd"):
        workspace_paths = [payload["cwd"]]

    config = FallbackConfig.from_env()
    quota_hit = is_quota_error(termination_reason, error_text)
    clean_completion = is_clean_stop(termination_reason) and not quota_hit

    # Phase 2 of two-phase return sync:
    # - On clean cloud completion: acknowledge in_flight return summaries and clear stale quota prompts.
    # - On any error, cancel, or quota failure: roll back in_flight -> pending so local progress is never lost.
    if workspace_paths:
        try:
            finalize_return_summary_delivery(
                config,
                workspace_paths=workspace_paths,
                conversation_id=conversation_id,
                rollback=not clean_completion,
            )
        except Exception as exc:
            print(f"[local-fallback] return sync finalize error: {exc}", file=sys.stderr)

        if clean_completion:
            for ws in workspace_paths:
                if ws:
                    try:
                        clear_pending_handoff(config, ws)
                    except Exception:
                        pass

    if quota_hit:
        last_user_input = payload.get("lastUserInput") or "Continue current project task"
        recent_context = read_transcript_tail(payload.get("transcriptPath"))

        try:
            save_handoff(
                config,
                workspace_paths=workspace_paths,
                goal=last_user_input,
                trigger="quota_exhausted",
                conversation_id=conversation_id,
                last_user_input=last_user_input,
                recent_context=recent_context,
                error=error_text or termination_reason,
            )
        except Exception as exc:
            print(f"[local-fallback] failed to save handoff: {exc}", file=sys.stderr)

    # Never loop when cloud quota is exhausted; allow normal stop.
    print(json.dumps({"decision": "stop"}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
