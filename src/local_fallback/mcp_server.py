"""Zero-dependency Stdio MCP server for the local-fallback Antigravity plugin."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from local_fallback import __version__
from local_fallback.backends import chat_completion, probe_openai_server, resolve_model
from local_fallback.config import FallbackConfig, build_resume_command
from local_fallback.handoff import (
    collect_git_status,
    get_workspace_mode,
    list_handoffs,
    save_handoff,
    save_return_summary,
    set_workspace_mode,
)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent.parent
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "local_fallback_status",
        "description": (
            "Check connectivity to the configured LM Studio / OpenAI-compatible local "
            "model server, list loaded models, and report Antigravity SDK availability."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "local_fallback_run_task",
        "description": (
            "Offload a self-contained coding, refactoring, or analysis subtask to the "
            "local OpenAI-compatible model server to conserve cloud quota."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "The task prompt and any necessary code/file context.",
                },
                "system_prompt": {
                    "type": "string",
                    "description": "Optional system instructions for the local model.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional model ID override; auto-selects first loaded model if omitted.",
                },
                "temperature": {
                    "type": "number",
                    "description": "Sampling temperature (default 0.2).",
                },
                "max_tokens": {
                    "type": "integer",
                    "description": "Optional max output tokens.",
                },
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
    {
        "name": "local_fallback_save_handoff",
        "description": (
            "Save a structured session handoff snapshot so work can be resumed "
            "immediately on the local model when cloud quota is exhausted."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_path": {
                    "type": "string",
                    "description": "Absolute path to the project workspace.",
                },
                "goal": {
                    "type": "string",
                    "description": "Concise description of the current objective.",
                },
                "pending_steps": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ordered list of remaining steps.",
                },
                "notes": {
                    "type": "string",
                    "description": "Key files, constraints, or technical decisions.",
                },
            },
            "required": ["workspace_path", "goal"],
            "additionalProperties": False,
        },
    },
    {
        "name": "local_fallback_list_handoffs",
        "description": "List recent saved local-fallback handoff snapshots.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of handoffs to return (default 5).",
                },
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "local_fallback_set_mode",
        "description": (
            "Switch a workspace between 'local' (seamless in-window local offload after user "
            "confirmation) and 'cloud' (clean handoff back to Antigravity cloud with git diff "
            "anti-backtracking sync)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_path": {
                    "type": "string",
                    "description": "Absolute path to the project workspace.",
                },
                "mode": {
                    "type": "string",
                    "enum": ["local", "cloud"],
                    "description": "'local' to offload tasks locally, 'cloud' to return cleanly to cloud.",
                },
                "model": {
                    "type": "string",
                    "description": "Optional local model ID when entering local mode.",
                },
                "summary": {
                    "type": "string",
                    "description": "Concise summary of local work completed when returning to 'cloud'.",
                },
                "reason": {
                    "type": "string",
                    "description": "Optional reason for the mode switch.",
                },
            },
            "required": ["workspace_path", "mode"],
            "additionalProperties": False,
        },
    },
]


def _handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    config = FallbackConfig.from_env()

    if name == "local_fallback_status":
        status = probe_openai_server(config)
        return {"content": [{"type": "text", "text": json.dumps(status, indent=2)}]}

    if name == "local_fallback_run_task":
        prompt = str(arguments.get("prompt") or "").strip()
        if not prompt:
            return {
                "isError": True,
                "content": [{"type": "text", "text": "Error: 'prompt' is required."}],
            }
        messages: list[dict[str, str]] = []
        system_prompt = str(arguments.get("system_prompt") or "").strip()
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        raw_temp = arguments.get("temperature")
        temperature = 0.2 if raw_temp is None else float(raw_temp)
        raw_max_tokens = arguments.get("max_tokens")
        max_tokens = None if raw_max_tokens is None else int(raw_max_tokens)

        result = chat_completion(
            config,
            messages=messages,
            model=arguments.get("model"),
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return {"content": [{"type": "text", "text": json.dumps(result, indent=2)}]}

    if name == "local_fallback_save_handoff":
        workspace_path = str(arguments.get("workspace_path") or "").strip()
        goal = str(arguments.get("goal") or "").strip()
        if not workspace_path or not goal:
            return {
                "isError": True,
                "content": [
                    {"type": "text", "text": "Error: 'workspace_path' and 'goal' are required."}
                ],
            }
        path, payload = save_handoff(
            config,
            workspace_paths=[workspace_path],
            goal=goal,
            trigger="manual",
            pending_steps=list(arguments.get("pending_steps") or []),
            notes=str(arguments.get("notes") or ""),
        )
        response = {
            "saved": True,
            "path": str(path),
            "handoffId": payload["handoffId"],
            "resumeCommand": build_resume_command(PLUGIN_ROOT, config.data_dir, handoff_path=path),
        }
        return {"content": [{"type": "text", "text": json.dumps(response, indent=2)}]}

    if name == "local_fallback_list_handoffs":
        raw_limit = arguments.get("limit")
        limit = max(1, min(50, 5 if raw_limit is None else int(raw_limit)))
        items = list_handoffs(config, limit=limit)
        return {"content": [{"type": "text", "text": json.dumps(items, indent=2)}]}

    if name == "local_fallback_set_mode":
        workspace_path = str(arguments.get("workspace_path") or "").strip()
        mode = str(arguments.get("mode") or "").strip()
        if not workspace_path or mode not in {"local", "cloud"}:
            return {
                "isError": True,
                "content": [
                    {
                        "type": "text",
                        "text": "Error: 'workspace_path' and 'mode' ('local' or 'cloud') are required.",
                    }
                ],
            }
        prev_mode = get_workspace_mode(config, [workspace_path]) or {}
        selected_model = arguments.get("model")
        if mode == "local" and not selected_model:
            try:
                selected_model = resolve_model(config)
            except Exception:
                selected_model = config.model or ""

        state = set_workspace_mode(
            config,
            workspace_path=workspace_path,
            mode=mode,
            model=selected_model,
            reason=str(arguments.get("reason") or ""),
        )

        return_info: dict[str, Any] | None = None
        if mode == "cloud":
            summary = str(arguments.get("summary") or "Returned cleanly from local mode to cloud.").strip()
            return_path, return_payload = save_return_summary(
                config,
                workspace_path=workspace_path,
                summary=summary,
                backend="in-window-local-mode",
                model=str(prev_mode.get("model") or selected_model or "local-model"),
                changed_files=collect_git_status(workspace_path),
                base_git_head=str(prev_mode.get("gitHeadAtSwitch") or ""),
            )
            return_info = {
                "returnSummaryPath": str(return_path),
                "changedFiles": return_payload["changedFiles"],
                "newCommits": return_payload["newCommits"],
            }

        response = {"modeState": state, "returnSync": return_info}
        return {"content": [{"type": "text", "text": json.dumps(response, indent=2)}]}

    return {
        "isError": True,
        "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
    }


def dispatch_request(request: dict[str, Any]) -> dict[str, Any] | None:
    """Process one JSON-RPC 2.0 MCP message and return a response dict (or None for notifications)."""
    method = request.get("method")
    req_id = request.get("id")
    params = request.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "local-fallback-runner", "version": __version__},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        try:
            tool_result = _handle_tool_call(tool_name, arguments)
        except Exception as exc:
            tool_result = {
                "isError": True,
                "content": [{"type": "text", "text": f"Tool error: {exc}"}],
            }
        return {"jsonrpc": "2.0", "id": req_id, "result": tool_result}

    if req_id is None:
        return None

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def main() -> int:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        if not isinstance(request, dict):
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
            }
            sys.stdout.write(json.dumps(err) + "\n")
            sys.stdout.flush()
            continue

        response = dispatch_request(request)
        if response is not None:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
