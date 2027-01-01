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
LLM_ENDPOINT_TIMEOUT = float(os.getenv("LLM_ENDPOINT_TIMEOUT", "5"))
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "500"))
LLM_FIRST_TOKEN_TIMEOUT = float(os.getenv("LLM_FIRST_TOKEN_TIMEOUT", "30"))  # responses are streamed: abort when the first token takes longer
LLM_STALL_TIMEOUT = float(os.getenv("LLM_STALL_TIMEOUT", "10"))  # and when, after the first token, no new chunk arrives for this long
MODEL = os.getenv("LLM_MODEL", "qwen/qwen4-35b-a3b")
BACKUP_MODEL = os.getenv("LLM_BACKUP_MODEL", "")
PROVIDER = os.getenv("LLM_PROVIDER", "auto").strip()
BACKUP_PROVIDER = os.getenv("LLM_BACKUP_PROVIDER", "auto").strip()
MAX_TOKENS = int(os.getenv("MAX_TOKENS", "20000"))
TOOL_CHOICE = os.getenv("TOOL_CHOICE", "required")
BACKUP_TOOL_CHOICE = os.getenv("LLM_BACKUP_TOOL_CHOICE", TOOL_CHOICE)
OPENROUTER = "openrouter.ai" in BASE_URL  # own endpoint: user configures tool_choice, no automatic switch
TOOL_CHOICE_BY_MODEL = {}  # model -> "required"/"auto" from the OpenRouter endpoints spec, read once per model per run (failed reads are not stored)
REQUIRED_PROVIDERS_BY_MODEL = {}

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

