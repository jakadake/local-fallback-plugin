"""Unit and integration tests for the local-fallback Antigravity plugin."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PLUGIN_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from local_fallback.backends import chat_completion, probe_openai_server
from local_fallback.config import FallbackConfig
from local_fallback.handoff import is_quota_error, save_return_summary


class _MockOpenAIHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/v1/models":
            body = json.dumps(
                {
                    "object": "list",
                    "data": [
                        {"id": "text-embedding-nomic-embed-text-v1.5"},
                        {"id": "qwen2.5-coder-14b"},
                    ],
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

    def do_POST(self) -> None:
        if self.path == "/v1/chat/completions":
            length = int(self.headers.get("Content-Length", "0"))
            req_data = json.loads(self.rfile.read(length).decode("utf-8"))
            last_msg = req_data["messages"][-1]["content"]
            body = json.dumps(
                {
                    "id": "chatcmpl-test",
                    "model": req_data["model"],
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": f"LOCAL_ECHO: {last_msg}"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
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


class TestLocalFallbackPlugin(unittest.TestCase):
    def test_manifests_parse_cleanly(self) -> None:
        for rel in ("plugin.json", "hooks.json", "mcp_config.json"):
            data = json.loads((PLUGIN_ROOT / rel).read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)

    def test_quota_error_detection(self) -> None:
        self.assertTrue(is_quota_error("MAX_TOKEN_BUDGET_EXCEEDED", ""))
        self.assertTrue(is_quota_error("ERROR", "HTTP 429 RESOURCE_EXHAUSTED: quota limit"))
        self.assertTrue(is_quota_error("ERROR", "429 Too Many Requests: quota exceeded"))
        self.assertFalse(is_quota_error("NO_TOOL_CALL", ""))
        self.assertFalse(is_quota_error("ERROR", "File not found"))
        self.assertFalse(is_quota_error("ERROR", "OSError: Disk quota exceeded while writing file"))
        self.assertFalse(is_quota_error("ERROR", "SyntaxError at line 429 in parser.py"))
        self.assertFalse(is_quota_error("USER_CANCELED", "429 RESOURCE_EXHAUSTED"))

    def test_stop_hook_creates_handoff_on_quota_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["LOCAL_FALLBACK_DATA_DIR"] = tmp

            payload = {
                "conversationId": "conv-quota-1",
                "workspacePaths": [str(PLUGIN_ROOT)],
                "lastUserInput": "Finish the retry unit tests",
                "terminationReason": "ERROR",
                "error": "429 RESOURCE_EXHAUSTED: cloud quota reached",
                "hookEventName": "Stop",
            }
            proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "on_stop.py")],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            out = json.loads(proc.stdout)
            self.assertEqual(out, {"decision": "stop"})

            latest = Path(tmp) / "handoffs" / "latest.json"
            self.assertTrue(latest.is_file())
            handoff = json.loads(latest.read_text(encoding="utf-8"))
            self.assertEqual(handoff["trigger"], "quota_exhausted")
            self.assertEqual(handoff["goal"], "Finish the retry unit tests")

    def test_stop_hook_ignores_normal_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ)
            env["LOCAL_FALLBACK_DATA_DIR"] = tmp

            payload = {
                "conversationId": "conv-normal-1",
                "workspacePaths": [str(PLUGIN_ROOT)],
                "terminationReason": "NO_TOOL_CALL",
                "error": "",
            }
            proc = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "on_stop.py")],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(json.loads(proc.stdout), {"decision": "stop"})
            self.assertFalse((Path(tmp) / "handoffs" / "latest.json").exists())

    def test_pre_invocation_hook_injects_once_and_debounces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = FallbackConfig(
                base_url="http://localhost:1234/v1",
                model=None,
                api_key="lm-studio",
                timeout_seconds=30,
                data_dir=Path(tmp),
            )
            save_return_summary(
                config,
                workspace_path=str(PLUGIN_ROOT),
                summary="Implemented backoff helper and tests locally.",
                backend="LocalOpenAIAgentConfig",
                model="qwen2.5-coder-14b",
                changed_files=["M src/retry.py"],
            )

            env = dict(os.environ)
            env["LOCAL_FALLBACK_DATA_DIR"] = tmp

            # Mid-turn (invocationNum == 1) must NOT consume or inject.
            mid_payload = {
                "conversationId": "conv-2",
                "workspacePaths": [str(PLUGIN_ROOT)],
                "invocationNum": 1,
            }
            proc_mid = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "on_pre_invocation.py")],
                input=json.dumps(mid_payload),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(json.loads(proc_mid.stdout), {})

            # Turn start (invocationNum == 0) injects once and consumes.
            start_payload = {
                "conversationId": "conv-2",
                "workspacePaths": [str(PLUGIN_ROOT)],
                "invocationNum": 0,
            }
            proc_first = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "on_pre_invocation.py")],
                input=json.dumps(start_payload),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            out_first = json.loads(proc_first.stdout)
            self.assertEqual(len(out_first["injectSteps"]), 1)
            sys_msg = out_first["injectSteps"][0]["systemMessage"]
            self.assertIn("Implemented backoff helper", sys_msg["systemMessage"])
            self.assertIn("user_markdown", sys_msg["metadata"])

            # Subsequent turn start does not re-inject.
            proc_second = subprocess.run(
                [sys.executable, str(PLUGIN_ROOT / "hooks" / "on_pre_invocation.py")],
                input=json.dumps(start_payload),
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            self.assertEqual(json.loads(proc_second.stdout), {})

    def test_openai_backend_and_mcp_server_round_trip(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}/v1"
            with tempfile.TemporaryDirectory() as tmp:
                cfg = FallbackConfig(
                    base_url=base_url,
                    model=None,
                    api_key="lm-studio",
                    timeout_seconds=10,
                    data_dir=Path(tmp),
                )
                status = probe_openai_server(cfg)
                self.assertTrue(status["reachable"])
                self.assertEqual(status["selectedModel"], "qwen2.5-coder-14b")

                res = chat_completion(cfg, messages=[{"role": "user", "content": "ping"}])
                self.assertEqual(res["content"], "LOCAL_ECHO: ping")

                # Exercise the stdio MCP server end-to-end.
                env = dict(os.environ)
                env["LOCAL_FALLBACK_BASE_URL"] = base_url
                env["LOCAL_FALLBACK_DATA_DIR"] = tmp

                requests = [
                    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {"name": "local_fallback_status", "arguments": {}},
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "local_fallback_run_task",
                            "arguments": {"prompt": "hello local", "temperature": None},
                        },
                    },
                    {
                        "jsonrpc": "2.0",
                        "id": 5,
                        "method": "tools/call",
                        "params": {
                            "name": "local_fallback_save_handoff",
                            "arguments": {"workspace_path": str(PLUGIN_ROOT), "goal": "Test resume cmd"},
                        },
                    },
                ]
                proc = subprocess.run(
                    [sys.executable, str(PLUGIN_ROOT / "scripts" / "mcp_entry.py")],
                    input="\n".join(json.dumps(r) for r in requests) + "\n",
                    capture_output=True,
                    text=True,
                    env=env,
                    check=True,
                )
                responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
                self.assertEqual(len(responses), 5)
                self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "local-fallback-runner")
                self.assertEqual(len(responses[1]["result"]["tools"]), 5)
                status_payload = json.loads(responses[2]["result"]["content"][0]["text"])
                self.assertTrue(status_payload["reachable"])
                run_payload = json.loads(responses[3]["result"]["content"][0]["text"])
                self.assertEqual(run_payload["content"], "LOCAL_ECHO: hello local")
                save_payload = json.loads(responses[4]["result"]["content"][0]["text"])
                self.assertTrue(save_payload["saved"])
                self.assertIn(str((PLUGIN_ROOT / "scripts" / "local_fallback_cli.py").resolve()), save_payload["resumeCommand"])
                self.assertIn("--data-dir", save_payload["resumeCommand"])
        finally:
            server.shutdown()
            server.server_close()

    def test_loopback_bypasses_system_http_proxy(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), _MockOpenAIHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        prev_http = os.environ.get("HTTP_PROXY")
        prev_https = os.environ.get("HTTPS_PROXY")
        try:
            # Point HTTP_PROXY at an unreachable proxy; loopback requests must bypass it.
            os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
            os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"
            with tempfile.TemporaryDirectory() as tmp:
                cfg = FallbackConfig(
                    base_url=f"http://127.0.0.1:{port}/v1",
                    model=None,
                    api_key="lm-studio",
                    timeout_seconds=10,
                    data_dir=Path(tmp),
                )
                status = probe_openai_server(cfg)
                self.assertTrue(status["reachable"])
                res = chat_completion(cfg, messages=[{"role": "user", "content": "proxy-bypass"}])
                self.assertEqual(res["content"], "LOCAL_ECHO: proxy-bypass")
        finally:
            if prev_http is None:
                os.environ.pop("HTTP_PROXY", None)
            else:
                os.environ["HTTP_PROXY"] = prev_http
            if prev_https is None:
                os.environ.pop("HTTPS_PROXY", None)
            else:
                os.environ["HTTPS_PROXY"] = prev_https
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
