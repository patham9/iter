import sys
if not getattr(sys.flags, "safe_path", False):
    sys.path.append(sys.path.pop(0))
import datetime
import inspect
import json
import os
import time
import importlib.util
import signal
import subprocess
import tempfile
import uuid
import re
import tui
import utils
from pathlib import Path

# --------------------------------------------------------------------
# 0. Configuration:
# --------------------------------------------------------------------
MAX_MEMORY_CHARS = int(os.getenv("MAX_MEMORY_CHARS", "3000"))
KEEP_REASONING_IN_EPISODE = os.getenv("KEEP_REASONING_IN_EPISODE", "True") == "True"
PRINT_CALLS = os.getenv("PRINT_CALLS", "False") == "True"
MAX_TOOL_CALLS = int(os.getenv("MAX_TOOL_CALLS", "10"))
MAX_TOOL_OUTPUT_CHARS = int(os.getenv("MAX_TOOL_OUTPUT_CHARS", "100000"))
MAX_EXPERIENCE_CHARS = int(os.getenv("MAX_EXPERIENCE_CHARS", "1000000"))
MAX_EXPERIENCE_SIZE = int(os.getenv("MAX_EXPERIENCE_SIZE", "100"))
RETAIN_EXPERIENCE_SIZE = int(os.getenv("RETAIN_EXPERIENCE_SIZE", "30"))
MAX_FAST_STEPS = int(os.getenv("MAX_FAST_STEPS", "20"))
SLOW_STEP_DELAY = int(os.getenv("SLOW_STEP_DELAY", "1"))
ERROR_RECOVERY_TIME = float(os.getenv("ERROR_RECOVERY_TIME", "1"))
RETURN_VALUE_PRESERVE = int(os.getenv("RETURN_VALUE_PRESERVE", str(MAX_TOOL_OUTPUT_CHARS + 100)))  # + room for the "Step ...: " prefix and " [TRUNCATED]": nothing gets cut
RETURN_VALUE_PRESERVE_MESSAGES = int(os.getenv("RETURN_VALUE_PRESERVE_MESSAGES", "10"))
MAX_EXPERIENCE_IMAGE_BYTES = int(os.getenv("MAX_EXPERIENCE_IMAGE_BYTES", "50000000"))
IMAGE_PRESERVE_MESSAGES = int(os.getenv("IMAGE_PRESERVE_MESSAGES", "10"))
DEFAULT_DELAY = float(os.getenv("DEFAULT_DELAY", "0"))
INIT_WAIT = float(os.getenv("INIT_WAIT", "10"))
MAX_TOOLS = int(os.getenv("MAX_TOOLS", "30"))
MAX_CONTEXT_TRANSFORMATIONS = int(os.getenv("MAX_CONTEXT_TRANSFORMATIONS", "30"))
MAX_TOOL_DESCRIPTION_CHARS = int(os.getenv("MAX_TOOL_DESCRIPTION_CHARS", "500"))
DYNAMIC_TIMEOUT = float(os.getenv("DYNAMIC_TIMEOUT", "185"))

