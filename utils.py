import os
import time

# --------------------------------------------------------------------
# LLM configuration, routing and refusal fallback:
# Always tries the primary model first. If no usable message is returned
# (refusal, empty message, content filter, or API error), the same request
# is retried once with LLM_BACKUP_MODEL (if set).
# --------------------------------------------------------------------
BASE_URL = os.getenv("BASE_URL", "https://openrouter.ai/api/v1")
API_KEY = os.getenv("AI_API_KEY", "dummy")
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "500"))
LLM_STALL_TIMEOUT = float(os.getenv("LLM_STALL_TIMEOUT", "120"))  # responses are streamed: abort when no new chunk arrives for this long
MODEL = os.getenv("LLM_MODEL", "qwen/qwen4-35b-a3b")
BACKUP_MODEL = os.getenv("LLM_BACKUP_MODEL", "")
PROVIDER = os.getenv("LLM_PROVIDER", "auto").strip()
BACKUP_PROVIDER = os.getenv("LLM_BACKUP_PROVIDER", "auto").strip()
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "20000"))
TOOL_CHOICE = os.getenv("TOOL_CHOICE", "required")

def create_client(session_id):
    import openai  # imported here, not at module level: the per-call tool/channel/transformation workers never need it
    return openai.OpenAI(
        api_key=API_KEY, base_url=BASE_URL, timeout=LLM_TIMEOUT, max_retries=0,
        default_headers={"X-APC-Tenant": "iter", "x-session-id": session_id},
    )

def is_refusal(response):
    """True if the response did not return a usable LLM message."""
    try:
        choice = response.choices[0]
        message = choice.message
    except (AttributeError, IndexError, TypeError):
        return True
    if message is None:
        return True
    if str(getattr(choice, "finish_reason", "") or "").lower() in ("refusal", "content_filter"):
        return True
    if getattr(message, "refusal", None):
        return True
    return not (getattr(message, "content", None) or getattr(message, "tool_calls", None))

def _with_provider(kwargs, provider):
    if provider in ("", "auto"):
        return kwargs
    extra_body = dict(kwargs.get("extra_body") or {})
    extra_body["provider"] = {"only": [provider], "allow_fallbacks": False}
    return dict(kwargs, extra_body=extra_body)

def _merge_item(item, delta, concatenated):
    """Merges one streamed list entry (tool call or reasoning detail) into the accumulated one."""
    for key, value in delta.items():
        if value is None or key == "index":
            continue
        if isinstance(value, dict):
            _merge_item(item.setdefault(key, {}), value, concatenated)
        elif key in concatenated and isinstance(value, str):
            item[key] = item.get(key, "") + value
        else:
            item[key] = value

def _stream_completion(client, **kwargs):
    """Streams the completion and returns it assembled as one ChatCompletion.
    Streaming lets a stalled request (no new chunk for LLM_STALL_TIMEOUT seconds) be aborted early,
    while a long generation that keeps producing tokens is never cut off."""
    import threading
    from openai.types.chat import ChatCompletion
    stream = client.chat.completions.create(stream=True, stream_options={"include_usage": True}, **kwargs)
    last_chunk, stalled, done = [time.monotonic()], threading.Event(), threading.Event()
    def watchdog():
        while not done.wait(1):
            if time.monotonic() - last_chunk[0] > LLM_STALL_TIMEOUT:
                stalled.set()
                stream.close()  # makes the blocked chunk read in the main thread fail
                return
    threading.Thread(target=watchdog, daemon=True).start()
    message, tool_calls, reasoning_details = {"role": "assistant"}, {}, {}
    completion = {"id": "", "object": "chat.completion", "created": 0, "model": kwargs.get("model", ""), "usage": None}
    finish_reason = None
    try:
        for chunk in stream:
            last_chunk[0] = time.monotonic()
            completion.update(id=chunk.id or completion["id"], created=chunk.created or completion["created"], model=chunk.model or completion["model"])
            if chunk.usage is not None:
                completion["usage"] = chunk.usage.model_dump()
            for choice in chunk.choices or []:
                finish_reason = choice.finish_reason or finish_reason
                delta = (choice.delta.model_dump() if choice.delta is not None else {})
                for key in ("content", "reasoning", "reasoning_content", "refusal"):
                    if isinstance(delta.get(key), str):
                        message[key] = message.get(key, "") + delta[key]
                for call in delta.get("tool_calls") or []:
                    _merge_item(tool_calls.setdefault(call.get("index") or 0, {}), call, ("arguments",))
                for detail in delta.get("reasoning_details") or []:
                    _merge_item(reasoning_details.setdefault(detail.get("index") or 0, {}), detail, ("text", "summary", "data"))
    except Exception:
        if not stalled.is_set():
            raise
    finally:
        done.set()
        stream.close()
    if stalled.is_set():
        raise TimeoutError(f"LLM stream stalled: no new chunk for {LLM_STALL_TIMEOUT:.0f}s")
    if tool_calls:
        message["tool_calls"] = [dict(call, type=call.get("type", "function"), function=dict({"name": "", "arguments": ""}, **call.get("function", {}))) for _, call in sorted(tool_calls.items())]
    if reasoning_details:
        message["reasoning_details"] = [detail for _, detail in sorted(reasoning_details.items())]
    completion["choices"] = [{"index": 0, "message": message, "finish_reason": finish_reason or "stop"}]
    return ChatCompletion.construct(**completion)

def chat_completion(client, model=None, backup_model=None, **kwargs):
    """Returns (response, used_model). Primary first, backup if no message returned."""
    model = MODEL if model is None else model
    backup_model = BACKUP_MODEL if backup_model is None else backup_model
    kwargs.setdefault("max_tokens", MAX_TOKENS)
    kwargs.setdefault("tool_choice", TOOL_CHOICE)
    kwargs.setdefault("extra_body", {"enable_thinking": True})
    use_backup = bool(backup_model) and backup_model != model
    try:
        response = _stream_completion(client, model=model, **_with_provider(kwargs, PROVIDER))
        if not use_backup or not is_refusal(response):
            return response, model
    except Exception as error:
        if not use_backup:
            raise
        try:
            return _stream_completion(client, model=backup_model, **_with_provider(kwargs, BACKUP_PROVIDER)), backup_model
        except Exception:
            raise error
    return _stream_completion(client, model=backup_model, **_with_provider(kwargs, BACKUP_PROVIDER)), backup_model
