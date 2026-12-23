"""Translate Iter's chat messages and dynamic tools to ChatGPT plan Responses."""

from email.utils import parsedate_to_datetime
import re
import sys
import time

import httpx
import openai
from openai.types.chat import ChatCompletion

import tui
import utils
from chatgpt_auth import ChatGPTError, RetryableChatGPTError, RESOURCE, USAGE

NAMESPACE = "iter"
USAGE_LIMIT = "subscription_sharing_usage_limit_exceeded"
INVALID_REQUEST_CODES = (
    "subscription_sharing_unsupported_capability", "model_not_found", "unsupported_model",
    "invalid_request_error", "validation_error", "unsupported_parameter", "context_length_exceeded",
)


def _parts(content):
    if isinstance(content, str):
        return content
    parts = []
    for part in content:
        if part["type"] == "text":
            parts.append({"type": "input_text", "text": part["text"]})
        elif part["type"] == "image_url":
            image = part["image_url"]
            if isinstance(image, str):
                image = {"url": image}
            parts.append({"type": "input_image", "image_url": image["url"], "detail": image.get("detail", "auto")})
        else:
            raise ChatGPTError(f"Unsupported ChatGPT message part {part['type']!r}.")
    return parts


def _history(messages):
    items = []
    for message in messages:
        role = message["role"]
        content = message.get("content")
        if role in ("system", "developer", "user"):
            items.append({"type": "message", "role": "developer" if role == "system" else role,
                          "content": _parts(content)})
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": content})
        elif role == "assistant":
            # Only replay opaque reasoning returned by Responses. The existing Iter
            # history cleanup/KEEP_REASONING_IN_EPISODE settings still apply.
            for detail in message.get("reasoning_details") or []:
                if isinstance(detail, dict) and detail.get("type") == "reasoning" and detail.get("encrypted_content"):
                    items.append({"type": "reasoning", "summary": detail.get("summary", []),
                                  "encrypted_content": detail["encrypted_content"]})
            if content:
                items.append({"type": "message", "role": role, "content": content})
            for call in message.get("tool_calls") or []:
                fn = call["function"]
                items.append({"type": "function_call", "namespace": NAMESPACE, "call_id": call["id"],
                              "name": fn["name"], "arguments": fn["arguments"]})
        else:
            raise ChatGPTError(f"Unsupported ChatGPT message role {role!r}.")
    return items


def _tools(tools):
    functions = []
    for tool in tools:
        if tool.get("type") != "function":
            raise ChatGPTError("Iter's ChatGPT provider supports function tools only.")
        functions.append({**tool["function"], "type": "function"})
    if not functions:
        return []
    return [{"type": "namespace", "name": NAMESPACE, "description": "Iter's local tools.", "tools": functions}]


def _completion(response, items):
    calls, text, refusals, reasoning = [], [], [], []
    for item in items:
        if item.get("status", "completed") != "completed":
            raise RetryableChatGPTError("ChatGPT returned an unfinished output item.")
        if item["type"] == "function_call":
            if item.get("namespace") not in (None, NAMESPACE):
                raise RetryableChatGPTError("ChatGPT returned a tool from an unknown namespace.")
            calls.append({"type": "function", "id": item["call_id"],
                          "function": {"name": item["name"], "arguments": item["arguments"]}})
        elif item["type"] == "message":
            for part in item["content"]:
                if part["type"] == "output_text":
                    text.append(part["text"])
                elif part["type"] == "refusal":
                    refusals.append(part["refusal"])
        elif item["type"] == "reasoning" and item.get("encrypted_content"):
            reasoning.append({"type": "reasoning", "summary": item.get("summary", []),
                              "encrypted_content": item["encrypted_content"]})

    message = {"role": "assistant", "content": "".join(text) or None, "tool_calls": calls or None}
    if refusals:
        message["refusal"] = "".join(refusals)
    if reasoning:
        message["reasoning_details"] = reasoning
    usage = response.get("usage")
    if usage:
        usage = {
            "prompt_tokens": usage["input_tokens"], "completion_tokens": usage["output_tokens"],
            "total_tokens": usage["input_tokens"] + usage["output_tokens"],
            "prompt_tokens_details": {"cached_tokens": (usage.get("input_tokens_details") or {}).get("cached_tokens", 0)},
            "completion_tokens_details": {"reasoning_tokens": (usage.get("output_tokens_details") or {}).get("reasoning_tokens", 0)},
        }
    return ChatCompletion(id=response["id"], created=int(response.get("created_at") or time.time()),
                          model=response["model"], object="chat.completion", usage=usage,
                          choices=[{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}])


def _identifier(value):
    return value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_.\[\]-]{1,128}", value) else None


def _failure(error, status=None, request_id=None):
    # Some admission errors contain free-form text instead of an API error object.
    # Report only structured identifiers, never response bodies or request headers.
    details = [f"HTTP {status}"] if status else []
    if not isinstance(error, dict):
        error = {}
    code = error.get("code") or error.get("type")
    for value in (code, error.get("param"), request_id):
        if _identifier(value):
            details.append(value)
    reason = ", ".join(details) or "unknown error"
    if code in (USAGE_LIMIT, "insufficient_quota"):
        hint = f"Check your ChatGPT usage at {USAGE}."
    elif status in (401, 403) or code in ("invalid_api_key", "insufficient_permissions"):
        hint = "Check your account and ChatGPT plan permissions."
    elif status in (400, 422) or code in INVALID_REQUEST_CODES:
        hint = "Check the selected model, reasoning effort and tools."
    else:
        return RetryableChatGPTError(f"ChatGPT request failed ({reason}).")
    return ChatGPTError(f"ChatGPT request failed ({reason}). {hint}")