# --------------------------------------------------------------------
# 1. Dynamic execution:
# --------------------------------------------------------------------
def dynamic_worker():
    path = Path(sys.argv[2])
    function = sys.argv[3]
    result_path = Path(sys.argv[4])
    payload_path = Path(sys.argv[5])
    try:
        payload = json.loads(payload_path.read_text())
        spec = importlib.util.spec_from_file_location("_dynamic_" + path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        if function == "__description__":
            result = str(module.DESCRIPTION)
        elif function == "__tool_metadata__":
            parameters = inspect.signature(module.run).parameters.values()
            description = str(module.DESCRIPTION)
            if len(description) > MAX_TOOL_DESCRIPTION_CHARS:
                description = description[:MAX_TOOL_DESCRIPTION_CHARS] + " [DESCRIPTION TRUNCATED]"
            result = {"description": description, "parameters": [parameter.name for parameter in parameters if parameter.kind not in (parameter.VAR_POSITIONAL, parameter.VAR_KEYWORD)]}
        else:
            callback = getattr(module, function)
            kwargs = payload.get("kwargs", {})
            if function == "receive" and "experience" not in inspect.signature(callback).parameters:
                kwargs.pop("experience", None)
            result = callback(*payload.get("args", []), **kwargs)
            if function != "transform" and result is not None and not (function == "receive" and isinstance(result, dict)):
                result = str(result)
        output = {"ok": True, "result": result}
    except BaseException as error:
        output = {"ok": False, "error": f"{type(error).__name__}: {error}"}
    try:
        result_path.write_text(json.dumps(output, ensure_ascii=False))
    except BaseException as error:
        result_path.write_text(json.dumps({"ok": False, "error": f"Result serialization failed: {type(error).__name__}: {error}"}, ensure_ascii=False))

def invoke_dynamic(path, function, /, *args, **kwargs):
    result_fd, result_file = tempfile.mkstemp(prefix="iter-result-", suffix=".json")
    payload_fd, payload_file = tempfile.mkstemp(prefix="iter-payload-", suffix=".json")
    try:
        os.close(result_fd)
        os.close(payload_fd)
        Path(payload_file).write_text(json.dumps({"args": args, "kwargs": kwargs}, ensure_ascii=False))
        inherit_stdin = Path(path).stem == "terminal" and function == "receive"
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--invoke", str(Path(path).resolve()), function, result_file, payload_file],
            stdin=None if inherit_stdin else subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=not inherit_stdin,
            close_fds=True
        )
        try:
            process.wait(timeout=DYNAMIC_TIMEOUT)
        except subprocess.TimeoutExpired:
            if inherit_stdin:
                process.kill()
            else:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            process.wait()
            return {"ok": False, "error": f"TIMEOUT after {DYNAMIC_TIMEOUT}s"}
        try:
            return json.loads(Path(result_file).read_text())
        except Exception:
            return {"ok": False, "error": f"Dynamic process exited with code {process.returncode} without a valid result"}
    finally:
        for file in (result_file, payload_file):
            try:
                os.unlink(file)
            except FileNotFoundError:
                pass

if len(sys.argv) > 1 and sys.argv[1] == "--invoke":
    dynamic_worker()
    sys.exit(0)

# --------------------------------------------------------------------
# 2. Runtime helpers:
# --------------------------------------------------------------------
def get_current_time():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def prefix_message(message, prefix):
    content = message.get("content")
    if message.get("role") != "user":
        raise ValueError("Channel message must have role 'user'")
    if isinstance(content, str):
        return {**message, "content": prefix + content}
    if not isinstance(content, list) or not content or any(
        not isinstance(part, dict) or not isinstance(part.get("type"), str)
        or (part["type"] == "text" and not isinstance(part.get("text"), str))
        for part in content
    ):
        raise ValueError("Channel message must contain text or a list of content parts")
    return {**message, "content": [{"type": "text", "text": prefix}] + content}

def message_text(message):
    content = message["content"]
    if isinstance(content, str):
        return content
    return "\n".join(part["text"] if part["type"] == "text" else "[" + part["type"] + "]" for part in content)

def receive(experience, channel_errors):
    events = []
    user_task = False
    # The fullscreen TUI owns stdin; collect its completed input lines.
    if tui.terminal_ui_active():
        while True:
            line = tui.poll_input()
            if not line:
                break
            events.append("[terminal] " + line)
            user_task = True
    paths = [path for path in sorted(Path("channels").glob("*.py")) if not path.name.startswith("_")]
    for path in paths:
        if tui.terminal_ui_active() and path.stem == "terminal":
            continue  # Avoid a competing stdin reader.
        try:
            result = invoke_dynamic(path, "receive", experience=experience)
            if not result["ok"]:
                raise RuntimeError(result["error"])
            event = result["result"]
            starts_task = True
            if isinstance(event, dict) and "message" in event:
                starts_task = event.get("user_task", True)
                if not isinstance(starts_task, bool):
                    raise ValueError("user_task must be a boolean")
                event = event["message"]
            if event is None or event == "":
                continue
            prefix = "[" + path.stem + "] "
            if isinstance(event, dict):
                events.append(prefix_message(event, prefix))
            elif isinstance(event, str):
                events.append(prefix + event)
            else:
                raise ValueError("Channel must return text or a user message")
            user_task = user_task or starts_task
        except Exception as error:
            channel_errors.append(f"[CHANNEL ERROR in {path}: {type(error).__name__}: {error}. Repair {path} if needed.]")
    if events and all(isinstance(event, str) for event in events):
        events = ["\n".join(events)]
    return ([{"role": "user", "content": event} if isinstance(event, str) else event
             for event in events], user_task)

