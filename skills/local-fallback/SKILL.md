---
name: local-fallback
description: Check local OpenAI-compatible model servers (such as LM Studio), seamlessly route work locally in the same Antigravity window after user confirmation, save session handoffs on quota exhaustion, and sync back to cloud without backtracking when quota refreshes.
---

# Local Model Fallback Workflow

Use this skill when the user wants to conserve cloud quota, verify their local model server (LM Studio or any OpenAI-compatible endpoint), switch seamlessly into local-fallback mode in the current window, or hand work back to cloud cleanly when quota refreshes.

## 1. Check Local Readiness

Call `local_fallback_status` from the `local-fallback-runner` MCP server.

- Verify `reachable: true` and at least one loaded model in `models`.
- If unreachable, tell the user to start their local server (e.g., LM Studio Local Server on `http://localhost:1234/v1`) or set `LOCAL_FALLBACK_BASE_URL` to their active endpoint.

## 2. Seamless In-Window Local Mode (With User Confirmation)

1. Always confirm with the user before switching to local fallback.
2. Once confirmed, call `local_fallback_set_mode` with `workspace_path` and `mode="local"`.
3. Continue working in the **same Antigravity context window**:
   - The `PreInvocation` hook displays a compact, unobtrusive status line (`Local Fallback Active`) so the user knows they are on local resources without cluttering the conversation.
   - Delegate substantive generation, refactoring, and analysis subtasks behind the scenes via `local_fallback_run_task`.
4. When cloud quota refreshes or the user asks to return to cloud, call `local_fallback_set_mode` with `mode="cloud"` and a concise `summary` of local work completed.

## 3. Hard Quota Exhaustion (Offline CLI Continuation)

When cloud returns `429` on every turn (so Antigravity's cloud turn cannot run at all):

- The `Stop` hook silently captures a workspace-scoped handoff snapshot (goal, git HEAD baseline, modified files, recent transcript context).
- Run `python scripts/local_fallback_cli.py resume` in the terminal. It asks `Continue this task locally? [y/N]:` before starting `LocalOpenAIAgentConfig(...).lightweight()` and writes a return-to-cloud summary with git diff stats and new commits on exit.

## 4. Anti-Backtracking Return Sync (Two-Phase Ack)

- When cloud quota refreshes, `PreInvocation` (`invocationNum == 0`) injects the return summary in the background (`deliveryState: "in_flight"`) and shows a compact one-line `Back on Cloud` status badge.
- If the cloud turn succeeds, `Stop` marks the return summary `acknowledged` so it is never re-injected.
- If cloud hits `429` again mid-refresh, `Stop` rolls `in_flight` back to `pending` so local progress is never lost.
- Always treat locally modified files and commits as the new source of truth — re-read modified files before editing and never redo completed local steps.
