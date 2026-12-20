import os

# --------------------------------------------------------------------
# LLM configuration, routing and refusal fallback:
# Always tries the primary model first. If no usable message is returned
# (refusal, empty message, content filter, or API error), the same request
# is retried once with LLM_BACKUP_MODEL (if set).
# --------------------------------------------------------------------
BASE_URL = os.getenv("BASE_URL", "https://openrouter.ai/api/v1")
API_KEY = os.getenv("AI_API_KEY", "dummy")
LLM_TIMEOUT = float(os.getenv("LLM_TIMEOUT", "500"))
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

def chat_completion(client, model=None, backup_model=None, **kwargs):
    """Returns (response, used_model). Primary first, backup if no message returned."""
    model = MODEL if model is None else model
    backup_model = BACKUP_MODEL if backup_model is None else backup_model
    kwargs.setdefault("max_tokens", MAX_TOKENS)
    kwargs.setdefault("tool_choice", TOOL_CHOICE)
    kwargs.setdefault("extra_body", {"enable_thinking": True})
    use_backup = bool(backup_model) and backup_model != model
    try:
        response = client.chat.completions.create(model=model, **_with_provider(kwargs, PROVIDER))
        if not use_backup or not is_refusal(response):
            return response, model
    except Exception as error:
        if not use_backup:
            raise
        try:
            return client.chat.completions.create(model=backup_model, **_with_provider(kwargs, BACKUP_PROVIDER)), backup_model
        except Exception:
            raise error
    return client.chat.completions.create(model=backup_model, **_with_provider(kwargs, BACKUP_PROVIDER)), backup_model