def slow_wait_for_input(experience, channel_errors):
    tui.wait(SLOW_STEP_DELAY)
    events = []
    for second in range(SLOW_STEP_DELAY):
        time.sleep(1)
        received, user_task = receive(experience, channel_errors)
        events.extend(received)
        if received:  # wake on any event: user tasks and non-task channel results (e.g. a finished job)
            return events, user_task
    return events, False

def limit_images(experience):
    """Keep the newest images within both the message window and the encoded byte budget."""
    remaining = MAX_EXPERIENCE_IMAGE_BYTES
    for age, message in enumerate(reversed(experience)):
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for i in reversed(range(len(content))):
            part = content[i]
            if not isinstance(part, dict) or part.get("type") != "image_url":
                continue
            image = part.get("image_url")
            url = image.get("url") if isinstance(image, dict) else image
            if isinstance(url, str):
                remaining -= len(url) if url.isascii() else len(url.encode("utf-8"))
            if age >= IMAGE_PRESERVE_MESSAGES or remaining < 0:
                content[i] = {"type": "text", "text": "[IMAGE TRUNCATED]"}

def experience_chars(message):
    # Charge the same small placeholder before and after an image expires.
    content = message.get("content")
    if isinstance(content, list):
        message = {**message, "content": [
            {"type": "text", "text": "[IMAGE TRUNCATED]"}
            if isinstance(part, dict) and part.get("type") == "image_url" else part
            for part in content
        ]}
    return len(json.dumps(message, ensure_ascii=False))

def save_experience(experience):
    with open("experience.tmp", "w", encoding="utf-8") as file:
        json.dump(experience, file, ensure_ascii=False, indent=2)
    os.replace("experience.tmp", "experience.json")

def save_loop_state():
    with open("loop_state.tmp", "w", encoding="utf-8") as file:
        json.dump({"post_task_mode": post_task_mode, "autonomous_steps": autonomous_steps, "new_burst": new_burst, "pending_event_append": pending_event_append}, file, ensure_ascii=False)
    os.replace("loop_state.tmp", "loop_state.json")

# --------------------------------------------------------------------
# 3. Dynamic components:
# --------------------------------------------------------------------
def load_tools():
    inops = {}
    errors = []
    paths = [path for path in sorted(Path("tools").glob("*.py")) if not path.name.startswith("_")]
    for path in paths[:MAX_TOOLS]:
        try:
            result = invoke_dynamic(path, "__tool_metadata__")
            if not result["ok"]:
                raise RuntimeError(result["error"])
            metadata = result["result"]
            inops[path.stem] = (path, metadata["description"], metadata["parameters"])
        except Exception as error:
            errors.append(f"[TOOL ERROR in {path}: {type(error).__name__}: {error}. Repair {path} if needed.]")
    return inops, len(paths) - MAX_TOOLS, "\n".join(errors)

def native_tools(inops):
    tools = []
    for name, (path, description, parameters) in inops.items():
        tools.append({"type": "function", "function": {"name": name, "description": description, "parameters": {"type": "object", "properties": { parameter: { "type": "string" } for parameter in parameters }, "required": [parameter for parameter in parameters], "additionalProperties": False}}})
    return tools

def load_transformation_descriptions():
    paths = sorted(path for path in Path("transformations").glob("*.py") if not path.name.startswith("_"))
    active_paths = paths[:MAX_CONTEXT_TRANSFORMATIONS]
    entries = []
    for path in active_paths:
        result = invoke_dynamic(path, "__description__")
        if result["ok"]:
            entries.append(f"{path.stem}: {result['result']}")
        else:
            entries.append(f"{path.stem}: [DESCRIPTION MISSING]")
    return "\n".join(entries), active_paths, max(0, len(paths) - MAX_CONTEXT_TRANSFORMATIONS)

