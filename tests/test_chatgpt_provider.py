import copy
import io
import json
import os
import unittest
from unittest.mock import Mock, call, patch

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
        # An unexpected retry must fail the test instead of outliving the fixtures.
        self.sleep = self.enterContext(patch("chatgpt_provider.time.sleep",
            side_effect=lambda seconds: self.assertTrue(self.responses, "unexpected retry")))
        self.log = self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        self.account = Mock()
        self.account.access_token.side_effect = lambda rejected=None, refresh=True: "new" if rejected else "original"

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
        done = {"type": "response.output_item.done", "item": CALL, "output_index": 1}
        self.responses += [stream(done), stream(done, {"type": "response.incomplete", "response": {}}),
                           stream(done, {"type": "error", "code": "unknown", "message": "private"}),
                           stream(done, end([CALL], status="incomplete")),
                           stream(done, {"type": "response.failed", "response": {"error": {"code": "server_error"}}}),
                           stream(end([dict(CALL, status="incomplete")])), stream(end([dict(CALL, status="failed")])),
                           stream(dict(done, output_index=0, item=dict(CALL, call_id="fresh")), end([]))]
        self.responses[0].headers["x-request-id"] = "req-123"
        response, model = self.call(backup="other")
        self.assertEqual(model, "primary")
        self.assertEqual([c.id for c in response.choices[0].message.tool_calls], ["fresh"])
        self.assertEqual(len(self.sent), 8)
        self.assertEqual({r.content for r in self.sent}, {self.sent[0].content})
        self.assertEqual({r.headers["session_id"] for r in self.sent}, {"session"})
        self.assertIn("req-123", self.log.getvalue())
        self.assertIn("response.output_item.done", self.log.getvalue())
        self.assertIn("Attempt 7", self.log.getvalue())
        self.assertNotIn("private", self.log.getvalue())

    def test_interrupted_and_malformed_streams(self):
        class BrokenStream(httpx.SyncByteStream):
            def __init__(self, error):
                self.error = error

            def __iter__(self):
                yield b'data: {"type":"response.in_progress"}\n\n'
                raise self.error("private")

        for error in (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError):
            self.responses.append(httpx.Response(200, stream=BrokenStream(error)))
        self.responses += [httpx.Response(200, content="data: [DONE]\n\n"),
                           httpx.Response(200, content="data: {bad json\n\n"), stream(end([CALL]))]
        self.call()
        self.assertEqual(len(self.sent), 6)
        self.assertIn("response.in_progress", self.log.getvalue())
        self.assertNotIn("private", self.log.getvalue())

    def test_limit_during_stream_stops_without_fallback(self):
        error = {"code": "subscription_sharing_usage_limit_exceeded", "message": "private"}
        self.responses.append(stream({"type": "response.failed", "response": {"error": error}}))
        with self.assertRaisesRegex(ChatGPTError, "settings/usage") as failure:
            self.call(backup="other")
        self.assertNotIn("private", str(failure.exception))
        self.assertEqual(len(self.sent), 1)

    def test_explicit_limits_stop_even_for_sdk_error_events(self):
        error = {"code": "subscription_sharing_usage_limit_exceeded", "message": "private"}
        self.responses.append(stream({"error": error}))
        with self.assertRaisesRegex(ChatGPTError, "settings/usage"):
            self.call()
        self.sleep.assert_not_called()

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

    def test_unauthorized_after_outage_refreshes_once_then_stops(self):
        self.responses += [httpx.Response(503), httpx.Response(401), httpx.Response(401)]
        with self.assertRaisesRegex(ChatGPTError, "HTTP 401"):
            self.call()
        self.assertEqual([r.headers["Authorization"] for r in self.sent], ["Bearer original"] * 2 + ["Bearer new"])
        self.sleep.assert_called_once_with(1)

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

    def test_model_listing_remains_bounded(self):
        self.responses += [httpx.Response(503), httpx.Response(503), httpx.Response(401)]
        with self.assertRaisesRegex(ChatGPTError, "401"):
            self.provider.models()
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sleep.call_args_list, [call(1), call(2)])

    def test_unbounded_backoff_resets_after_success(self):
        self.responses += [httpx.Response(503) for _ in range(9)]
        self.responses += [stream(end([CALL])), httpx.Response(408), stream(end([CALL]))]
        self.call()
        self.call()
        self.assertEqual(self.sleep.call_args_list, [call(n) for n in (1, 2, 4, 8, 15, 15, 15, 15, 15, 1)])

    def test_ambiguous_rate_limits_retry_and_respect_retry_after(self):
        self.responses += [httpx.Response(429), httpx.Response(429, headers={"Retry-After": "30"}),
                           httpx.Response(429, headers={"Retry-After": "invalid"}), stream(end([CALL]))]
        self.call()
        self.assertEqual(self.sleep.call_args_list, [call(1), call(30), call(4)])

    def test_interrupt_during_retry_stops_immediately(self):
        self.responses.append(stream())
        self.sleep.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.call()
        self.assertEqual(len(self.sent), 1)
