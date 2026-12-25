# Local Model Fallback Plugin for Google Antigravity

Continue project work using local OpenAI-compatible model servers (such as **LM Studio**, `llama-server`, vLLM, or LocalAI) when Antigravity cloud quota is reached.

## What's Included

- **`plugin.json`** — Antigravity plugin manifest.
- **`hooks.json`** — `Stop` hook (detects quota/rate-limit errors and captures a handoff snapshot) and `PreInvocation` hook (injects a one-time return-to-cloud summary when you return to cloud).
- **`mcp_config.json`** — Zero-dependency Stdio MCP server (`local-fallback-runner`) for checking local server health, offloading scoped subtasks, and saving manual handoffs.
- **`rules/AGENTS.md` & `skills/local-fallback/SKILL.md`** — Agent guidance and workflow instructions.
- **`scripts/local_fallback_cli.py`** — Local continuation CLI powered by the official `google-antigravity` SDK (`LocalOpenAIAgentConfig`) with a direct OpenAI-compatible chat fallback.

## Quick Start

1. Start **LM Studio** (or any OpenAI-compatible local server) and load a coding model (default endpoint: `http://localhost:1234/v1`).
2. Verify connectivity:
   ```powershell
   python scripts/local_fallback_cli.py status
   ```
3. *(Optional, recommended for full local tool-using agent mode)* Install the Antigravity Python SDK:
   ```powershell
   pip install google-antigravity
   ```
4. Resume the latest quota-triggered or manual handoff locally:
   ```powershell
   python scripts/local_fallback_cli.py resume
   ```

## Configuration

| Environment Variable | Default | Description |
| :--- | :--- | :--- |
| `LOCAL_FALLBACK_BASE_URL` | `http://localhost:1234/v1` | OpenAI-compatible API base URL |
| `LOCAL_FALLBACK_MODEL` | *(auto-detected)* | Explicit model ID override |
| `LOCAL_FALLBACK_API_KEY` | `lm-studio` | Bearer token if required by your local server |
| `LOCAL_FALLBACK_TIMEOUT` | `120` | Request timeout in seconds |
| `LOCAL_FALLBACK_DATA_DIR` | `$PLUGIN_DATA` or `~/.gemini/local-fallback` | Storage for handoffs and return summaries |

## Running Tests

```powershell
python -m unittest discover -s tests -v
```