def _retry_after(value):
    """Retry-After may specify seconds or an HTTP date."""
    if not value:
        return 0
    if re.fullmatch(r"[0-9]{1,9}", value):
        return int(value)
    try:
        return parsedate_to_datetime(value).timestamp() - time.time()
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def _read_stream(stream):
    # Some streams provide the items only in output_item.done. Execute nothing
    # until the server confirms completion of the entire response.
    done = {}
    request_id = _identifier(stream.response.headers.get("x-request-id")) or "unknown"
    last_event = "none"
    try:
        for event in stream:
            last_event = _identifier(event.type) or "unknown"
            if event.type == "response.output_item.done":
                done[event.output_index] = event.item.model_dump(exclude_none=True)
            elif event.type == "response.completed":
                response = event.response.model_dump(exclude_none=True)
                if response.get("status", "completed") != "completed" or response.get("error"):
                    raise _failure(response.get("error"))
                items = response.get("output") or [done[i] for i in sorted(done)]
                return _completion(response, items)
            elif event.type in ("response.failed", "response.incomplete"):
                raise _failure(event.response.model_dump(exclude_none=True).get("error"))
            elif event.type == "error":
                raise _failure(event.model_dump())
        raise RetryableChatGPTError("ChatGPT stream ended before response.completed.")
    except ChatGPTError as exc:
        failure = exc
    except openai.APIError as exc:
        # The SDK raises directly for some error events instead of yielding them.
        failure = _failure(exc.body)
    except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, IndexError) as exc:
        failure = RetryableChatGPTError(f"Invalid or interrupted ChatGPT stream ({type(exc).__name__}).")
    raise type(failure)(f"{failure} Request ID: {request_id}, last event: {last_event}.") from None


class ChatGPT:
    def __init__(self, account, session_id, timeout=600, effort=None, *, http_client=None):
        self.account = account
        self.session_id = session_id
        self.effort = effort
        # Validate the profile now. Network refresh belongs inside the request retry loop.
        self.client = openai.OpenAI(api_key=account.access_token(refresh=False), base_url=RESOURCE, timeout=timeout,
                                    max_retries=0, http_client=http_client or httpx.Client(follow_redirects=False))
        self.client.organization = self.client.project = None

    def _request(self, send, *, max_attempts=None):
        started = time.monotonic()
        attempt, delay = 0, 1
        rejected = None
        while True:
            attempt += 1
            exhausted = max_attempts is not None and attempt >= max_attempts
            retry_after = 0
            try:
                token = self.account.access_token(rejected=rejected)
                return send({"Authorization": f"Bearer {token}", "session_id": self.session_id})
            except RetryableChatGPTError as exc:
                failure = exc
            except openai.APIStatusError as exc:
                if exc.status_code == 401 and rejected is None and not exhausted:
                    rejected = token
                    continue
                failure = _failure(exc.body, exc.status_code, exc.request_id)
                retry_after = _retry_after(exc.response.headers.get("retry-after"))
            except openai.APIConnectionError:
                failure = RetryableChatGPTError("Cannot reach the ChatGPT inference service.")
            except openai.APIError as exc:
                failure = _failure(exc.body)
            except httpx.HTTPError as exc:
                failure = RetryableChatGPTError(f"ChatGPT transport error ({type(exc).__name__}).")

            if exhausted or not isinstance(failure, RetryableChatGPTError):
                raise failure from None
            wait = max(delay, retry_after)
            message = (f"Attempt {attempt} failed after {time.monotonic() - started:.0f}s total. "
                       f"Retrying in {wait:g}s. {failure}")
            if tui.terminal_ui_active():
                tui.retry(message)
            else:
                print("RETRY", message, file=sys.stderr, flush=True)
            time.sleep(wait)
            delay = min(15, delay * 2)

    def models(self):
        catalog = self._request(lambda headers: self.client.get("/models", cast_to=object, options={"headers": headers}),
                                max_attempts=3)
        if not isinstance(catalog, dict) or not isinstance(catalog.get("models"), list):
            raise ChatGPTError("Invalid ChatGPT model catalog.")
        return [m["slug"] for m in catalog["models"] if isinstance(m, dict)
                and m.get("visibility") == "list" and isinstance(m.get("slug"), str)]

    def complete(self, model, backup_model, *, messages, tools, tool_choice):
        body = dict(input=_history(messages), tools=_tools(tools), tool_choice=tool_choice,
                    store=False, stream=True, include=["reasoning.encrypted_content"],
                    prompt_cache_key=self.session_id)
        if self.effort:
            body["reasoning"] = {"effort": self.effort}

        def request(selected):
            def send(headers):
                with self.client.responses.create(model=selected, extra_headers=headers, **body) as stream:
                    return _read_stream(stream)
            return self._request(send)

        response = request(model)
        if backup_model and backup_model != model and utils.is_refusal(response):
            return request(backup_model), backup_model
        return response, model
