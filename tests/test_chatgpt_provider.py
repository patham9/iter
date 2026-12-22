import copy
import json
import os
import unittest
from unittest.mock import Mock, patch

import httpx

from chatgpt_auth import ChatGPTError, RESOURCE
from chatgpt_provider import ChatGPT

USER = {"role": "user", "content": "task"}
TOOL = {"type": "function", "function": {"name": "nop", "description": "Wait",
                                         "parameters": {"type": "object", "properties": {}}}}
CALL = {"type": "function_call", "name": "nop", "namespace": "iter", "call_id": "call_1", "arguments": "{}"}
USAGE = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 75},
         "output_tokens": 12, "output_tokens_details": {"reasoning_tokens": 3}}


def end(items, **extra):
    return {"type": "response.completed", "response": {"id": "resp", "model": "primary", "status": "completed",
                                                       "output": items, "usage": USAGE, **extra}}


def stream(*events):
    data = "".join("data: " + json.dumps(event) + "\n\n" for event in events)
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=data)


class Provider(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.responses = []
        self.account = Mock()
        self.account.access_token.side_effect = lambda rejected=None: "new" if rejected else "original"

        def handle(request):
            self.sent.append(request)
            return self.responses.pop(0)

        http = httpx.Client(transport=httpx.MockTransport(handle))
        self.addCleanup(http.close)
        with patch.dict(os.environ, OPENAI_API_KEY="paid", AI_API_KEY="paid", BASE_URL="https://wrong.invalid",
                        OPENAI_BASE_URL="https://wrong.invalid", OPENAI_CUSTOM_HEADERS="Authorization: Bearer paid"):
            self.provider = ChatGPT(self.account, "session", 60, "high", http_client=http)

    def call(self, messages=None, backup=""):
        return self.provider.complete("primary", backup, messages=messages or [USER], tools=[TOOL], tool_choice="auto")

    def test_full_tool_roundtrip_and_usage(self):
        messages = [
            {"role": "system", "content": "iter prompt"},
            {"role": "user", "content": [{"type": "text", "text": "task"},
                                         {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]},
        ]
        original = copy.deepcopy(messages)
        reasoning = {"type": "reasoning", "summary": [], "encrypted_content": "opaque"}
        call2 = dict(CALL, call_id="call_2")
        self.responses += [stream(end([reasoning, CALL, call2])), stream(end([CALL]))]
        response, model = self.call(messages)
        self.assertEqual(model, "primary")
        self.assertEqual(response.usage.prompt_tokens, 100)
        self.assertEqual(response.usage.prompt_tokens_details.cached_tokens, 75)
        self.assertEqual(response.usage.completion_tokens, 12)
        self.assertEqual(response.usage.completion_tokens_details.reasoning_tokens, 3)
        self.assertEqual(response.usage.total_tokens, 112)
        message = response.choices[0].message
        self.assertEqual(message.tool_calls[0].function.name, "nop")
        self.assertEqual(messages, original)
        self.assertEqual(str(self.sent[0].url), RESOURCE + "/responses")
        self.assertEqual(self.sent[0].headers["Authorization"], "Bearer original")
        params = json.loads(self.sent[0].content)
        self.assertTrue(params["stream"])
        self.assertFalse(params["store"])
        self.assertEqual(params["reasoning"]["effort"], "high")
        self.assertEqual(params["input"][0]["role"], "developer")
        self.assertEqual(params["input"][1]["content"][1]["type"], "input_image")
        self.assertEqual(params["tools"][0]["type"], "namespace")
        self.assertEqual(params["tools"][0]["tools"][0]["name"], "nop")
        for name in ("max_tokens", "max_output_tokens", "enable_thinking", "previous_response_id"):
            self.assertNotIn(name, params)
        messages.append(message.model_dump(exclude_none=True))
        for call in message.tool_calls:
            messages.append({"role": "tool", "tool_call_id": call.id, "content": "SUCCESS"})
        self.call(messages)
        history = json.loads(self.sent[1].content)["input"]
        self.assertEqual(history[2:5], [reasoning, CALL, call2])
        self.assertEqual(history[5:], [{"type": "function_call_output", "call_id": c["call_id"], "output": "SUCCESS"}
                                      for c in (CALL, call2)])

    def test_completed_stream_can_supply_output_items_separately(self):
        self.responses.append(stream({"type": "response.output_item.done", "item": CALL, "output_index": 0}, end([])))
        response, _ = self.call()
        self.assertEqual(response.choices[0].message.tool_calls[0].id, "call_1")

    def test_never_execute_partial_calls(self):
        done = {"type": "response.output_item.done", "item": CALL, "output_index": 0}
        for final in ([], [{"type": "response.incomplete", "response": {}}],
                      [{"type": "error", "code": "failed"}], [end([CALL], status="incomplete")]):
            self.responses.append(stream(done, *final))
            with self.assertRaises(ChatGPTError):
                self.call(backup="other")
        self.assertEqual(len(self.sent), 4)

    def test_limit_during_stream_stops_without_fallback(self):
        error = {"code": "subscription_sharing_usage_limit_exceeded", "message": "private"}
        self.responses.append(stream({"type": "response.failed", "response": {"error": error}}))
        with self.assertRaisesRegex(ChatGPTError, "settings/usage") as failure:
            self.call(backup="other")
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(len(self.sent), 1)

    def test_rejects_unsupported_request_without_leaking_details_or_changing_billing(self):
        self.responses.append(httpx.Response(400, json={"error": {"code": "subscription_sharing_unsupported_capability",
                                                                 "param": "tools", "message": "private"}},
                                             headers={"x-request-id": "req-123"}))
        with self.assertRaisesRegex(ChatGPTError, "HTTP 400.*tools.*req-123") as failure:
            self.call(backup="other")
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(len(self.sent), 1)

    def test_refresh_once_on_unauthorized(self):
        unauthorized = httpx.Response(401, json={"detail": "private"})
        self.responses += [unauthorized, stream(end([CALL]))]
        self.call()
        self.account.access_token.assert_called_with(rejected="original")
        self.assertEqual(self.sent[1].headers["Authorization"], "Bearer new")

    def test_serve_visible_model_slugs(self):
        self.responses.append(httpx.Response(200, json={"models": [{"slug": "available", "visibility": "list"},
                                                                   {"slug": "private", "visibility": "hide"}]}))
        self.assertEqual(self.provider.models(), ["available"])
        self.assertEqual(str(self.sent[0].url), RESOURCE + "/models")
        self.assertEqual(self.sent[0].headers["Authorization"], "Bearer original")

    def test_fallback_uses_same_subscription_on_refusal(self):
        refusal = {"type": "message", "content": [{"type": "refusal", "refusal": "declined"}]}
        self.responses += [stream(end([refusal])), stream(end([CALL], model="other"))]
        response, model = self.call(backup="other")
        self.assertEqual(model, "other")
        self.assertEqual(response.model, "other")
        self.assertEqual(json.loads(self.sent[1].content)["model"], "other")
        self.assertEqual(self.sent[1].headers["Authorization"], "Bearer original")

    @patch("chatgpt_provider.time.sleep")
    def test_bounded_backoff(self, sleep):
        self.responses += [httpx.Response(503, json={"detail": "service unavailable"}) for _ in range(3)]
        with self.assertRaisesRegex(ChatGPTError, "503"):
            self.call()
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(sleep.call_count, 2)