def load_channel_names():
    return "\n".join(path.stem for path in sorted(Path("channels").glob("*.py")) if not path.name.startswith("_"))

def apply_transformation(messages, tools, paths):
    errors = []
    for path in paths:
        try:
            result = invoke_dynamic(path, "transform", messages, tools)
            if not result["ok"]:
                raise RuntimeError(result["error"])
            messages, tools = result["result"]
        except Exception as error:
            errors.append(f"[RUNTIME ERROR in {path}: {type(error).__name__}: {error}. Repair {path} if needed.]")
    return messages, tools, "\n".join(errors)

def load_memory():
    memory_paths = [path for path in sorted(Path("memory").rglob("*")) if path.is_file() and not any(part.startswith("_") for part in path.relative_to("memory").parts)]
    memory_contents = [(path, path.read_text(encoding="utf-8", errors="replace").strip()) for path in memory_paths]
    memory_len = sum(len(content) for _, content in memory_contents)
    if memory_len <= MAX_MEMORY_CHARS:
        MARGIN = MAX_MEMORY_CHARS - memory_len
        MEMORY = f"[{MARGIN} CHARACTERS BELOW MAXIMUM]\n./memory/:\n"
        MEMORY += "\n\n".join(f"{path}:\n{content}" for path, content in memory_contents)
    else:
        MEMORY = "./memory/:\n" + "\n".join(str(path) for path in memory_paths)
    return MEMORY, memory_len - MAX_MEMORY_CHARS

# --------------------------------------------------------------------
# 4. Main loop
# --------------------------------------------------------------------
try:
    with open("experience.json", "r", encoding="utf-8") as file:
        experience = json.load(file)
except FileNotFoundError:
    experience = []
SESSION_ID = str(uuid.uuid4())
client = utils.create_client(SESSION_ID)
time.sleep(INIT_WAIT)
Path("memory").mkdir(exist_ok=True)
Path("transformations").mkdir(exist_ok=True)
channel_errors = []
post_task_mode, autonomous_steps, new_burst, pending_event_append = False, 0, True, ([], False)
try: # restore loop state saved alongside experience, so a restart continues where it left off
    with open("loop_state.json", "r", encoding="utf-8") as file:
        loop_state = json.load(file)
    post_task_mode, autonomous_steps, new_burst = loop_state["post_task_mode"], loop_state["autonomous_steps"], loop_state["new_burst"]
    pending_event_append = tuple(loop_state["pending_event_append"])
except FileNotFoundError:
    pass