def _request_kwargs(client, kwargs, provider, model, choice):
    if "tool_choice" not in kwargs:
        kwargs = dict(kwargs, tool_choice=_tool_choice(client, model, provider, choice))
    extra_body = dict(kwargs.get("extra_body") or {})
    if provider not in ("", "auto"):
        extra_body["provider"] = {"only": [provider], "allow_fallbacks": False}
    elif OPENROUTER and kwargs.get("tool_choice") == "required":
        extra_body["provider"] = {"require_parameters": True}
        providers = REQUIRED_PROVIDERS_BY_MODEL.get(model)
        if providers:
            extra_body["provider"]["only"] = providers
    else:
        return kwargs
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
    Streaming lets a stalled request be aborted early (no first token within LLM_FIRST_TOKEN_TIMEOUT seconds,
    or no new chunk for LLM_STALL_TIMEOUT seconds after that), while a long generation that keeps producing
    tokens is never cut off."""
    import threading, httpx
    from openai.types.chat import ChatCompletion
    started_at = time.monotonic()
    # the read timeout bounds the wait for the response headers; the watchdog below handles the stream itself
    stream = client.chat.completions.create(stream=True, stream_options={"include_usage": True},
                                            timeout=httpx.Timeout(LLM_TIMEOUT, read=LLM_FIRST_TOKEN_TIMEOUT), **kwargs)
    first_token_delay, last_chunk_at, stalled, done = [None], [started_at], [None], threading.Event()
    def watchdog():
        while not done.wait(0.5):
            if first_token_delay[0] is None and time.monotonic() - started_at > LLM_FIRST_TOKEN_TIMEOUT:
                stalled[0] = f"no first token within {LLM_FIRST_TOKEN_TIMEOUT:.0f}s"
            elif first_token_delay[0] is not None and time.monotonic() - last_chunk_at[0] > LLM_STALL_TIMEOUT:
                stalled[0] = f"no new chunk for {LLM_STALL_TIMEOUT:.0f}s"
            if stalled[0]:
                stream.close()  # makes the blocked chunk read in the main thread fail
                return
    threading.Thread(target=watchdog, daemon=True).start()
    message, tool_calls, reasoning_details = {"role": "assistant"}, {}, {}
    completion = {"id": "", "object": "chat.completion", "created": 0, "model": kwargs.get("model", ""), "usage": None}
    finish_reason = None
    try:
        for chunk in stream:
            last_chunk_at[0] = time.monotonic()
            completion.update(id=chunk.id or completion["id"], created=chunk.created or completion["created"], model=chunk.model or completion["model"])
            if chunk.usage is not None:
                completion["usage"] = chunk.usage.model_dump()
            for choice in chunk.choices or []:
                finish_reason = choice.finish_reason or finish_reason
                delta = (choice.delta.model_dump() if choice.delta is not None else {})
                if first_token_delay[0] is None and any(delta.get(key) for key in ("content", "reasoning", "reasoning_content", "refusal", "tool_calls", "reasoning_details")):
                    first_token_delay[0] = last_chunk_at[0] - started_at  # role-only/empty chunks do not count as a token
                for key in ("content", "reasoning", "reasoning_content", "refusal"):
                    if isinstance(delta.get(key), str):
                        message[key] = message.get(key, "") + delta[key]
                for call in delta.get("tool_calls") or []:
                    _merge_item(tool_calls.setdefault(call.get("index") or 0, {}), call, ("arguments",))
                for detail in delta.get("reasoning_details") or []:
                    _merge_item(reasoning_details.setdefault(detail.get("index") or 0, {}), detail, ("text", "summary", "data"))
    except Exception:
        if not stalled[0]:
            raise
    finally:
        done.set()
        stream.close()
    if stalled[0]:
        raise TimeoutError("LLM stream stalled: " + stalled[0])
    if tool_calls:
        message["tool_calls"] = [dict(call, type=call.get("type", "function"), function=dict({"name": "", "arguments": ""}, **call.get("function", {}))) for _, call in sorted(tool_calls.items())]
    if reasoning_details:
        message["reasoning_details"] = [detail for _, detail in sorted(reasoning_details.items())]
    if finish_reason is None or finish_reason == "error":
        raise RuntimeError(f"LLM stream ended without a valid finish_reason ({finish_reason})")
    completion["choices"] = [{"index": 0, "message": message, "finish_reason": finish_reason}]
    completion["first_token_seconds"] = first_token_delay[0]
    return ChatCompletion.construct(**completion)

def _tool_choice(client, model, provider, choice):
    """OpenRouter + provider auto + configured choice required: read the model's endpoints once per run (main: first call, backup: first use).
       required with routing restricted to compatible endpoints if available. Use auto only on explicit rejection by all endpoints.
       Spec not readable (unknown model, network): keep the configured choice for this call, nothing stored, read again on the next call."""
    if not OPENROUTER or provider not in ("", "auto") or choice != "required":
        return choice
    if model not in TOOL_CHOICE_BY_MODEL:
        try:
            endpoints = client.get(f"/models/{model}/endpoints", cast_to=object, timeout=LLM_ENDPOINT_TIMEOUT)["data"]["endpoints"]
            providers = set()
            unknown = not endpoints
            for endpoint in endpoints:
                required = (endpoint.get("supports_tool_choice") or {}).get("required")
                if required is False:
                    continue
                tag = endpoint.get("tag")
                if required is True and tag and "tool_choice" in (endpoint.get("supported_parameters") or []):
                    providers.add(tag)
                else:
                    unknown = True
            if not providers and unknown:
                return choice  # incomplete metadata, retry discovery next time
            REQUIRED_PROVIDERS_BY_MODEL[model] = sorted(providers)
            TOOL_CHOICE_BY_MODEL[model] = "required" if providers else "auto"
        except Exception:
            return choice  # spec not readable (unknown model, network): TOOL_CHOICE this call, re-check next call
    return TOOL_CHOICE_BY_MODEL[model]

def chat_completion(client, model=None, backup_model=None, **kwargs):
    """Returns (response, used_model). Primary first, backup if no message returned."""
    model = MODEL if model is None else model
    backup_model = BACKUP_MODEL if backup_model is None else backup_model
    kwargs.setdefault("max_tokens", MAX_TOKENS)
    kwargs.setdefault("extra_body", {"enable_thinking": True})
    use_backup = bool(backup_model) and backup_model != model
    error = None
    try:
        main_kwargs = _request_kwargs(client, kwargs, PROVIDER, model, TOOL_CHOICE)
        response = _stream_completion(client, model=model, **main_kwargs)
        if not use_backup or not is_refusal(response):
            return response, model
    except Exception as main_error:
        if not use_backup:
            raise
        error = main_error
    try:
        backup_kwargs = _request_kwargs(client, kwargs, BACKUP_PROVIDER, backup_model, BACKUP_TOOL_CHOICE)
        return _stream_completion(client, model=backup_model, **backup_kwargs), backup_model
    except Exception as backup_error:
        raise error or backup_error  # main crashed: main's error; main returned no usable message: backup's error
