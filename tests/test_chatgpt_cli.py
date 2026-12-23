"""Run the real Iter loop, its worker processes and the SDK without external requests."""
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[1]


def run_with_fake_server():
    # This runs in a separate Python process so Ctrl+C and sys.exit reach the real loop.
    def handle(transport, request):
        body = json.loads(request.content)
        assert request.headers["Authorization"] in {"Bearer test-api-key", "Bearer test-access-token"}
        first = not Path("requests.jsonl").exists()
        with open("requests.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"url": str(request.url), "key": request.headers["Authorization"],
                                "menu": sys.modules["tui"]._model_menu_enabled(), "body": body}) + "\n")
        second = Path("executed").exists()
        if request.url.path.endswith("/chat/completions"):
            if second:
                raise KeyboardInterrupt
            call = {"index": 0, "id": "c1", "type": "function", "function": {"name": "record", "arguments": "{"}}
            rest = {"index": 0, "function": {"arguments": "}"}}
            chunk = {"id": "resp", "model": body["model"], "created": 1, "object": "chat.completion.chunk"}
            chunks = [
                dict(chunk, choices=[{"index": 0, "delta": {"role": "assistant", "tool_calls": [call]}}]),
                dict(chunk, choices=[{"index": 0, "delta": {"tool_calls": [rest]}}]),
            ]
            if body["model"] != "unfinished":
                chunks.append(dict(chunk, choices=[{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]))
                chunks.append(dict(chunk, choices=[], usage={"prompt_tokens": 17, "completion_tokens": 9,
                                                             "total_tokens": 26, "prompt_tokens_details": {"cached_tokens": 7}}))
            data = "".join(f"data: {json.dumps(item)}\n\n" for item in chunks)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  content=data + "data: [DONE]\n\n")
        if second:
            return httpx.Response(429, json={"error": {"code": "subscription_sharing_usage_limit_exceeded"}})
        response = {"id": "resp", "status": "completed", "model": "demo",
                    "output": [{"type": "function_call", "namespace": "iter", "name": "record",
                                "arguments": "{}", "call_id": "c1"}],
                    "usage": {"input_tokens": 17, "output_tokens": 9, "input_tokens_details": {"cached_tokens": 7}}}
        event = {"type": "response.completed", "response": response}
        if first:
            # An item can finish even when the response stream ends prematurely.
            event = {"type": "response.output_item.done", "output_index": 0,
                     "item": dict(response["output"][0], call_id="interrupted_call")}
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                              content=f"data: {json.dumps(event)}\n\n")

    sys.argv = [str(ROOT / "iter.py")]
    sys.path.insert(0, str(ROOT))
    with patch.object(httpx.HTTPTransport, "handle_request", handle):
        runpy.run_path(sys.argv[0], run_name="__main__")


class IterCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.home = self.root / "profiles"
        self.env = dict(PATH=os.environ["PATH"], HOME=temp.name, ITER_CHATGPT_HOME=str(self.home),
                        LLM_MODEL="demo", REASONING_EFFORT="high", ITER_TUI="0", INIT_WAIT="0",
                        SLOW_STEP_DELAY="0", BASE_URL="https://example.invalid/v1", AI_API_KEY="test-api-key",
                        PYTHONDONTWRITEBYTECODE="1")

    def run_cli(self, *args, backend=None):
        env = self.env.copy()
        if backend is not None:
            env["LLM_BACKEND"] = backend
        command = [str(ROOT / "chatgpt_cli.py"), *args] if args else [__file__, "--mock-iter"]
        result = subprocess.run([sys.executable, *command],
                                env=env, cwd=self.workspace, stdin=subprocess.DEVNULL, capture_output=True,
                                text=True, timeout=20)
        self.assertNotIn("test-access-token", result.stdout + result.stderr)
        self.assertNotIn("test-refresh-token", result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        return result

    def setup_loop(self):
        shutil.copyfile(ROOT / "prompt.txt", self.workspace / "prompt.txt")
        shutil.copytree(ROOT / "transformations", self.workspace / "transformations")
        (self.workspace / "channels").mkdir()
        (self.workspace / "channels" / "test.py").write_text(
            'def receive(experience):\n    return None if experience else "Please record one step"\n')
        (self.workspace / "tools").mkdir()
        (self.workspace / "tools" / "record.py").write_text(
            'DESCRIPTION = "Record a step"\n'
            'def run():\n    with open("executed", "a") as f:\n        f.write("done")\n    return "recorded"\n')

    def requests(self):
        history = (self.workspace / "experience.json").read_text()
        self.assertNotIn("test-access-token", history)
        self.assertNotIn("test-refresh-token", history)
        self.assertIn("Please record one step", json.loads(history)[0]["content"])
        self.assertIn("recorded", json.loads(history)[-1]["content"])
        return [json.loads(line) for line in (self.workspace / "requests.jsonl").read_text().splitlines()]

    def test_signed_out_commands_and_no_api_fallback(self):
        self.assertIn("--no-browser", self.run_cli("login", "--help").stdout)
        self.assertIn("Signed out", self.run_cli("status").stdout)
        self.assertIn("chatgpt_cli.py login", self.run_cli("models").stderr)
        self.assertIn("Signed out", self.run_cli("logout").stdout)
        result = self.run_cli(backend="chatgpt")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("chatgpt_cli.py login", result.stderr)
        self.assertFalse((self.workspace / "requests.jsonl").exists())
        self.assertFalse((self.workspace / "experience.json").exists())

    def test_rejects_backend_typo_and_missing_model(self):
        del self.env["BASE_URL"]
        self.assertIn("LLM_BACKEND", self.run_cli(backend="chatgtp").stderr)
        del self.env["LLM_MODEL"]
        self.assertIn("LLM_MODEL", self.run_cli(backend="chatgpt").stderr)
        self.assertFalse((self.workspace / "requests.jsonl").exists())

    def test_chatgpt_plan_loop(self):
        # Retry the interrupted first turn, then force history rollover before
        # the next turn. All requests must stay on the plan despite the backup.
        del self.env["BASE_URL"]
        self.env.update(MAX_EXPERIENCE_SIZE="3", RETAIN_EXPERIENCE_SIZE="2", LLM_BACKUP_MODEL="backup",
                        LLM_PROVIDER="example", LLM_BACKUP_PROVIDER="other")
        self.home.mkdir()
        session = {"access_token": "test-access-token", "refresh_token": "test-refresh-token",
                   "expires_at": time.time()+3600, "scope": "chatgpt.tokens.use.direct"}
        (self.home / "default.json").write_text(json.dumps({"client_id": "issued", "session": session}))
        self.assertIn("Plan access granted", self.run_cli("status").stdout)
        self.setup_loop()
        result = self.run_cli(backend="chatgpt")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("settings/usage", result.stderr)
        self.assertIn("demo · ChatGPT · session", result.stdout)
        self.assertIn("tokens 17 → 9 · 7 cached input", result.stdout)
        interrupted, first, second = self.requests()
        self.assertEqual(interrupted, first)
        self.assertEqual(first["body"]["model"], "demo")
        self.assertEqual((self.workspace / "executed").read_text(), "done")
        self.assertNotIn("interrupted_call", (self.workspace / "experience.json").read_text())
        for request in (first, second):
            self.assertFalse(request["menu"])
            self.assertEqual(request["url"], "https://api.openai.com/v1/responses")
            self.assertEqual(request["key"], "Bearer test-access-token")
            self.assertEqual(request["body"]["tool_choice"], "required")
            self.assertNotIn("provider", request["body"])
            self.assertNotIn("max_tokens", request["body"])
        self.assertEqual(first["body"]["tools"][0]["tools"][0]["name"], "record")
        self.assertEqual(first["body"]["reasoning"], {"effort": "high"})
        context = second["body"]["input"]
        self.assertEqual(context[0]["role"], "developer")
        self.assertIn("[test] Please record one step", context[0]["content"])
        self.assertFalse(any(m.get("role") == "user" and "Please record" in m["content"] for m in context))
        self.assertEqual(second["body"]["input"][-2]["type"], "function_call_output")
        self.assertEqual(second["body"]["input"][-2]["call_id"], "c1")

    def test_default_api_key_loop(self):
        self.setup_loop()
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        first, second = self.requests()
        self.assertEqual(first["url"], "https://example.invalid/v1/chat/completions")
        self.assertEqual(first["key"], "Bearer test-api-key")
        self.assertTrue(first["body"]["stream"])
        self.assertEqual(first["body"]["max_tokens"], 20000)
        self.assertEqual(first["body"]["tool_choice"], "required")
        self.assertNotIn("provider", first["body"])
        self.assertNotIn("cached input", result.stdout)
        self.assertNotIn("ChatGPT", result.stdout)
        self.assertIn("first token", result.stdout)
        self.assertTrue(first["body"]["enable_thinking"])
        self.assertEqual(second["body"]["messages"][-2]["tool_call_id"], "c1")
        self.assertFalse(self.home.exists())

    def test_openrouter_retries_unfinished_stream_on_backup_provider(self):
        del self.env["BASE_URL"]
        self.check_routing("https://openrouter.ai/api/v1", "example", menu=True)

    def test_custom_gateway_preserves_primary_and_backup_providers(self):
        self.check_routing(self.env["BASE_URL"], "groq", menu=False)

    def test_provider_slug_does_not_select_subscription(self):
        self.check_routing(self.env["BASE_URL"], "chatgpt", menu=False)

    def check_routing(self, endpoint, slug, menu):
        self.env.update(LLM_MODEL="unfinished", LLM_BACKUP_MODEL="demo", LLM_PROVIDER=slug,
                        LLM_BACKUP_PROVIDER="other", TOOL_CHOICE="auto")
        self.setup_loop()
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        primary, backup, following = self.requests()
        for request, model, provider in ((primary, "unfinished", slug), (backup, "demo", "other"),
                                         (following, "unfinished", slug)):
            self.assertEqual(request["url"], endpoint + "/chat/completions")
            self.assertEqual(request["key"], "Bearer test-api-key")
            self.assertEqual(request["menu"], menu)
            self.assertEqual(request["body"]["model"], model)
            self.assertEqual(request["body"]["provider"], {"only": [provider], "allow_fallbacks": False})
            self.assertEqual(request["body"]["tool_choice"], "auto")
        self.assertFalse(self.home.exists())


if __name__ == "__main__":
    if sys.argv[1:] == ["--mock-iter"]:
        run_with_fake_server()
    else:
        unittest.main()
