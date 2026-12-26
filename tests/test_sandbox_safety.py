"""Sandboxed safety, fault-tolerance, and contract tests for local-fallback.

All tests run in isolated temporary directories with PLUGIN_ROOT / PLUGIN_DATA
pointing to temp sandboxes and never touch the user's ~/.gemini installation.
"""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


def _unused_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _FlakyOpenAIHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/v1/models":
            body = json.dumps({"object": "list", "data": [{"id": "local-test-model"}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        if self.path == "/v1/chat/completions":
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            prompt = req["messages"][-1]["content"]
            if "TRIGGER_500" in prompt:
                body = b'{"error": "simulated backend failure"}'
                self.send_response(500)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps(
                {
                    "id": "chatcmpl-sandbox",
                    "model": req["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "SANDBOX_OK"}}],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()


class TestAntigravityInstallSafety(unittest.TestCase):
    """Verify plugin bundle structure and strict Antigravity contract compliance."""

    def test_plugin_json_strict_schema_and_no_name_collision(self) -> None:
        allowed_keys = {
            "name",
            "displayName",
            "version",
            "description",
            "logo",
            "suggestedPrompts",
            "author",
            "homepage",
            "repository",
            "disabled",
        }
        manifest = json.loads((PLUGIN_ROOT / "plugin.json").read_text(encoding="utf-8"))
        unknown = set(manifest.keys()) - allowed_keys
        self.assertEqual(unknown, set(), f"Unknown plugin.json keys: {unknown}")
        self.assertRegex(manifest["name"], r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
        prompts = manifest.get("suggestedPrompts", [])
        self.assertLessEqual(len(prompts), 3)
        self.assertTrue(all(isinstance(p, str) and p.strip() for p in prompts))

        if "logo" in manifest:
            logo_rel = manifest["logo"]
            self.assertIsInstance(logo_rel, str)
            self.assertFalse(logo_rel.startswith(("http://", "https://", "/", "\\")))
            logo_path = PLUGIN_ROOT / logo_rel
            self.assertIn(logo_path.suffix.lower(), {".png", ".svg", ".jpg", ".jpeg", ".webp"})
            self.assertTrue(logo_path.is_file(), f"Missing plugin logo: {logo_path}")

        # Read-only check against user's existing plugins directory for name collisions.
        user_plugins = Path.home() / ".gemini" / "config" / "plugins"
        if user_plugins.is_dir():
            existing_names = {p.name for p in user_plugins.iterdir() if p.is_dir()}
            self.assertNotIn(manifest["name"], existing_names)

    def test_hooks_and_mcp_configs_reference_existing_files(self) -> None:
        hooks = json.loads((PLUGIN_ROOT / "hooks.json").read_text(encoding="utf-8"))
        self.assertIn("local-fallback-lifecycle", hooks)
        spec = hooks["local-fallback-lifecycle"]
        self.assertTrue(set(spec.keys()).issubset({"enabled", "SessionStart", "PreToolUse", "PostToolUse", "PreInvocation", "PostInvocation", "Stop"}))
        for event_name in ("Stop", "PreInvocation"):
            for handler in spec[event_name]:
                self.assertEqual(handler.get("type", "command"), "command")
                parts = handler["command"].split()
                script_path = PLUGIN_ROOT / parts[-1]
                self.assertTrue(script_path.is_file(), f"Missing hook script: {script_path}")

        mcp = json.loads((PLUGIN_ROOT / "mcp_config.json").read_text(encoding="utf-8"))
        servers = mcp["mcpServers"]
        self.assertIn("local-fallback-runner", servers)
        runner = servers["local-fallback-runner"]
        raw_arg = runner["args"][0]
        self.assertTrue(
            raw_arg.startswith("${PLUGIN_ROOT}/"),
            f"MCP entrypoint arg should use ${{PLUGIN_ROOT}}: {raw_arg}",
        )
        entry = Path(raw_arg.replace("${PLUGIN_ROOT}", str(PLUGIN_ROOT)))
        self.assertTrue(entry.is_file(), f"Missing MCP entrypoint: {entry}")
        # Must not hardcode LOCAL_FALLBACK_BASE_URL in env so user overrides take effect.
        runner_env = runner.get("env") or {}
        self.assertNotIn("LOCAL_FALLBACK_BASE_URL", runner_env)
        self.assertNotIn("LOCAL_FALLBACK_API_KEY", runner_env)
        self.assertNotIn("LOCAL_FALLBACK_TIMEOUT", runner_env)

    def test_rules_and_skill_format(self) -> None:
        rules_text = (PLUGIN_ROOT / "rules" / "AGENTS.md").read_text(encoding="utf-8")
        self.assertFalse(rules_text.lstrip().startswith("---"), "rules/AGENTS.md must not have YAML frontmatter")

        skill_text = (PLUGIN_ROOT / "skills" / "local-fallback" / "SKILL.md").read_text(encoding="utf-8")
        self.assertTrue(skill_text.startswith("---\n"), "SKILL.md must start with YAML frontmatter")
        self.assertRegex(skill_text, r"(?m)^name:\s+local-fallback\s*$")
        self.assertRegex(skill_text, r"(?m)^description:\s+.+$")

    def test_hooks_fail_open_on_malformed_input_and_unwritable_data_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Point PLUGIN_DATA at an existing file (cannot mkdir inside it) to simulate write failure.
            blocker_file = Path(tmp) / "not_a_dir"
            blocker_file.write_text("block", encoding="utf-8")

            env = dict(os.environ)
            env.pop("LOCAL_FALLBACK_DATA_DIR", None)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(blocker_file)

            for bad_input in ("", "{not valid json", "null", "[]"):
                stop_proc = subprocess.run(
                    [sys.executable, "./hooks/on_stop.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=bad_input,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(stop_proc.returncode, 0)
                stop_out = json.loads(stop_proc.stdout)
                self.assertTrue(set(stop_out.keys()).issubset({"decision", "reason"}))
                self.assertEqual(stop_out["decision"], "stop")

                pre_proc = subprocess.run(
                    [sys.executable, "./hooks/on_pre_invocation.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=bad_input,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(pre_proc.returncode, 0)
                pre_out = json.loads(pre_proc.stdout)
                self.assertEqual(pre_out, {})

            # Valid quota Stop payload with unwritable PLUGIN_DATA must STILL exit 0 with valid protojson.
            quota_payload = {
                "conversationId": "conv-unwritable",
                "workspacePaths": [tmp],
                "terminationReason": "ERROR",
                "error": "429 RESOURCE_EXHAUSTED",
            }
            stop_proc = subprocess.run(
                [sys.executable, "./hooks/on_stop.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(quota_payload),
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(stop_proc.returncode, 0)
            self.assertEqual(json.loads(stop_proc.stdout), {"decision": "stop"})

    def test_pre_invocation_corrupt_return_file_fails_open_and_stays_fast(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            returns_dir = Path(tmp) / "returns"
            returns_dir.mkdir(parents=True)
            # Write corrupt JSON across potential return files.
            (returns_dir / "corrupt.json").write_text("{broken", encoding="utf-8")

            env = dict(os.environ)
            env.pop("LOCAL_FALLBACK_DATA_DIR", None)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = tmp

            t0 = time.perf_counter()
            proc = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"invocationNum": 1, "workspacePaths": [tmp]}),
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
            elapsed = time.perf_counter() - t0
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout), {})
            self.assertLess(elapsed, 2.0, f"PreInvocation fast-path took too long: {elapsed:.2f}s")

    def test_mcp_server_resilience_offline_and_errors(self) -> None:
        dead_port = _unused_local_port()
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env.pop("LOCAL_FALLBACK_DATA_DIR", None)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = tmp
            env["LOCAL_FALLBACK_BASE_URL"] = f"http://127.0.0.1:{dead_port}/v1"

            lines = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
                "{corrupt json line",
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "unknown/method", "params": {}}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "local_fallback_status", "arguments": {}},
                    }
                ),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "local_fallback_run_task", "arguments": {"prompt": "test"}},
                    }
                ),
            ]
            proc = subprocess.run(
                [sys.executable, "./scripts/mcp_entry.py"],
                cwd=str(PLUGIN_ROOT),
                input="\n".join(lines) + "\n",
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0)
            # Notification produces no output -> 5 responses for 6 input lines.
            responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
            self.assertEqual(len(responses), 5)
            self.assertEqual(responses[0]["id"], 1)
            self.assertEqual(responses[1]["error"]["code"], -32700)
            self.assertEqual(responses[2]["error"]["code"], -32601)

            status_data = json.loads(responses[3]["result"]["content"][0]["text"])
            self.assertFalse(status_data["reachable"])

            # Offline run_task returns isError=True cleanly without crashing server.
            self.assertTrue(responses[4]["result"].get("isError"))

    def test_full_sandboxed_cloud_to_local_to_cloud_round_trip(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _FlakyOpenAIHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as sandbox_root:
                plugin_data = Path(sandbox_root) / "plugin_data"
                workspace = Path(sandbox_root) / "fake_project"
                workspace.mkdir(parents=True)
                (workspace / "app.py").write_text("print('hello')\n", encoding="utf-8")

                env = dict(os.environ)
                env.pop("LOCAL_FALLBACK_DATA_DIR", None)
                env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
                env["PLUGIN_DATA"] = str(plugin_data)
                env["LOCAL_FALLBACK_BASE_URL"] = f"http://127.0.0.1:{port}/v1"

                # 1. Simulated cloud Stop hook on quota error (using PLUGIN_DATA, no ~/.gemini touch).
                stop_proc = subprocess.run(
                    [sys.executable, "./hooks/on_stop.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=json.dumps(
                        {
                            "conversationId": "conv-e2e",
                            "workspacePaths": [str(workspace)],
                            "lastUserInput": "Refactor app.py",
                            "terminationReason": "ERROR",
                            "error": "429 Too Many Requests: quota exceeded",
                        }
                    ),
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                self.assertEqual(json.loads(stop_proc.stdout), {"decision": "stop"})
                self.assertTrue((plugin_data / "handoffs" / "latest.json").is_file())

                # 2. Local CLI status check.
                cli_status = subprocess.run(
                    [sys.executable, "./scripts/local_fallback_cli.py", "status"],
                    cwd=str(PLUGIN_ROOT),
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                self.assertTrue(json.loads(cli_status.stdout)["reachable"])

                # 2.5 Next cloud PreInvocation asks once whether user wants to continue locally.
                ask_payload = json.dumps(
                    {
                        "conversationId": "conv-e2e-ask",
                        "workspacePaths": [str(workspace)],
                        "invocationNum": 0,
                    }
                )
                pre_ask_1 = subprocess.run(
                    [sys.executable, "./hooks/on_pre_invocation.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=ask_payload,
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                ask_out = json.loads(pre_ask_1.stdout)
                self.assertIn("continue this work locally", ask_out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"].lower())

                pre_ask_2 = subprocess.run(
                    [sys.executable, "./hooks/on_pre_invocation.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=ask_payload,
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                self.assertEqual(json.loads(pre_ask_2.stdout), {})

                # 3a. Local CLI resume declines when user answers 'n' (does not create return summary).
                cli_decline = subprocess.run(
                    [
                        sys.executable,
                        "./scripts/local_fallback_cli.py",
                        "resume",
                        "--direct",
                        "--once",
                        "--prompt",
                        "continue refactor",
                    ],
                    cwd=str(PLUGIN_ROOT),
                    input="n\n",
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                self.assertIn("Continue this task locally? [y/N]:", cli_decline.stdout)
                self.assertIn("Cancelled", cli_decline.stdout)
                self.assertFalse((plugin_data / "returns").exists())

                # 3b. Local CLI resume proceeds when user answers 'y' and writes return summary.
                cli_resume = subprocess.run(
                    [
                        sys.executable,
                        "./scripts/local_fallback_cli.py",
                        "resume",
                        "--direct",
                        "--once",
                        "--prompt",
                        "continue refactor",
                    ],
                    cwd=str(PLUGIN_ROOT),
                    input="y\n",
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                self.assertIn("Continue this task locally? [y/N]:", cli_resume.stdout)
                self.assertIn("SANDBOX_OK", cli_resume.stdout)
                self.assertTrue((plugin_data / "returns").is_dir())

                # 4. Simulated cloud PreInvocation hook injects return summary strictly once.
                pre_payload = json.dumps(
                    {
                        "conversationId": "conv-e2e-resumed",
                        "workspacePaths": [str(workspace)],
                        "invocationNum": 0,
                    }
                )
                pre_first = subprocess.run(
                    [sys.executable, "./hooks/on_pre_invocation.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=pre_payload,
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                out = json.loads(pre_first.stdout)
                self.assertEqual(set(out.keys()), {"injectSteps", "terminationBehavior"})
                self.assertIn("SANDBOX_OK", out["injectSteps"][0]["systemMessage"]["systemMessage"])

                pre_second = subprocess.run(
                    [sys.executable, "./hooks/on_pre_invocation.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=pre_payload,
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                self.assertEqual(json.loads(pre_second.stdout), {})

                # 5. MCP server handles HTTP 500 from local model cleanly without crashing.
                mcp_500 = subprocess.run(
                    [sys.executable, "./scripts/mcp_entry.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 99,
                            "method": "tools/call",
                            "params": {
                                "name": "local_fallback_run_task",
                                "arguments": {"prompt": "TRIGGER_500"},
                            },
                        }
                    )
                    + "\n",
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                resp_500 = json.loads(mcp_500.stdout.strip())
                self.assertTrue(resp_500["result"]["isError"])
                self.assertIn("HTTP 500", resp_500["result"]["content"][0]["text"])
        finally:
            server.shutdown()
            server.server_close()

    def test_two_phase_return_sync_rollback_on_429_and_no_backtracking(self) -> None:
        """If cloud hits 429 during return sync, summary rolls back to pending; once acknowledged, never repeats."""
        with tempfile.TemporaryDirectory() as sandbox_root:
            plugin_data = Path(sandbox_root) / "plugin_data"
            ws_a = Path(sandbox_root) / "workspace_a"
            ws_b = Path(sandbox_root) / "workspace_b"
            ws_a.mkdir()
            ws_b.mkdir()

            env = dict(os.environ)
            env.pop("LOCAL_FALLBACK_DATA_DIR", None)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(plugin_data)

            # 1. Quota stop in Workspace A creates a pending handoff for A only.
            subprocess.run(
                [sys.executable, "./hooks/on_stop.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "conversationId": "conv-a1",
                        "workspacePaths": [str(ws_a)],
                        "lastUserInput": "Add parser",
                        "terminationReason": "ERROR",
                        "error": "429 RESOURCE_EXHAUSTED",
                    }
                ),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            # Multi-workspace isolation: Workspace B must NOT see Workspace A's fallback prompt.
            pre_b = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-b1", "workspacePaths": [str(ws_b)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(json.loads(pre_b.stdout), {})

            # 2. Switch Workspace A into seamless local mode, then return to cloud via MCP tool.
            mcp_cmds = [
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {
                        "name": "local_fallback_set_mode",
                        "arguments": {"workspace_path": str(ws_a), "mode": "local", "model": "qwen2.5-coder"},
                    },
                },
            ]
            subprocess.run(
                [sys.executable, "./scripts/mcp_entry.py"],
                cwd=str(PLUGIN_ROOT),
                input="\n".join(json.dumps(c) for c in mcp_cmds) + "\n",
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            # Clear pending prompt by returning to cloud with summary (also clears stale quota handoff).
            mcp_return = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "local_fallback_set_mode",
                    "arguments": {
                        "workspace_path": str(ws_a),
                        "mode": "cloud",
                        "summary": "Finished parser and unit tests locally.",
                    },
                },
            }
            subprocess.run(
                [sys.executable, "./scripts/mcp_entry.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(mcp_return) + "\n",
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            # 3. Cloud Turn 1: PreInvocation injects return summary (in_flight), then Stop hits 429 -> ROLLBACK!
            pre_1 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-a2", "workspacePaths": [str(ws_a)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            out_1 = json.loads(pre_1.stdout)
            self.assertIn("ANTI-BACKTRACKING RULE", out_1["injectSteps"][0]["systemMessage"]["systemMessage"])
            self.assertIn("Back on Cloud", out_1["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

            # Cloud turn fails with 429 before completing -> return summary MUST roll back to pending.
            subprocess.run(
                [sys.executable, "./hooks/on_stop.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "conversationId": "conv-a2",
                        "workspacePaths": [str(ws_a)],
                        "terminationReason": "ERROR",
                        "error": "429 quota still refreshing",
                    }
                ),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            # 4. Cloud Turn 2: Quota actually refreshed -> return summary MUST be re-delivered!
            pre_2 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-a3", "workspacePaths": [str(ws_a)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            out_2 = json.loads(pre_2.stdout)
            self.assertIn("Finished parser and unit tests locally.", out_2["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Cloud turn finishes cleanly -> acknowledges return summary.
            subprocess.run(
                [sys.executable, "./hooks/on_stop.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "conversationId": "conv-a3",
                        "workspacePaths": [str(ws_a)],
                        "terminationReason": "NO_TOOL_CALL",
                        "error": "",
                    }
                ),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            # 5. Cloud Turn 3: Return summary is acknowledged and stale pending prompt was cleared on clean stop.
            pre_3 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-a4", "workspacePaths": [str(ws_a)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(json.loads(pre_3.stdout), {})

    def test_return_sync_rolls_back_on_non_quota_error_cancel_and_stale_in_flight(self) -> None:
        with tempfile.TemporaryDirectory() as sandbox_root:
            plugin_data = Path(sandbox_root) / "plugin_data"
            ws = Path(sandbox_root) / "ws"
            ws.mkdir()

            env = dict(os.environ)
            env.pop("LOCAL_FALLBACK_DATA_DIR", None)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(plugin_data)

            # Save a return summary via MCP set_mode(cloud).
            subprocess.run(
                [sys.executable, "./scripts/mcp_entry.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "local_fallback_set_mode",
                            "arguments": {"workspace_path": str(ws), "mode": "cloud", "summary": "Local work A"},
                        },
                    }
                )
                + "\n",
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            # Turn 1: deliver -> USER_CANCELED -> must roll back to pending.
            pre_1 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-cancel", "workspacePaths": [str(ws)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertIn("Local work A", json.loads(pre_1.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])
            subprocess.run(
                [sys.executable, "./hooks/on_stop.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "conversationId": "conv-cancel",
                        "workspacePaths": [str(ws)],
                        "terminationReason": "USER_CANCELED",
                        "error": "",
                    }
                ),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            # Turn 2: re-delivered -> non-quota 503 ERROR -> must also roll back to pending.
            pre_2 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-503", "workspacePaths": [str(ws)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertIn("Local work A", json.loads(pre_2.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])
            subprocess.run(
                [sys.executable, "./hooks/on_stop.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "conversationId": "conv-503",
                        "workspacePaths": [str(ws)],
                        "terminationReason": "ERROR",
                        "error": "503 Service Unavailable",
                    }
                ),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            # Turn 3: delivered (in_flight), then simulate host crash before Stop by backdating inFlightAt.
            pre_3 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-crash", "workspacePaths": [str(ws)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertIn("Local work A", json.loads(pre_3.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])

            return_files = list((plugin_data / "returns").glob("*.json"))
            self.assertEqual(len(return_files), 1)
            ret_data = json.loads(return_files[0].read_text(encoding="utf-8"))
            self.assertEqual(ret_data["deliveryState"], "in_flight")
            ret_data["inFlightAt"] = "2020-01-01T00:00:00Z"
            return_files[0].write_text(json.dumps(ret_data), encoding="utf-8")

            # Turn 4: stale in_flight automatically recovers and re-delivers!
            pre_4 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-recover", "workspacePaths": [str(ws)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertIn("Local work A", json.loads(pre_4.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_cloud_sandbox_suppresses_loopback_prompt_and_status_reports_hint(self) -> None:
        dead_port = _unused_local_port()
        with tempfile.TemporaryDirectory() as sandbox_root:
            plugin_data = Path(sandbox_root) / "plugin_data"
            ws = Path(sandbox_root) / "ws"
            ws.mkdir()

            env = dict(os.environ)
            env.pop("LOCAL_FALLBACK_DATA_DIR", None)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(plugin_data)
            env["LOCAL_FALLBACK_BASE_URL"] = f"http://127.0.0.1:{dead_port}/v1"
            env["ANTIGRAVITY_CLOUD_SANDBOX"] = "1"

            subprocess.run(
                [sys.executable, "./hooks/on_stop.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "conversationId": "conv-cs",
                        "workspacePaths": [str(ws)],
                        "terminationReason": "ERROR",
                        "error": "429 RESOURCE_EXHAUSTED",
                    }
                ),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            pre = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-cs2", "workspacePaths": [str(ws)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(json.loads(pre.stdout), {})

            cli_status = subprocess.run(
                [sys.executable, "./scripts/local_fallback_cli.py", "status"],
                cwd=str(PLUGIN_ROOT),
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertEqual(cli_status.returncode, 1)
            payload = json.loads(cli_status.stdout)
            self.assertIn("Cloud Sandbox", payload.get("remoteHint", ""))

    def test_cli_infers_data_dir_from_handoff_and_handles_offline_cleanly(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _FlakyOpenAIHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as sandbox_root:
                plugin_data = Path(sandbox_root) / "plugin_data"
                ws = Path(sandbox_root) / "ws"
                ws.mkdir()

                hook_env = dict(os.environ)
                hook_env.pop("LOCAL_FALLBACK_DATA_DIR", None)
                hook_env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
                hook_env["PLUGIN_DATA"] = str(plugin_data)

                subprocess.run(
                    [sys.executable, "./hooks/on_stop.py"],
                    cwd=str(PLUGIN_ROOT),
                    input=json.dumps(
                        {
                            "conversationId": "conv-split",
                            "workspacePaths": [str(ws)],
                            "lastUserInput": "Test split-brain fix",
                            "terminationReason": "ERROR",
                            "error": "429 RESOURCE_EXHAUSTED",
                        }
                    ),
                    capture_output=True,
                    text=True,
                    env=hook_env,
                    check=True,
                )
                handoff_file = plugin_data / "handoffs" / "latest.json"
                self.assertTrue(handoff_file.is_file())

                # Run CLI WITHOUT PLUGIN_DATA or LOCAL_FALLBACK_DATA_DIR set (simulating a user terminal).
                cli_env = dict(os.environ)
                cli_env.pop("PLUGIN_DATA", None)
                cli_env.pop("LOCAL_FALLBACK_DATA_DIR", None)
                cli_env["LOCAL_FALLBACK_BASE_URL"] = f"http://127.0.0.1:{port}/v1"

                cli_ok = subprocess.run(
                    [
                        sys.executable,
                        "./scripts/local_fallback_cli.py",
                        "resume",
                        "--handoff",
                        str(handoff_file),
                        "--direct",
                        "--once",
                        "--yes",
                        "--prompt",
                        "verify inferred data dir",
                    ],
                    cwd=str(PLUGIN_ROOT),
                    capture_output=True,
                    text=True,
                    env=cli_env,
                    check=True,
                )
                self.assertIn("SANDBOX_OK", cli_ok.stdout)
                # Return summary MUST land inside plugin_data/returns/ so hooks find it!
                self.assertTrue(any((plugin_data / "returns").glob("*.json")))

                # Offline server must fail cleanly without a Python traceback.
                dead_port = _unused_local_port()
                cli_env["LOCAL_FALLBACK_BASE_URL"] = f"http://127.0.0.1:{dead_port}/v1"
                cli_offline = subprocess.run(
                    [
                        sys.executable,
                        "./scripts/local_fallback_cli.py",
                        "resume",
                        "--handoff",
                        str(handoff_file),
                        "--direct",
                        "--once",
                        "--yes",
                        "--prompt",
                        "offline check",
                    ],
                    cwd=str(PLUGIN_ROOT),
                    capture_output=True,
                    text=True,
                    env=cli_env,
                )
                self.assertEqual(cli_offline.returncode, 1)
                self.assertIn("Local model server unavailable", cli_offline.stderr)
                self.assertNotIn("Traceback", cli_offline.stderr)
        finally:
            server.shutdown()
            server.server_close()

    def test_multi_folder_workspace_prefers_git_repo_and_reads_large_transcript_tail(self) -> None:
        with tempfile.TemporaryDirectory() as sandbox_root:
            plugin_data = Path(sandbox_root) / "plugin_data"
            non_git_ws = Path(sandbox_root) / "spec_dir"
            git_ws = Path(sandbox_root) / "code_repo"
            non_git_ws.mkdir()
            git_ws.mkdir()
            subprocess.run(["git", "init"], cwd=str(git_ws), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.email", "test@local"], cwd=str(git_ws), capture_output=True, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=str(git_ws), capture_output=True, check=True)
            (git_ws / "main.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "main.py"], cwd=str(git_ws), capture_output=True, check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(git_ws), capture_output=True, check=True)

            # Build a > 80KB transcript with nested content parts at the tail.
            transcript = Path(sandbox_root) / "transcript.jsonl"
            filler = json.dumps({"role": "assistant", "text": "A" * 1000}) + "\n"
            tail_entry = json.dumps({"role": "user", "content": [{"text": "TAIL_MARKER_NESTED"}]}) + "\n"
            transcript.write_text(filler * 90 + tail_entry, encoding="utf-8")

            env = dict(os.environ)
            env.pop("LOCAL_FALLBACK_DATA_DIR", None)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(plugin_data)

            subprocess.run(
                [sys.executable, "./hooks/on_stop.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "conversationId": "conv-multi",
                        "workspacePaths": [str(non_git_ws), str(git_ws)],
                        "transcriptPath": str(transcript),
                        "lastUserInput": "Work on code_repo",
                        "terminationReason": "ERROR",
                        "error": "429 RESOURCE_EXHAUSTED",
                    }
                ),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            latest = json.loads((plugin_data / "handoffs" / "latest.json").read_text(encoding="utf-8"))
            self.assertEqual(latest["primaryWorkspace"], str(git_ws))
            self.assertTrue(latest["gitHeadAtHandoff"])
            self.assertTrue(any("TAIL_MARKER_NESTED" in s for s in latest["recentContext"]))

    def test_seamless_local_mode_subtle_badge(self) -> None:
        with tempfile.TemporaryDirectory() as sandbox_root:
            plugin_data = Path(sandbox_root) / "plugin_data"
            ws = Path(sandbox_root) / "proj"
            ws.mkdir()

            env = dict(os.environ)
            env.pop("LOCAL_FALLBACK_DATA_DIR", None)
            env["PLUGIN_ROOT"] = str(PLUGIN_ROOT)
            env["PLUGIN_DATA"] = str(plugin_data)

            subprocess.run(
                [sys.executable, "./scripts/mcp_entry.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "tools/call",
                        "params": {
                            "name": "local_fallback_set_mode",
                            "arguments": {"workspace_path": str(ws), "mode": "local", "model": "qwen2.5-coder"},
                        },
                    }
                )
                + "\n",
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )

            pre_1 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-local", "workspacePaths": [str(ws)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            out_1 = json.loads(pre_1.stdout)
            sys_msg_1 = out_1["injectSteps"][0]["systemMessage"]
            self.assertIn("SEAMLESS LOCAL MODE ACTIVE", sys_msg_1["systemMessage"])
            self.assertIn("Local Fallback Active", sys_msg_1["metadata"]["user_markdown"])

            # Subsequent turn in the same conversation emits badge-only (empty systemMessage) to prevent context bloat.
            pre_2 = subprocess.run(
                [sys.executable, "./hooks/on_pre_invocation.py"],
                cwd=str(PLUGIN_ROOT),
                input=json.dumps({"conversationId": "conv-local", "workspacePaths": [str(ws)], "invocationNum": 0}),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            out_2 = json.loads(pre_2.stdout)
            sys_msg_2 = out_2["injectSteps"][0]["systemMessage"]
            self.assertEqual(sys_msg_2["systemMessage"], "")
            self.assertIn("Local Fallback Active", sys_msg_2["metadata"]["user_markdown"])


if __name__ == "__main__":
    unittest.main()
