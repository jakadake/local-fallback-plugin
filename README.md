# Local Model Fallback Plugin for Google Antigravity

Continue project work using local OpenAI-compatible model servers (such as **LM Studio**, `llama-server`, vLLM, or LocalAI) when Antigravity cloud quota is running low or exhausted — with explicit user confirmation, compact status badges, and anti-backtracking return-to-cloud sync.

## What's Included

- **`plugin.json` & `assets/logo.svg`** — Antigravity plugin manifest and vector logo.
- **`hooks.json`** — `Stop` hook (captures workspace-scoped handoff snapshots on quota exhaustion and finalizes/rolls back two-phase return sync) and `PreInvocation` hook (debounced on `invocationNum == 0`, injects one-time return-to-cloud git diff sync, quota confirmation prompt, and compact local-mode status badges).
- **`mcp_config.json`** — Zero-dependency Stdio MCP server (`local-fallback-runner`) launched via `${PLUGIN_ROOT}/scripts/mcp_entry.py` with 5 tools:
  - `local_fallback_status`
  - `local_fallback_run_task`
  - `local_fallback_save_handoff`
  - `local_fallback_list_handoffs`
  - `local_fallback_set_mode`
- **`rules/AGENTS.md` & `skills/local-fallback/SKILL.md`** — Agent guidance enforcing explicit user confirmation, seamless in-window offload, and anti-backtracking return sync.
- **`scripts/local_fallback_cli.py`** — Local continuation CLI powered by the official `google-antigravity` SDK (`LocalOpenAIAgentConfig(...).lightweight()`) with a direct OpenAI-compatible HTTP chat fallback.

## Quick Start

1. Start **LM Studio** (or any OpenAI-compatible local server) and load a tool-capable coding model (default endpoint: `http://localhost:1234/v1`; tested with `qwen/qwen3-coder-30b` for native SDK file-tool calling and `qwen/qwen2.5-coder-14b` for direct offload).
2. Verify connectivity:
   ```powershell
   python scripts/local_fallback_cli.py status
   ```
3. *(Recommended for full local tool-using agent mode)* Install the Antigravity Python SDK:
   ```powershell
   pip install google-antigravity
   ```
4. Resume the latest quota-triggered or manual handoff locally:
   ```powershell
   python scripts/local_fallback_cli.py resume
   ```
   Useful flags:
   - `--data-dir <path>` — explicitly target a specific plugin data directory (also auto-discovered across `~/.gemini/local-fallback` and Antigravity's `plugin_data/local-fallback` directories, or inferred from `--handoff`).
   - `--allow-shell` — opt-in auto-approval (`policy.allow_all()`) for shell commands during SDK local resume.
   - `--direct` — force direct OpenAI-compatible HTTP chat without SDK tools.
   - `-y` / `--yes` — skip the interactive `[y/N]` confirmation prompt.

## Configuration

| Environment Variable | Default | Description |
| :--- | :--- | :--- |
| `LOCAL_FALLBACK_BASE_URL` | `http://localhost:1234/v1` | OpenAI-compatible API base URL (loopback requests bypass `HTTP_PROXY`/`HTTPS_PROXY` automatically) |
| `LOCAL_FALLBACK_MODEL` | *(auto-detected, skipping embedding models)* | Explicit model ID override |
| `LOCAL_FALLBACK_API_KEY` | `lm-studio` | Bearer token if required by your local server |
| `LOCAL_FALLBACK_TIMEOUT` | `120` | HTTP request timeout in seconds |
| `LOCAL_FALLBACK_DATA_DIR` | `$PLUGIN_DATA` or `~/.gemini/local-fallback` | Persistent storage for handoffs, workspace modes, and return summaries |

## Remote Compatibility Notes

- **Antigravity Remote Control (`antigravity.google` web/mobile driving your local desktop):** Fully compatible and unaffected. Hooks, MCP tools, and LM Studio run locally on your desktop host while you drive the session remotely. Keep LM Studio running on the host and disable desktop sleep for unattended sessions.
- **Remote-SSH:** Hooks and MCP run on the remote SSH host. If LM Studio runs on your local laptop instead of the remote host, forward port `1234` (`ssh -R 1234:localhost:1234 user@host`) or set `LOCAL_FALLBACK_BASE_URL`. On Linux hosts without a `python` symlink, install `python-is-python3` or update `hooks.json`/`mcp_config.json` to `python3`.
- **Cloud Sandboxes:** Google-managed cloud VMs cannot reach your local `localhost:1234`; the plugin detects Cloud Sandboxes and suppresses unreachable loopback handoff prompts.

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
