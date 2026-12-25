# Local Model Fallback Rules

When the `local-fallback` plugin is enabled:

- **Always ask before falling back:** Whenever cloud-to-local fallback is triggered (e.g., quota exhaustion notice or approaching limits), explicitly ask the user if they want to continue locally before switching modes or calling `local_fallback_run_task`. Never switch to local execution silently.
- **Seamless in-window continuation:** Once the user confirms local continuation, call `local_fallback_set_mode(workspace_path=..., mode="local")` so they can keep working in the same Antigravity context window while prompts are routed behind the scenes through `local_fallback_run_task` (with a subtle status indicator so they always know which backend is active).
- **Clean handoff back to cloud (no backtracking):** When returning to cloud (`local_fallback_set_mode(mode="cloud", summary=...)`) or when a `PreInvocation` `BACKGROUND SYNC (Return to Cloud)` notice arrives after quota refreshes, treat the local edits and commits as the new source of truth. Re-read modified files before editing, and never redo or revert work already completed locally.
- Before offloading a subtask via `local_fallback_run_task`, check `local_fallback_status` if local server availability has not yet been confirmed in the current session.
- Keep offloaded subtasks self-contained: pass exact file paths, constraints, and expected output format so smaller local models produce reliable results.
