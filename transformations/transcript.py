"""
Transcript - persists all textual communication messages (user + assistant send)
to a file. Excludes control messages injected by iter.py: a user message counts
only if it was received through a channel, a send only if it was delivered.
State = string keys of current context window messages only (like history.py).
The file is kept to its last MAX_LINES lines, one line per message.
"""
import os, json, time
from pathlib import Path

def _exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


MAX_LINES = int(os.getenv("TRANSCRIPT_LOG_NUM_LINES", "10"))
DESCRIPTION = "Maintains transcript of textual communication messages only (last " + str(MAX_LINES) + ", shown by append_last_transcript_lines)."
ROOT = Path(__file__).resolve().parent.parent
LOG_PATH = str(ROOT / "transcript.txt")
STATE_PATH = str(ROOT / ".transcript_state")

CONTROL_PATTERNS = [
    "[NO ADDITIONAL",
    "[TASK COMPLETED",
    "[NO NEW USER",
    "[TOOL LIMIT",
    "[MEMORY FOLDER",
    "[OUTPUT TOKEN",
    "[YOUR PREVIOUS",
    "[NOT DELIVERED",
    "[ALARM]",
]

def _is_control(content):
    return any(p in content for p in CONTROL_PATTERNS)

def _is_received(content):
    """Channel input looks like 'Step YYYY-MM-DD HH:MM:SS: [channel] ...'."""
    channels = {p.stem for p in (ROOT / "channels").glob("*.py") if not p.name.startswith("_")} | {"terminal"}
    body = content[26:] if content.startswith("Step ") and content[24:26] == ": " else content
    return any(body.startswith("[" + c + "] ") for c in channels)

def _timestamp():
    current = time.localtime()
    return "%04d-%02d-%02d %02d:%02d:%02d" % (
        current[0], current[1], current[2], current[3], current[4], current[5]
    )

def _step_timestamp(content):
    if isinstance(content, str) and content.startswith("Step ") and len(content) >= 24:
        return content[5:24]
    return None

def _one_line(text):
    return " ".join(str(text).splitlines())

def transform(messages, tools):
    try:
        prev_keys = set()
        if _exists(STATE_PATH):
            with open(STATE_PATH) as f:
                prev_keys = set(l.strip() for l in f if l.strip())

        current_keys = set()
        lines_to_write = []

        tool_times, tool_results = {}, {}
        for msg in messages:
            if isinstance(msg, dict) and msg.get("role") == "tool":
                timestamp = _step_timestamp(msg.get("content", ""))
                if tool_id := msg.get("tool_call_id"):
                    if timestamp:
                        tool_times[tool_id] = timestamp
                    tool_results[tool_id] = str(msg.get("content", ""))

        for msg in messages:
            if not isinstance(msg, dict):
                continue
            role = msg.get("role", "unknown")
            content = msg.get("content", "")

            if role == "user" and isinstance(content, str) and content.strip():
                if _is_control(content) or not _is_received(content):
                    continue
                key = "u:" + _one_line(content)
                current_keys.add(key)
                if key not in prev_keys:
                    timestamp = _step_timestamp(content) or _timestamp()
                    body = content[26:] if _step_timestamp(content) else content
                    lines_to_write.append("[" + timestamp + "][user] " + _one_line(body))

            elif role == "assistant":
                for tc in (msg.get("tool_calls", []) if isinstance(msg, dict) else []):
                    if isinstance(tc, dict):
                        fn = tc.get("function", {})
                        if fn.get("name") == "send":
                            try:
                                if not tool_results.get(tc.get("id"), "").endswith("SUCCESS"):
                                    continue  # not (yet) delivered, e.g. unknown channel
                                args = json.loads(fn.get("arguments", "{}"))
                                timestamp = tool_times.get(tc.get("id")) or _timestamp()
                                line = "[" + timestamp + "][send -> " + str(args.get('channel', '')) + "] " + _one_line(args.get('content', ''))
                                key = "s:" + str(tc.get("id", line))
                                current_keys.add(key)
                                if key not in prev_keys:
                                    lines_to_write.append(line)
                            except:
                                pass

        if lines_to_write:
            lines = []
            if _exists(LOG_PATH):
                with open(LOG_PATH) as f:
                    lines = f.read().splitlines()
            with open(LOG_PATH, "w") as f:
                for line in (lines + lines_to_write)[-MAX_LINES:]:
                    f.write(line + "\n")

        with open(STATE_PATH, "w") as f:
            for key in current_keys:
                f.write(key + "\n")

    except Exception:
        pass
    return messages, tools