cleanup_interval = MAX_EXPERIENCE_SIZE - RETAIN_EXPERIENCE_SIZE
cleanup_bucket = -1  # clean once after a restart; the loop then records the bucket from the loaded length
tui.header(utils.MODEL, SESSION_ID, len(experience)) # Starts Terminal UI
while True:
    current_bucket = len(experience) // cleanup_interval
    if current_bucket > cleanup_bucket:
        for i, old_message in enumerate(experience):
            if i < len(experience) - RETURN_VALUE_PRESERVE_MESSAGES:
                if old_message.get("role") == "tool" and len(old_message.get("content", "")) > RETURN_VALUE_PRESERVE:
                    old_message["content"] = old_message.get("content", "")[:RETURN_VALUE_PRESERVE] + " [TRUNCATED]"
                for key in ("reasoning", "reasoning_details", "reasoning_content"):
                    old_message.pop(key, None)
        cleanup_bucket = current_bucket
    if len(experience) >= MAX_EXPERIENCE_SIZE:
        experience = experience[-RETAIN_EXPERIENCE_SIZE:]
        cleanup_bucket = len(experience) // cleanup_interval
    limit_images(experience)
    sizes = [experience_chars(message) for message in experience]
    total, drop = sum(sizes), 0
    while total > MAX_EXPERIENCE_CHARS and drop < len(experience) - 1:  # kick out oldest messages beyond the character budget
        total, drop = total - sizes[drop], drop + 1
    experience = experience[drop:]
    while experience and experience[0].get("role") == "tool":
        experience = experience[1:]
    history_checkpoint = len(experience) #before user input
    try:
        time.sleep(DEFAULT_DELAY)
        event_append, user_task = pending_event_append
        if not user_task:
            received, user_task = receive(experience, channel_errors)
            event_append = event_append + received
        if event_append:
            tui.incoming("\n".join(message_text(event) for event in event_append))
            timestamp = "Step " + get_current_time() + ": "
            experience.extend(prefix_message(event, timestamp) for event in event_append)
            limit_images(experience)
            save_experience(experience)
            pending_event_append = ([], False)
            save_loop_state()
        if user_task:
            autonomous_steps, new_burst, post_task_mode = 0, False, False
            base_temporary_message = []
        elif new_burst:
            post_task_mode, new_burst = True, False
            tui.status("Autonomous task selection")
            base_temporary_message = [{"role": "user", "content": "Step " + get_current_time() + ": [TASK COMPLETED. DO NOT RE-SEND THE COMPLETED RESPONSE BUT SEND IN CASE YOU FORGOT. NOW QUERY FOR AND PICK A TASK BASED ON YOUR GOALS, PREFERABLY MEMORY CONSOLIDATION: FINDING EPISODES WHICH SUPPORT / CONTRADICT LTM ITEMS, LINKING EPISODES, PROMOTING USEFUL MEMORIES]"}]
        elif post_task_mode:
            base_temporary_message = [{"role": "user", "content": "Step " + get_current_time() + ": [NO NEW USER INPUT. CONTINUE AUTONOMOUS WORK. DO NOT REPEAT THE PREVIOUS RESPONSE. ONLY USE send FOR GENUINELY NEW INFORMATION OR WHEN USER INPUT IS NEEDED.]"}]
        else:
            base_temporary_message = [{"role": "user", "content": "Step " + get_current_time() + ": [NO ADDITIONAL USER INPUT. CONTINUE THE CURRENT USER TASK.]"}]
        history_checkpoint = len(experience) #as we want not to loose user input even when exception
        if channel_errors:
            error_message = "\n".join(dict.fromkeys(channel_errors))
            tui.error("CHANNEL !", error_message)
            base_temporary_message += [{"role": "user", "content": error_message}]
            channel_errors.clear()
        retry_message = None
        while True:
            temporary_message = list(base_temporary_message)
            if retry_message:
                temporary_message += retry_message
            INOPS, omitted_tools, tool_load_error = load_tools()
            if tool_load_error:
                tui.error("TOOL !", tool_load_error)
                temporary_message += [{"role": "user", "content": tool_load_error}]
            if omitted_tools > 0:
                tui.warning("WARN", f"{omitted_tools} tools excluded (MAX_TOOLS={MAX_TOOLS})")
                temporary_message += [{"role": "user", "content": f"[TOOL LIMIT REACHED: {omitted_tools} tools are currently omitted. Consolidate or remove tools if they are needed.]"}]
            TOOLS = native_tools(INOPS)
            TRANSFORMATIONS, active_transformations, omitted_transformations = load_transformation_descriptions()
            if omitted_transformations > 0:
                tui.warning("XFORM !", f"{omitted_transformations} transformations excluded (MAX_CONTEXT_TRANSFORMATIONS={MAX_CONTEXT_TRANSFORMATIONS})")
                temporary_message += [{"role": "user", "content": f"[CONTEXT TRANSFORMATION LIMIT REACHED: {omitted_transformations} transformations are omitted and will not execute. Consolidate or remove transformations if they are needed.]"}]
            MEMORY, diff = load_memory()
            if diff > 0:
                tui.warning("MEMORY !", f"Capacity exceeded by {diff} characters")
                temporary_message += [{"role": "user", "content": f"[MEMORY FOLDER TOTAL CHARACTER CAPACITY BY FILES NOT BEGINNING WITH _ EXCEEDED BY {diff} CHARS. FIX THIS FIRST.]"}]
            request_messages = [{"role": "system", "content": "prompt.txt:\n" + open("prompt.txt", encoding="utf-8", errors="replace").read().strip() + "\n\n./channels/:\n" + load_channel_names() + "\n\n./transformations/:\n" + TRANSFORMATIONS + "\n\n" + MEMORY}] + experience + temporary_message
            request_messages, request_tools, transformation_error = apply_transformation(request_messages, TOOLS, active_transformations)
            if transformation_error:
                tui.error("XFORM !", transformation_error)
                request_messages += [{"role": "user", "content": transformation_error}]
            tui.llm_start()
            started = time.monotonic()
            response, used_model = utils.chat_completion(client, messages=request_messages, tools=request_tools)
            if used_model != utils.MODEL:
                tui.warning("BACKUP !", f"{utils.MODEL} refused; used LLM_BACKUP_MODEL {used_model}")
            tui.llm_complete(time.monotonic() - started, response)
            message = response.choices[0].message
            if message.content:
                message.content += "\n[NOT DELIVERED TO ANY CHANNEL. IF THIS WAS INTENDED AS COMMUNICATION, USE send.]"
            if message.tool_calls:
                message.tool_calls = message.tool_calls[:MAX_TOOL_CALLS]
                break
            if response.choices[0].finish_reason == "length":
                tui.retry("Output token limit reached without a tool call")
                retry_message = [{"role": "user", "content": "[OUTPUT TOKEN LIMIT REACHED. CALL THE REQUIRED TOOL CONCISELY.]"}]
            else:
                tui.retry("No tool call returned; requesting one")
                retry_message = [{"role": "user", "content": f"[YOUR PREVIOUS RESPONSE CONTAINED NO TOOL CALL AND WAS NOT DELIVERED. CALL AT LEAST ONE TOOL NOW. IF YOU INTENDED THIS CONTENT AS COMMUNICATION, USE send: {message.content!r}]"}]
        experience += [{key: value for key, value in message.model_dump(exclude_none=True).items() if KEEP_REASONING_IN_EPISODE or key not in ("reasoning", "reasoning_details", "reasoning_content")}]
        for tool_call in message.tool_calls:
            tool_name = tool_call.function.name
            failed = False
            try:
                tool_arguments = json.loads(tool_call.function.arguments)
            except json.JSONDecodeError as error:
                tool_arguments = tool_call.function.arguments
                ret = f"Invalid tool arguments from model: {error}"
                failed = True
            else:
                try: #unless tool unknown/args formatting issue, we use the tool's INOPS function return value:
                    if tool_name not in INOPS:
                        ret = f"Unknown tool: {tool_name!r}"
                        failed = True
                    elif not isinstance(tool_arguments, dict):
                        ret = "Tool arguments must be a JSON object"
                        failed = True
                    else:
                        result = invoke_dynamic(INOPS[tool_name][0], "run", **tool_arguments)
                        failed = not result["ok"]
                        ret = result["result"] if result["ok"] else f"Tool execution failed: {result['error']}"
                except Exception as error:
                    ret = f"Tool execution failed: {type(error).__name__}: {error}"
                    failed = True
            ret = str(ret)
            if len(ret) > MAX_TOOL_OUTPUT_CHARS:
                ret = ret[:MAX_TOOL_OUTPUT_CHARS] + " [TRUNCATED]"
            experience += [{"role": "tool", "tool_call_id": tool_call.id, "content": "Step " + get_current_time() + ": " + ret}]
            tui.tool_call(tool_name, tool_arguments, ret, failed)
        history_checkpoint = len(experience) #tool calls succeeded, even on later exception we won't unroll them
        save_experience(experience)
        autonomous_steps = 0 if user_task else autonomous_steps + 1
        called_nop = any(call.function.name == "nop" for call in message.tool_calls)
        if called_nop:
            new_burst, autonomous_steps = True, 0
            pending_event_append = slow_wait_for_input(experience, channel_errors)
        elif autonomous_steps >= MAX_FAST_STEPS:
            autonomous_steps = 0
            pending_event_append = slow_wait_for_input(experience, channel_errors)
        save_loop_state()
    except KeyboardInterrupt:
        tui.stopped()
        break
    except Exception as error:
        tui.failure(f"{type(error).__name__}: {error}")
        experience = experience[:history_checkpoint]
        time.sleep(ERROR_RECOVERY_TIME)
