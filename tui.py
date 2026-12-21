"""Iter terminal console: persistent input + color-coded live events.

Linux/Unix interactive TTY: curses full-screen display with a fixed input bar,
scrollable output, and an asynchronous input queue. Works in screen/tmux/SSH.
The log supports mouse-wheel scrolling, a clickable/draggable in-pane scrollbar,
and PageUp/PageDown. Mouse support depends on terminal and multiplexer settings.
Everything sent to the LLM and all tool returns are controlled by iter.py;
this module is display/input only. No third-party packages required.

Non-TTY, TERM=dumb, or ITER_TUI=0: regular ANSI/text logging. The legacy
channels/terminal.py input path continues to work in that mode.

Environment: ITER_TUI=0, ITER_UI_WIDTH=144, ITER_LOG_LINES=1200,
ITER_INPUT_CHARS=1200, ITER_ARGS_CHARS=240, ITER_RESULT_CHARS=260,
ITER_SEND_CHARS=2000, ITER_PIN_FILE=.iter-ui-pin.json,
ITER_PIN_PANEL=1, ITER_PIN_WIDTH=40, NO_COLOR, FORCE_COLOR=1.
Pinned panel supports [fg=orange]text[/] (and [fg=#RRGGBB]), plus ANSI SGR
foreground/background colors (8/16/256/RGB), with safe curses mapping.
"""

import atexit
from collections import deque
import datetime
import json
import os
from pathlib import Path
import queue
import re
import shutil
import sys
import threading
import time
import unicodedata

try:
    import curses
except ImportError:
    curses = None

TERMINAL_INPUT_CHARS = int(os.getenv("ITER_INPUT_CHARS", "1200"))
TERMINAL_ARGS_CHARS = int(os.getenv("ITER_ARGS_CHARS", "240"))
TERMINAL_RESULT_CHARS = int(os.getenv("ITER_RESULT_CHARS", "260"))
TERMINAL_SEND_CHARS = int(os.getenv("ITER_SEND_CHARS", "2000"))
_MAX_LINES = max(100, int(os.getenv("ITER_LOG_LINES", "1200")))
_MAX_WIDTH = max(40, int(os.getenv("ITER_UI_WIDTH", "240")))
_PIN_FILE = Path(os.getenv("ITER_PIN_FILE", ".iter-ui-pin.json"))
_PIN_DESIRED_WIDTH = max(26, int(os.getenv("ITER_PIN_WIDTH", "40")))
_PIN_PANEL = os.getenv("ITER_PIN_PANEL", "1") != "0"
_PIN_MAX_CHARS = max(1000, int(os.getenv("ITER_PIN_CHARS", "20000")))
_TTY = sys.stdin.isatty() and sys.stdout.isatty()
_TUI_REQUESTED = os.getenv("ITER_TUI", "1") != "0" and _TTY and os.getenv("TERM", "") not in ("", "dumb")
_COLOR = "NO_COLOR" not in os.environ and ((sys.stdout.isatty() and os.getenv("TERM", "") != "dumb") or os.getenv("FORCE_COLOR") == "1")

_ANSI_RE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)?|[PX^_][\s\S]*?\x1b\\|\[[0-?]*[ -/]*[@-~]|[()][0-9A-Za-z]|.)")
_SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")

# Agents often emit literal "\\u001b", "\\x1b", "\\033", or even just
# "[93m" rather than an actual ESC control character. Only recognize
# tightly-scoped SGR colors in the pinned panel; never run raw terminal escapes.
_TEXT_SGR_RE = re.compile(
    r"(?<!\x1b)(?:\\(?:u001[bB]|x1[bB]|033|e))?\\?\[([0-9]{1,3}(?:;[0-9]{1,3}){0,8})m"
)
_PANEL_TAG_RE = re.compile(
    r"\[(?:(fg|color|bg)=([#a-zA-Z0-9_-]+)|(bold)|(\/|\/fg|\/color|\/bg|reset))\]",
    re.IGNORECASE,
)
_PANEL_COLOR_NAMES = {
    "black": 0, "red": 9, "green": 10, "yellow": 11, "blue": 12,
    "magenta": 13, "cyan": 14, "white": 15, "gray": 245,
    "grey": 245, "orange": 208, "pink": 213, "purple": 135,
    "violet": 141, "aqua": 51, "mint": 120,
}


def _panel_color_code(kind, value):
    """Return safe SGR for an agent-friendly [fg=orange] / [bg=#ffaa00] tag."""
    value = value.lower()
    if value in _PANEL_COLOR_NAMES:
        index = _PANEL_COLOR_NAMES[value]
    elif value.isdigit() and 0 <= int(value) <= 255:
        index = int(value)
    elif re.fullmatch(r"#[0-9a-f]{6}", value):
        components = (int(value[i:i + 2], 16) for i in (1, 3, 5))
        return f"\x1b[{38 if kind in ('fg', 'color') else 48};2;" + ";".join(map(str, components)) + "m"
    else:
        return ""  # Leave unknown tags visibly unchanged in the panel.
    return f"\x1b[{38 if kind in ('fg', 'color') else 48};5;{index}m"


def _normalize_panel_colors(value):
    """Turn literal ANSI codes and friendly color tags into real, safe SGR."""
    value = str(value)
    def replace_tag(match):
        if match.group(3):
            return "\x1b[1m"
        if match.group(4):
            return "\x1b[0m"
        code = _panel_color_code(match.group(1).lower(), match.group(2))
        return code or match.group(0)
    value = _PANEL_TAG_RE.sub(replace_tag, value)
    return _TEXT_SGR_RE.sub(lambda match: "\x1b[" + match.group(1) + "m", value)


def _clean(value):
    value = _ANSI_RE.sub("", str(value))
    return "".join("    " if c == "\t" else c for c in value
                   if c == "\n" or c == "\t" or unicodedata.category(c) != "Cc")



def _clean_sgr(value):
    """Keep only safe ANSI SGR styles; neutralize every other escape/control."""
    value = _normalize_panel_colors(value)
    parts = []
    offset = 0
    for match in _ANSI_RE.finditer(value):
        parts.append(_clean(value[offset:match.start()]))
        token = match.group(0)
        if len(token) <= 80 and _SGR_RE.fullmatch(token):
            parts.append(token)
        offset = match.end()
    parts.append(_clean(value[offset:]))
    return "".join(parts)


def _clip(value, maximum):
    value = _clean(value).strip()
    if maximum >= 0 and len(value) > maximum:
        return value[:maximum].rstrip() + f" … [display clipped; {len(value)} chars]"
    return value



def _disp_width(text):
    """Return the display width of text (accounting for wide chars)."""
    return sum(_cw(c) for c in text)

def _cw(char):
    if unicodedata.combining(char) or unicodedata.category(char) in ("Cf", "Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("F", "W") else 1


def _take_width(text, width):
    if width <= 0:
        return ""
    end = 0
    used = 0
    for c in text:
        n = _cw(c)
        if used + n > width:
            break
        used += n
        end += 1
    return text[:end]


def _rows_append(row):
    global _ROWS_GEN
    _ROWS.append(row)
    _ROWS_GEN += 1


def _wrap(text, width):
    width = max(5, width)
    output = []
    for raw in _clean(text).split("\n"):
        line = raw.strip()
        if not line:
            output.append("")
            continue
        while line:
            piece = _take_width(line, width)
            if len(piece) == len(line):
                output.append(piece)
                break
            # Prefer spaces, but don't drop arbitrary long unbroken identifiers.
            space = piece.rfind(" ")
            if space > len(piece) // 3:
                output.append(piece[:space].rstrip())
                line = line[space + 1:].lstrip()
            else:
                output.append(piece)
                line = line[len(piece):].lstrip()
    return output or [""]


def _time_label():
    return datetime.datetime.now().strftime("%H:%M:%S")


def _arguments_display(name, args):
    """Return the FULL (unclipped) args display string."""
    if not isinstance(args, dict):
        return str(args)
    obj = dict(args)
    if name == "send":
        for key in ("message", "text", "content"):
            if key in obj:
                obj[key] = "<shown below>"
    return json.dumps(obj, ensure_ascii=False, separators=(", ", ": "), default=str)


def _send_message(args):
    if isinstance(args, dict):
        for key in ("message", "text", "content"):
            if args.get(key) is not None:
                return str(args[key])
    return None


# Main-thread log events; UI keyboard loop operates concurrently. `text`
# is never modified beyond display sanitation/truncation.
_LOCK = threading.RLock()
_ROWS = deque(maxlen=_MAX_LINES)       # (timestamp, label, body, color, detail)
_INPUT_QUEUE = queue.Queue()
_SCREEN = None
_INPUT_THREAD = None
_ACTIVE = False
_MODEL = ""
# Model dropdown (top-left MODEL label). Preset OpenRouter models.
_MODEL_CHOICES = [
    "anthropic/claude-opus-5.5",
    "anthropic/claude-sonnet-5.5",
    "z-ai/glm-5.2",
    "z-ai/glm-5.3",
    "openai/gpt-5",
    "qwen/qwen4-35b-a3b",
]
_MODEL_MENU = False


def _model_menu_enabled():
    """Model menu only on OpenRouter and only if the configured model is in the list."""
    llm = sys.modules.get("utils")
    if llm is None or not hasattr(llm, "MODEL"):
        return False
    if "openrouter.ai" not in str(getattr(llm, "BASE_URL", "")):
        return False
    return str(llm.MODEL) in _MODEL_CHOICES


def _model_options():
    return list(_MODEL_CHOICES)


def _set_model(name):
    global _MODEL
    llm = sys.modules.get("utils")
    if llm is not None and hasattr(llm, "MODEL"):
        llm.MODEL = name
    _MODEL = name


def _tool_choice_label():
    llm = sys.modules.get("utils")
    if llm is None or not hasattr(llm, "TOOL_CHOICE"):
        return ""
    return f"TOOLS {llm.TOOL_CHOICE}" + (" ▴" if _TOOL_MENU else " ▾")


_TOOL_CHOICES = ["required", "auto"]
_TOOL_MENU = False


def _set_tool_choice(choice):
    llm = sys.modules.get("utils")
    if llm is None or not hasattr(llm, "TOOL_CHOICE") or llm.TOOL_CHOICE == choice:
        return
    llm.TOOL_CHOICE = choice
    _rows_append((_time_label(), "SYSTEM", f"Tool choice → {llm.TOOL_CHOICE}", "cyan", False, 0, None))


def _tool_menu_width():
    return max(len(o) for o in _TOOL_CHOICES) + 6


def _header_controls(limit):
    """Keep the model and tool choice adjacent; share layout with mouse input."""
    model = f"MODEL  {_MODEL}"
    arrow = (" ▴" if _MODEL_MENU else " ▾") if _model_menu_enabled() else ""
    session_x = max(2, limit - 22)
    label = _tool_choice_label()
    if not label:
        return session_x, None, "", _take_width(model + arrow, max(5, limit - 27))
    # Reserve the larger toggle label so switching auto/required does not
    # move the model or cause other header elements to overlap.
    slot = max(_disp_width(label), _disp_width("TOOLS required ▾"))
    if 2 + _disp_width(model + arrow) + 2 + slot + 2 > session_x:
        session_x = None
    edge = session_x - 2 if session_x is not None else limit
    model_width = max(1, edge - 4 - slot)
    model_space = max(0, model_width - _disp_width(arrow))
    if _disp_width(model) > model_space:
        model = _take_width(model, model_space - 1) + "…" if model_space else ""
    model_label = _take_width(model + arrow, model_width)
    tool_x = 2 + _disp_width(model_label) + 2
    return session_x, tool_x, label, model_label


_SESSION = ""
_PHASE = "READY"
_PHASE_START = 0.0
_COMPOSER = ""
_CURSOR = 0
_HISTORY = []
_HISTORY_INDEX = None
_SCROLL = 0                         # number of visual rows above latest
_LOG_DRAGGING = False                # dragging the log's own scrollbar
_SELECTING = False                   # dragging in log area to select text
_SEL_START = None                    # (visual_row, col) of selection start
_SEL_END = None                      # (visual_row, col) of selection end
_ROW_COUNTER = 0                       # unique ID per _ROWS entry
_EXPANDED = set()                     # set of expanded row IDs (clipped → full)
_MOUSE_SCROLL_LINES = 3
_SHUTDOWN = False
_COLOR_PAIRS = {}
_PIN_TITLE = "PINNED"
_PIN_TEXT = ""
_PIN_TIME = ""
_PIN_SCROLL = 0
_PIN_MTIME = None
_PIN_VISIBLE = _PIN_PANEL
_PIN_RESIZING = False
_HOVER_SEP = False                   # pointer is over the panel separator (?1003h)
_HOVER_ENABLED = os.getenv("ITER_HOVER", "1") != "0"
_PIN_ROWS_CACHE = (None, None)
_PIN_ANSI_PAIRS = {}
_PIN_SELECTING = False               # dragging in pinned panel to select text
_PIN_SEL_START = None                # (pin_row, display_col)
_PIN_SEL_END = None

_PALETTE = {
    "cyan": (51, 6),       # bright aqua
    "green": (120, 2),     # mint
    "pink": (213, 5),      # hot magenta
    "violet": (141, 5),    # lavender
    "fadeviolet": (103, 5),  # muted lavender (slider fill)
    "blue": (81, 4),      # electric blue
    "yellow": (220, 3),    # amber
    "red": (203, 1),       # coral
    "muted": (245, 7),     # steel grey
    "grey": (245, 7),      # steel grey
    "light": (255, 15),    # white (slider labels)
    "white": (255, 7),
}
_PIN_PAIR_NEXT = len(_PALETTE) + 1
_ANSI_COLORS = {
    "cyan": "96", "green": "92", "pink": "95", "violet": "95",
    "blue": "94", "yellow": "93", "red": "91", "muted": "90", "grey": "37", "light": "97", "white": "97", "fadeviolet": "35"
}


def _attr(name, bold=False):
    if not _COLOR_PAIRS:
        return curses.A_BOLD if bold else curses.A_NORMAL
    attr = curses.color_pair(_COLOR_PAIRS.get(name, _COLOR_PAIRS["white"]))
    return attr | (curses.A_BOLD if bold else 0)



def _rgb_to_xterm(r, g, b):
    """Choose the closest xterm-256 palette color to an RGB triplet."""
    levels = (0, 95, 135, 175, 215, 255)
    coords = tuple(min(range(6), key=lambda i: abs(levels[i] - c)) for c in (r, g, b))
    cube = 16 + coords[0] * 36 + coords[1] * 6 + coords[2]
    cube_err = sum((v - levels[i]) ** 2 for v, i in zip((r, g, b), coords))
    gray_index = min(range(24), key=lambda i: sum((v - (8 + 10 * i)) ** 2 for v in (r, g, b)))
    gray_err = sum((v - (8 + 10 * gray_index)) ** 2 for v in (r, g, b))
    return cube if cube_err <= gray_err else 232 + gray_index


def _xterm_to_rgb(index):
    if index < 16:
        first = ((0, 0, 0), (128, 0, 0), (0, 128, 0), (128, 128, 0),
                 (0, 0, 128), (128, 0, 128), (0, 128, 128), (192, 192, 192),
                 (128, 128, 128), (255, 0, 0), (0, 255, 0), (255, 255, 0),
                 (0, 0, 255), (255, 0, 255), (0, 255, 255), (255, 255, 255))
        return first[index]
    if index < 232:
        i = index - 16
        levels = (0, 95, 135, 175, 215, 255)
        return levels[i // 36], levels[(i // 6) % 6], levels[i % 6]
    v = 8 + 10 * (index - 232)
    return (v, v, v)


def _terminal_color(index):
    count = curses.COLORS
    if count >= 256:
        return index
    if count >= 16:
        targets = range(16)
    else:
        targets = range(8)
    rgb = _xterm_to_rgb(index)
    return min(targets, key=lambda i: sum((a - b) ** 2 for a, b in zip(rgb, _xterm_to_rgb(i))))


def _sgr_attr(foreground, background, bold, fallback):
    """Resolve a parsed SGR style to a curses attribute (no raw escapes)."""
    global _PIN_PAIR_NEXT
    if not _COLOR_PAIRS or not _COLOR:
        return curses.A_BOLD if bold else curses.A_NORMAL
    if foreground is None and background is None:
        return _attr(fallback, bold)
    if foreground is None:
        foreground = _PALETTE[fallback][0]
    fg = _terminal_color(foreground)
    bg = _terminal_color(background) if background is not None else -1
    key = (fg, bg)
    number = _PIN_ANSI_PAIRS.get(key)
    if number is None:
        if _PIN_PAIR_NEXT >= curses.COLOR_PAIRS:
            return _attr(fallback, bold)  # Terminals may have very few pairs.
        number = _PIN_PAIR_NEXT
        try:
            curses.init_pair(number, fg, bg)
        except curses.error:
            return _attr(fallback, bold)
        _PIN_ANSI_PAIRS[key] = number
        _PIN_PAIR_NEXT += 1
    return curses.color_pair(number) | (curses.A_BOLD if bold else 0)


def _apply_sgr(params, state):
    """Update [fg, bg, bold] with ANSI SGR color/reset sequences."""
    values = [int(v) if v else 0 for v in params.split(";")]
    i = 0
    while i < len(values):
        v = values[i]
        if v == 0:
            state[:] = [None, None, None]
        elif v == 1:
            state[2] = True
        elif v == 22:
            state[2] = False
        elif 30 <= v <= 37:
            state[0] = v - 30
        elif 90 <= v <= 97:
            state[0] = 8 + v - 90
        elif v == 39:
            state[0] = None
        elif 40 <= v <= 47:
            state[1] = v - 40
        elif 100 <= v <= 107:
            state[1] = 8 + v - 100
        elif v == 49:
            state[1] = None
        elif v in (38, 48) and i + 2 < len(values):
            target = 0 if v == 38 else 1
            mode = values[i + 1]
            if mode == 5:
                if 0 <= values[i + 2] <= 255:
                    state[target] = values[i + 2]
                i += 2
            elif mode == 2 and i + 4 < len(values):
                rgb = values[i + 2:i + 5]
                if all(0 <= c <= 255 for c in rgb):
                    state[target] = _rgb_to_xterm(*rgb)
                i += 4
        i += 1

def _style(text, color, bold=False):
    if not _COLOR:
        return text
    return f"\033[{1 if bold else 0};{_ANSI_COLORS.get(color, '97')}m{text}\033[0m"


def _put(y, x, text, attr=0, limit=None):
    """Draw in bounded cells, protecting curses' lower-right corner."""
    if _SCREEN is None:
        return
    height, width = _SCREEN.getmaxyx()
    if y < 0 or y >= height or x >= width - 1 or x < 0:
        return
    available = min(width - 1 - x, limit if limit is not None else width)
    fragment = _take_width(str(text).replace("\n", " "), available)
    try:
        _SCREEN.addstr(y, x, fragment, attr)
    except (curses.error, ValueError):
        pass


def _pin_layout(limit):
    """Return (left_width, border_x, right_x, right_width), or None."""
    if not _PIN_VISIBLE or limit < 94:
        return None
    side = min(_PIN_DESIRED_WIDTH, max(26, limit - 60))
    border = limit - side - 2
    if border < 58:
        return None
    return border, border + 1, border + 3, side - 1


_DELAY_MIN, _DELAY_MAX = 1, 30
# Panel-bottom sliders, top to bottom: (main-program variable, label, min, max, step, unit).
_SLIDERS = (
    ("MAX_FAST_STEPS", "STEPS ", 5, 50, 5, ""),
    ("SLOW_STEP_DELAY", "DELAY ", _DELAY_MIN, _DELAY_MAX, 1, "s"),
)
_SLIDER_DRAG = None  # variable name of the slider being dragged, or None


def _get_var(name):
    """Current integer value of a main-program (iter.py) variable, or None."""
    main = sys.modules.get("__main__")
    try:
        return int(getattr(main, name))
    except (AttributeError, TypeError, ValueError):
        return None


def _set_var(name, value):
    main = sys.modules.get("__main__")
    if main is None or not hasattr(main, name):
        return
    for var, _label, lo, hi, step, _unit in _SLIDERS:
        if var == name:
            value = lo + round((int(value) - lo) / step) * step
            setattr(main, name, max(lo, min(hi, value)))
            return


def _active_sliders(bottom):
    """[(row, spec)] for sliders whose variable exists in the main program."""
    active = [spec for spec in _SLIDERS if _get_var(spec[0]) is not None]
    return [(bottom - (len(active) - 1 - i), spec) for i, spec in enumerate(active)]


def _slider_rows():
    """Rows reserved for sliders (+1 divider); 0 when the main program has none."""
    n = sum(1 for spec in _SLIDERS if _get_var(spec[0]) is not None)
    return n + 1 if n else 0


def _delay_bar_geometry(right_x, right_width):
    """Return (bar_x, bar_width) of a slider bar (all sliders share it)."""
    label_w = max(len(spec[1]) for spec in _SLIDERS)
    bar_x = right_x + label_w
    bar_w = max(3, right_width - label_w - len(" 30s") - 1)
    return bar_x, bar_w


def _pin_rows(width):
    """Wrap pinned text while preserving safe inline ANSI SGR color styles.

    Returns rows of (text, fg-index-or-None, bg-index-or-None, bold, fallback).
    """
    global _PIN_ROWS_CACHE
    width = max(6, width)
    key = (_PIN_TEXT, width)
    if _PIN_ROWS_CACHE[0] == key:
        return _PIN_ROWS_CACHE[1]
    if not _PIN_TEXT:
        rows = [[("Nothing pinned yet", None, None, False, "muted")]]
        _PIN_ROWS_CACHE = (key, rows)
        return rows
    rows = []
    state = [None, None, None]  # foreground, background, bold
    for original in _PIN_TEXT.split("\n"):
        visible = _ANSI_RE.sub("", original).strip()
        heading = visible.startswith("#")
        fallback = "cyan" if heading else "green" if visible.startswith(("- ", "* ", "• ")) else "blue"
        default_bold = heading
        # Preserve the previous Markdown-heading display, when no ANSI markup.
        if heading and not _SGR_RE.search(original):
            original = original.lstrip().lstrip("#").strip()
        current = []
        current_width = 0
        def flush():
            nonlocal current, current_width
            rows.append(current)
            current = []
            current_width = 0
        at = 0
        for match in _SGR_RE.finditer(original):
            plain = original[at:match.start()]
            for ch in plain:
                cw = _cw(ch)
                if current_width + cw > width and current:
                    flush()
                style = (state[0], state[1], default_bold if state[2] is None else state[2], fallback)
                if current and current[-1][1:] == style:
                    current[-1] = (current[-1][0] + ch, *style)
                else:
                    current.append((ch, *style))
                current_width += cw
            _apply_sgr(match.group(1), state)
            at = match.end()
        for ch in original[at:]:
            cw = _cw(ch)
            if current_width + cw > width and current:
                flush()
            style = (state[0], state[1], default_bold if state[2] is None else state[2], fallback)
            if current and current[-1][1:] == style:
                current[-1] = (current[-1][0] + ch, *style)
            else:
                current.append((ch, *style))
            current_width += cw
        flush()
    _PIN_ROWS_CACHE = (key, rows)
    return rows


def _read_pin_file(force=False):
    """Notice external updates (e.g. an agent-created tool), even during inference."""
    global _PIN_TITLE, _PIN_TEXT, _PIN_TIME, _PIN_SCROLL, _PIN_MTIME
    try:
        stat = _PIN_FILE.stat()
        if stat.st_size > 1024 * 1024:
            return
        stamp = (stat.st_mtime_ns, stat.st_size)
        if not force and stamp == _PIN_MTIME:
            return
        data = json.loads(_PIN_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return
        title = _clean(data.get("title", "PINNED"))[:64].replace("\n", " ").strip()
        message = _clean_sgr(data.get("text", ""))[:_PIN_MAX_CHARS]
        when = _clean(data.get("updated_at", ""))[:40].replace("\n", " ")
        if (title, message, when) != (_PIN_TITLE, _PIN_TEXT, _PIN_TIME):
            _PIN_SCROLL = 0
        _PIN_TITLE, _PIN_TEXT, _PIN_TIME = title or "PINNED", message, when
        _PIN_MTIME = stamp
    except (OSError, ValueError, TypeError):
        pass


def pin(text, title="PINNED"):
    """Pin display-only information, keeping it visible across log events/restarts.

    This is UI state, NOT an agent-memory or conversation mutation.
    """
    global _PIN_TITLE, _PIN_TEXT, _PIN_TIME, _PIN_SCROLL, _PIN_MTIME
    message = _clean_sgr(text)[:_PIN_MAX_CHARS]
    with _LOCK:
        _PIN_TITLE = _clean(title).replace("\n", " ")[:64] or "PINNED"
        _PIN_TEXT = message
        _PIN_TIME = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        _PIN_SCROLL = 0
        record = {"title": _PIN_TITLE, "text": _PIN_TEXT, "updated_at": _PIN_TIME}
        temp = _PIN_FILE.with_name(_PIN_FILE.name + f".{os.getpid()}.tmp")
        try:
            temp.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
            os.replace(temp, _PIN_FILE)
            stat = _PIN_FILE.stat()
            _PIN_MTIME = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            try:
                temp.unlink(missing_ok=True)
            except OSError:
                pass
        if _ACTIVE:
            _render()


def clear_pin():
    """Clear the persistent display panel."""
    pin("", "PINNED")


def _init_curses():
    global _SCREEN, _ACTIVE, _INPUT_THREAD
    if not _TUI_REQUESTED or curses is None:
        return False
    try:
        _SCREEN = curses.initscr()
        curses.noecho()
        curses.cbreak()
        _SCREEN.keypad(True)
        _SCREEN.nodelay(True)
        try:
            # Mouse reports are decoded in _read_sgr_mouse(), not by ncurses:
            # ncurses 6.4 drops the button state of SGR events that arrive
            # <~10 ms apart, so a fast drag's release arrived as plain motion
            # and slider/scrollbar/selection drags never ended.  mousemask(0)
            # leaves the report unparsed; keypad still yields KEY_MOUSE for
            # the kmous prefix and the rest is read verbatim.
            curses.mousemask(0)
            # Explicitly enable button-event tracking ([?1002h) so the
            # terminal reports mouse position continuously while a button is
            # held — not only on press/release.  GNOME Terminal and many
            # others need this even when curses.mousemask includes
            # REPORT_MOUSE_POSITION.
            try:
                sys.stdout.write('\x1b[?1002h\x1b[?1006h')
                if _HOVER_ENABLED:
                    # All-motion tracking, written once at init.  Safe only
                    # because _input_loop drains and coalesces motion events.
                    sys.stdout.write('\x1b[?1003h')
                sys.stdout.flush()
            except Exception:
                pass
        except (curses.error, AttributeError):
            pass  # PageUp/PageDown always work when mouse reporting is unavailable.
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        if curses.has_colors() and _COLOR:
            _PIN_ANSI_PAIRS.clear()
            global _PIN_PAIR_NEXT
            _PIN_PAIR_NEXT = len(_PALETTE) + 1
            _COLOR_PAIRS.clear()
            curses.start_color()
            try:
                curses.use_default_colors()
            except curses.error:
                pass
            for index, (name, (c256, c8)) in enumerate(_PALETTE.items(), 1):
                try:
                    curses.init_pair(index, c256 if curses.COLORS >= 256 else c8, -1)
                    _COLOR_PAIRS[name] = index
                except curses.error:
                    pass
        _ACTIVE = True
        _render()
        _INPUT_THREAD = threading.Thread(target=_input_loop, daemon=True, name="iter-terminal-input")
        _INPUT_THREAD.start()
        return True
    except BaseException:
        _restore_terminal()
        return False


def _restore_terminal():
    global _ACTIVE, _SCREEN, _SHUTDOWN
    with _LOCK:
        if _SCREEN is None:
            return
        _SHUTDOWN = True
        _ACTIVE = False
        try:
            sys.stdout.write('\x1b[?1006l\x1b[?1003l\x1b[?1002l')
            sys.stdout.flush()
            _SCREEN.keypad(False)
            curses.nocbreak()
            curses.echo()
            curses.endwin()
        except curses.error:
            pass
        _SCREEN = None


atexit.register(_restore_terminal)


def terminal_ui_active():
    """True when the persistent input bar owns terminal stdin."""
    return _ACTIVE


def poll_input():
    """Return next completed terminal line, or empty string (nonblocking)."""
    try:
        return _INPUT_QUEUE.get_nowait()
    except queue.Empty:
        return ""


def _is_hover_event(buttons):
    """Pure pointer motion with no button and no drag/selection in progress."""
    motion = getattr(curses, "REPORT_MOUSE_POSITION", 0)
    if not motion or buttons & ~motion:
        return False
    return not (_SELECTING or _PIN_SELECTING or _LOG_DRAGGING or _PIN_RESIZING or _SLIDER_DRAG)


def _update_hover(x, y):
    """Set _HOVER_SEP from the last pointer position; True if it changed."""
    global _HOVER_SEP
    height, width = _SCREEN.getmaxyx()
    layout = _pin_layout(min(width - 1, _MAX_WIDTH)) if height >= 9 and width >= 38 else None
    hover = bool(layout and x == layout[1] and 3 <= y <= height - 5)
    changed = hover != _HOVER_SEP
    _HOVER_SEP = hover
    return changed


def _mouse_getch(deadline):
    """Next character of a mouse report, or None on timeout/non-text."""
    while True:
        try:
            ch = _SCREEN.get_wch()
        except curses.error:
            if time.monotonic() > deadline:
                return None
            time.sleep(0.001)
            continue
        return ch if isinstance(ch, str) else None


def _sgr_prefix_follows():
    """After a raw ESC: consume "[<" if an SGR mouse report follows.

    Covers terminfo entries whose kmous does not match the SGR prefix; any
    other bytes are pushed back so ordinary escape keys still work.
    """
    got = []
    deadline = time.monotonic() + 0.01
    for want in "[<":
        ch = _mouse_getch(deadline)
        if ch is None:
            break
        got.append(ch)
        if ch != want:
            break
    if got == ["[", "<"]:
        return True
    for ch in reversed(got):
        try:
            curses.unget_wch(ch)
        except curses.error:
            pass
    return False


def _read_sgr_mouse():
    """Read the rest of an SGR report ("b;x;yM" / "b;x;ym") after KEY_MOUSE.

    Returns a curses.getmouse()-style tuple (id, x, y, z, bstate) with exact
    press/release/motion bits, or None if the report is malformed.  Motion
    reporting "no button held" while a drag is active is turned into a
    release, so a release lost by the terminal still ends the drag.
    """
    buf = ""
    end = ""
    deadline = time.monotonic() + 0.05
    # Terminfo entries with kmous=\E[M (screen/tmux) leave the "<" of the
    # SGR report in the stream; X10-only terminals send 3 raw bytes.
    first = _mouse_getch(deadline)
    if first is None:
        return None
    if first == "<":
        first = ""
    elif not first.isdigit():
        rest = [_mouse_getch(deadline) for _ in range(2)]
        if None in rest:
            return None
        cb, cx, cy = ord(first) - 32, ord(rest[0]) - 33, ord(rest[1]) - 33
        motion = getattr(curses, "REPORT_MOUSE_POSITION", 0)
        if cb & 64:
            name = "BUTTON5_PRESSED" if cb & 1 else "BUTTON4_PRESSED"
            return (0, cx, cy, 0, getattr(curses, name, 0))
        if cb & 32:
            return (0, cx, cy, 0, motion)
        if (cb & 3) == 3:
            return (0, cx, cy, 0, curses.BUTTON1_RELEASED)
        return (0, cx, cy, 0, curses.BUTTON1_PRESSED if (cb & 3) == 0 else 0)
    buf = first
    while len(buf) < 24:
        try:
            ch = _SCREEN.get_wch()
        except curses.error:
            if time.monotonic() > deadline:
                return None
            time.sleep(0.001)
            continue
        if not isinstance(ch, str):
            return None
        if ch in "Mm":
            end = ch
            break
        buf += ch
    if not end:
        return None
    try:
        b, x, y = (int(part) for part in buf.split(";"))
    except ValueError:
        return None
    x, y = x - 1, y - 1
    motion = getattr(curses, "REPORT_MOUSE_POSITION", 0)
    if b & 64:
        if end == "m":
            return None
        name = "BUTTON5_PRESSED" if b & 1 else "BUTTON4_PRESSED"
        return (0, x, y, 0, getattr(curses, name, 0))
    if b & 32:
        dragging = _SELECTING or _PIN_SELECTING or _LOG_DRAGGING or _PIN_RESIZING or _SLIDER_DRAG
        if (b & 3) == 3 and dragging:
            return (0, x, y, 0, curses.BUTTON1_RELEASED)
        return (0, x, y, 0, motion)
    button = b & 3
    if button == 0:
        bit = curses.BUTTON1_PRESSED if end == "M" else curses.BUTTON1_RELEASED
    elif button == 2:
        bit = getattr(curses, "BUTTON3_CLICKED", 0) if end == "m" else 0
    else:
        bit = 0
    return (0, x, y, 0, bit)


def _input_loop():
    """Nonblocking keyboard reader: survives long LLM/tool network requests.

    Drains ALL pending input each tick (bounded), coalesces pure hover
    motion to the latest position, and renders at most once per tick.
    Reading one event per tick (old behaviour) capped throughput at ~40
    events/s, so ?1003h motion floods queued keystrokes for tens of seconds.
    """
    last_tick = 0
    while not _SHUTDOWN:
        busy = False
        with _LOCK:
            if not _ACTIVE:
                break
            dirty = False
            hover_pos = None
            deadline = time.monotonic() + 0.02
            for _ in range(512):
                try:
                    key = _SCREEN.get_wch()
                except curses.error:
                    break
                busy = True
                try:
                    if key == "\x1b" and _sgr_prefix_follows():
                        key = curses.KEY_MOUSE
                    if key == curses.KEY_MOUSE:
                        event = _read_sgr_mouse()
                        if event is None:
                            continue
                        if _is_hover_event(event[4]):
                            hover_pos = (event[1], event[2])
                            continue
                        _handle_mouse(event)
                    else:
                        _handle_key(key)
                except Exception:
                    pass  # never let one bad event kill the input thread
                dirty = True
                if time.monotonic() > deadline:
                    break
            if hover_pos is not None:
                try:
                    dirty = _update_hover(*hover_pos) or dirty
                except Exception:
                    pass
            now = time.monotonic()
            if dirty or now - last_tick >= 0.35:
                _render()
                last_tick = now
        time.sleep(0.01 if busy else 0.03)


def _scroll_thumb(total_rows, visible_rows, scroll):
    """Scrollbar thumb (height, zero-based top) for a bottom-relative scroll offset."""
    if total_rows <= visible_rows or visible_rows <= 0:
        return visible_rows, 0
    max_scroll = total_rows - visible_rows
    thumb_height = max(1, min(visible_rows, visible_rows * visible_rows // total_rows))
    travel = visible_rows - thumb_height
    thumb_top = round((max_scroll - min(max(0, scroll), max_scroll)) * travel / max_scroll)
    return thumb_height, thumb_top

def _paste_from_clipboard():
    """Read system clipboard via tkinter (lazy import; no third-party deps)."""
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        text = root.clipboard_get()
        root.destroy()
        return text
    except Exception:
        return None

def _col_to_idx(text, col):
    """Map a display column to a character index in text."""
    w = 0
    for i, ch in enumerate(text):
        if w >= col:
            return i
        w += _cw(ch)
    return len(text)


def _pin_sel_bounds():
    if _PIN_SEL_START is None or _PIN_SEL_END is None or _PIN_SEL_START == _PIN_SEL_END:
        return None
    return tuple(sorted([_PIN_SEL_START, _PIN_SEL_END]))


def _pin_row_span(r, text, bounds):
    """Character span (i, j) of row r covered by the panel selection, or None."""
    (r1, c1), (r2, c2) = bounds
    if r < r1 or r > r2:
        return None
    i = _col_to_idx(text, c1 if r == r1 else 0)
    j = _col_to_idx(text, c2 + 1 if r == r2 else 10 ** 6)
    return (i, j) if j > i else None


def _pin_sel_text(width):
    bounds = _pin_sel_bounds()
    if not bounds:
        return ""
    lines = _pin_rows(width)
    out = []
    for r in range(bounds[0][0], min(bounds[1][0], len(lines) - 1) + 1):
        text = "".join(seg[0] for seg in lines[r])
        span = _pin_row_span(r, text, bounds)
        out.append(text[span[0]:span[1]].rstrip() if span else "")
    return "\n".join(out).strip("\n")


def _handle_mouse(event=None):
    """Wheel scrolls the pane under the pointer; click/drag the log scrollbar."""
    global _SCROLL, _PIN_SCROLL, _LOG_DRAGGING, _COMPOSER, _CURSOR
    global _SELECTING, _SEL_START, _SEL_END, _EXPANDED
    global _PIN_RESIZING, _PIN_DESIRED_WIDTH
    global _PIN_SELECTING, _PIN_SEL_START, _PIN_SEL_END
    try:
        _id, x, y, _z, buttons = event if event is not None else curses.getmouse()
    except curses.error:
        return
    height, width = _SCREEN.getmaxyx()
    if height < 9 or width < 38:
        return
    global _MODEL_MENU, _TOOL_MENU
    _m_click = bool(buttons & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED))
    limit = min(width - 1, _MAX_WIDTH)
    _session_x, tool_x, tool_label, model_label = _header_controls(limit)
    if _m_click and y == 1 and tool_x is not None and tool_x <= x < tool_x + _disp_width(tool_label):
        _MODEL_MENU = False
        _TOOL_MENU = not _TOOL_MENU
        return
    if _TOOL_MENU and _m_click:
        idx = y - 3
        if tool_x is not None and 0 <= idx < len(_TOOL_CHOICES) and tool_x <= x < tool_x + _tool_menu_width():
            _set_tool_choice(_TOOL_CHOICES[idx])
        _TOOL_MENU = False
        return
    if not _model_menu_enabled():
        _MODEL_MENU = False
    if _MODEL_MENU and _m_click:
        opts = _model_options()
        idx = y - 3
        if 0 <= idx < len(opts) and 2 <= x <= 2 + max(len(o) for o in opts) + 6:
            _set_model(opts[idx])
            _rows_append((_time_label(), "SYSTEM", f"Model → {_MODEL}", "cyan", False, 0, None))
        _MODEL_MENU = False
        return
    if _m_click and y == 1 and 2 <= x < 2 + _disp_width(model_label) and _model_menu_enabled():
        _MODEL_MENU = True
        _TOOL_MENU = False
        return
    layout = _pin_layout(limit)
    left_width = layout[0] if layout else limit
    top, bottom = 3, height - 5
    visible = bottom - top + 1
    # Separator drag: every motion event changes the log width; don't
    # re-wrap the whole log per event (that queued seconds of work).
    _rsz_released = bool(buttons & curses.BUTTON1_RELEASED)
    _rsz_moved = bool(buttons & getattr(curses, "REPORT_MOUSE_POSITION", 0))
    if _PIN_RESIZING and (_rsz_moved or _rsz_released):
        _PIN_DESIRED_WIDTH = max(26, min(limit - 62, limit - x - 1))
        if _rsz_released:
            _PIN_RESIZING = False
        return
    log_total = len(_visual_rows(left_width - 2))
    log_max = max(0, log_total - visible)
    over_panel = bool(layout and x >= layout[2] and top <= y <= bottom)
    wheel_up = bool(buttons & getattr(curses, "BUTTON4_PRESSED", 0))
    wheel_down = bool(buttons & getattr(curses, "BUTTON5_PRESSED", 0))

    if wheel_up or wheel_down:
        step = _MOUSE_SCROLL_LINES if wheel_up else -_MOUSE_SCROLL_LINES
        if over_panel and any(y == row for row, _spec in _active_sliders(bottom)):
            return  # sliders ignore the wheel (drag/click only)
        if over_panel:
            pin_height = max(0, bottom - _slider_rows() - 6 + 1)
            pin_total = len(_pin_rows(max(6, layout[3] - 1)))
            _PIN_SCROLL = max(0, min(max(0, pin_total - pin_height), _PIN_SCROLL + step))
        else:
            _SCROLL = max(0, min(log_max, _SCROLL + step))
        return

    global _SLIDER_DRAG
    _d_pressed = bool(buttons & curses.BUTTON1_PRESSED)
    _d_clicked = bool(buttons & curses.BUTTON1_CLICKED)
    _d_released = bool(buttons & curses.BUTTON1_RELEASED)
    target = None
    if _SLIDER_DRAG:
        target = next((spec for spec in _SLIDERS if spec[0] == _SLIDER_DRAG), None)
    elif layout and x >= layout[2] and (_d_pressed or _d_clicked or _d_released):
        target = next((spec for row, spec in _active_sliders(bottom) if row == y), None)
    if target is not None:
        if _get_var(target[0]) is not None and layout:
            bar_x, bar_w = _delay_bar_geometry(layout[2], layout[3])
            pos = max(0, min(bar_w - 1, x - bar_x))
            lo, hi = target[2], target[3]
            _set_var(target[0], lo + round(pos * (hi - lo) / max(1, bar_w - 1)))
        still = _d_pressed or (_SLIDER_DRAG and not _d_released and not _d_clicked)
        _SLIDER_DRAG = target[0] if still else None
        return

    on_bar = x == left_width - 1 and top <= y <= bottom
    on_sep = bool(layout and x == layout[1] and top <= y <= bottom)
    pressed = bool(buttons & curses.BUTTON1_PRESSED)
    clicked = bool(buttons & curses.BUTTON1_CLICKED)
    released = bool(buttons & curses.BUTTON1_RELEASED)
    moved = bool(buttons & getattr(curses, "REPORT_MOUSE_POSITION", 0))
    # Drag the separator to resize the pinned panel width.
    if (pressed or clicked) and on_sep:
        _PIN_RESIZING = pressed
    if _PIN_RESIZING and (moved or released):
        new_side = limit - x - 1
        _PIN_DESIRED_WIDTH = max(26, min(limit - 62, new_side))
    if released:
        _PIN_RESIZING = False
    if (pressed or clicked) and on_bar:
        _LOG_DRAGGING = pressed
    if (pressed or clicked) and on_bar or _LOG_DRAGGING and (moved or released):
        thumb_height, _ = _scroll_thumb(log_total, visible, _SCROLL)
        travel = visible - thumb_height
        if travel and log_max:
            position = max(0, min(travel, y - top - (thumb_height - 1) / 2))
            _SCROLL = round(log_max * (1 - position / travel))
        else:
            _SCROLL = 0
    if released:
        _LOG_DRAGGING = False


    # Left-drag in the pinned panel: select text (panel-local coordinates).
    if layout:
        _p_top = 6
        _p_bottom = bottom - _slider_rows()
        _p_height = max(0, _p_bottom - _p_top + 1)
        _p_lines = len(_pin_rows(max(6, layout[3] - 1)))
        _p_scroll = min(_PIN_SCROLL, max(0, _p_lines - _p_height))
        in_pin = _p_top <= y <= _p_bottom and x >= layout[2]
        if pressed and in_pin and not _PIN_SELECTING:
            _PIN_SELECTING = True
            _PIN_SEL_START = (_p_scroll + y - _p_top, x - layout[2])
            _PIN_SEL_END = _PIN_SEL_START
            _SEL_START, _SEL_END = None, None
        elif _PIN_SELECTING and not released:
            _cy = max(_p_top, min(_p_bottom, y))
            _cx = max(layout[2], min(layout[2] + layout[3] - 1, x))
            _PIN_SEL_END = (_p_scroll + _cy - _p_top, _cx - layout[2])
        if released and _PIN_SELECTING:
            _PIN_SELECTING = False
        if pressed and not in_pin and not _PIN_SELECTING:
            _PIN_SEL_START, _PIN_SEL_END = None, None

    # Left-click in log area: start text selection (character-level).
    in_log = (top <= y <= bottom and 22 <= x < left_width - 1
              and not on_bar and not over_panel)
    if pressed and in_log and not _SELECTING:
        _SELECTING = True
        log_total = len(_visual_rows(left_width - 2))
        _scroll = min(_SCROLL, max(0, log_total - visible))
        _end = max(0, log_total - _scroll)
        _begin = max(0, _end - visible)
        _row = _begin + (y - top)
        _col = max(0, x - 22)
        _SEL_START = (_row, _col)
        _SEL_END = (_row, _col)
    # Live drag: while selecting, ANY mouse event updates the selection end.
    # We do NOT require pressed/moved/released bits because many terminals
    # (GNOME Terminal) send position-only events during drag with no button
    # state bits set.
    if _SELECTING and not released:
        log_total2 = len(_visual_rows(left_width - 2))
        _scroll2 = min(_SCROLL, max(0, log_total2 - visible))
        _end2 = max(0, log_total2 - _scroll2)
        _begin2 = max(0, _end2 - visible)
        # Clamp coordinates to the log pane so dragging outside still works.
        clamped_y = max(top, min(bottom, y))
        clamped_x = max(22, min(left_width - 2, x))
        _row2 = _begin2 + (clamped_y - top)
        _col2 = max(0, clamped_x - 22)
        _SEL_END = (_row2, _col2)
    if released and _SELECTING:
        # Simple click (no drag) on an expandable row: toggle expansion.
        if _SEL_START == _SEL_END:
            log_total_r = len(_visual_rows(left_width - 2))
            _scroll_r = min(_SCROLL, max(0, log_total_r - visible))
            _end_r = max(0, log_total_r - _scroll_r)
            _begin_r = max(0, _end_r - visible)
            _vrow_r = _begin_r + (y - top)
            visual_r = _visual_rows(left_width - 2)
            if 0 <= _vrow_r < len(visual_r):
                _rid = visual_r[_vrow_r][6]
                _ftext = visual_r[_vrow_r][7]
                if _ftext is not None and _rid:
                    if _rid in _EXPANDED:
                        _EXPANDED.discard(_rid)
                    else:
                        _EXPANDED.add(_rid)
                    _SEL_START, _SEL_END = None, None
                    _SELECTING = False
                    _render()
                    return
        _SELECTING = False
    # Click outside log without drag: clear selection.
    if pressed and not in_log and not on_bar and not over_panel and y < height - 5:
        _SEL_START, _SEL_END = None, None

    # Right-click: copy selection in log, or paste into composer.
    right_clicked = bool(buttons & getattr(curses, "BUTTON3_CLICKED", 0))
    if right_clicked and y == height - 2:
        text = _paste_from_clipboard()
        if text:
            global _COMPOSER, _CURSOR
            text = text.strip("")
            _COMPOSER = _COMPOSER[:_CURSOR] + text + _COMPOSER[_CURSOR:]
            _CURSOR += len(text)
    elif right_clicked and over_panel and _pin_sel_bounds():
        sel = _pin_sel_text(max(6, layout[3] - 1))
        if sel:
            _copy_to_clipboard(sel)
        _PIN_SEL_START, _PIN_SEL_END = None, None
        _PIN_SELECTING = False
    elif right_clicked and top <= y <= bottom:
        sel = _sel_text()
        if sel:
            _copy_to_clipboard(sel)
            _SEL_START, _SEL_END = None, None
            _SELECTING = False

def _handle_key(key):
    global _COMPOSER, _CURSOR, _SCROLL, _HISTORY_INDEX, _PIN_VISIBLE, _PIN_SCROLL
    global _PIN_DESIRED_WIDTH
    if key == curses.KEY_MOUSE:
        _handle_mouse()
        return
    global _MODEL_MENU, _TOOL_MENU
    if (_MODEL_MENU or _TOOL_MENU) and key == "\x1b":
        _MODEL_MENU = False
        _TOOL_MENU = False
        return
    if isinstance(key, str):
        if key in ("\n", "\r"):
            message = _COMPOSER.strip()
            if message:
                _INPUT_QUEUE.put(message)
                _HISTORY.append(message)
                if len(_HISTORY) > 200:
                    del _HISTORY[0]
                # The queued text also appears in the log, without waiting for
                # the agent to finish its current inference.
                _rows_append((_time_label(), "QUEUED", message, "yellow", False, 0, None))
                _SCROLL = 0
            _COMPOSER, _CURSOR, _HISTORY_INDEX = "", 0, None
        elif key in ("\x7f", "\b", "\x08"):
            if _CURSOR:
                _COMPOSER = _COMPOSER[:_CURSOR-1] + _COMPOSER[_CURSOR:]
                _CURSOR -= 1
        elif key == "\x15":  # Ctrl-U: clear composer
            _COMPOSER, _CURSOR = "", 0
        elif key == "\x01":  # Ctrl-A: start of input
            _CURSOR = 0
        elif key == "\x05":  # Ctrl-E: end of input
            _CURSOR = len(_COMPOSER)
        elif key == "\x0c":  # Ctrl-L: redraw
            _SCREEN.clear()
        elif key.isprintable():
            _COMPOSER = _COMPOSER[:_CURSOR] + key + _COMPOSER[_CURSOR:]
            _CURSOR += 1
    elif key in (curses.KEY_BACKSPACE,):
        if _CURSOR:
            _COMPOSER = _COMPOSER[:_CURSOR-1] + _COMPOSER[_CURSOR:]
            _CURSOR -= 1
    elif key == curses.KEY_DC:
        _COMPOSER = _COMPOSER[:_CURSOR] + _COMPOSER[_CURSOR+1:]
    elif key == curses.KEY_LEFT:
        _CURSOR = max(0, _CURSOR - 1)
    elif key == curses.KEY_RIGHT:
        _CURSOR = min(len(_COMPOSER), _CURSOR + 1)
    elif key == curses.KEY_HOME:
        _CURSOR = 0
    elif key == curses.KEY_END:
        _CURSOR = len(_COMPOSER)
    elif key == curses.KEY_UP:
        if _HISTORY:
            _HISTORY_INDEX = len(_HISTORY) - 1 if _HISTORY_INDEX is None else max(0, _HISTORY_INDEX - 1)
            _COMPOSER = _HISTORY[_HISTORY_INDEX]
            _CURSOR = len(_COMPOSER)
    elif key == curses.KEY_DOWN:
        if _HISTORY_INDEX is not None:
            _HISTORY_INDEX += 1
            if _HISTORY_INDEX >= len(_HISTORY):
                _HISTORY_INDEX = None
                _COMPOSER = ""
            else:
                _COMPOSER = _HISTORY[_HISTORY_INDEX]
            _CURSOR = len(_COMPOSER)
    elif key == curses.KEY_F2:
        _PIN_VISIBLE = not _PIN_VISIBLE
    elif key == curses.KEY_F3:
        _PIN_SCROLL = max(0, _PIN_SCROLL - max(3, _SCREEN.getmaxyx()[0] // 2))
    elif key == curses.KEY_F4:
        _PIN_SCROLL += max(3, _SCREEN.getmaxyx()[0] // 2)
    elif key in (curses.KEY_F5, curses.KEY_F6):
        # Move the divider left/right by five columns, starting from its
        # actual displayed position (which may be clamped by terminal size).
        height, width = _SCREEN.getmaxyx()
        limit = min(width - 1, _MAX_WIDTH)
        layout = _pin_layout(limit)
        if height >= 9 and layout:
            side = layout[3] + 1
            delta = 5 if key == curses.KEY_F5 else -5
            _PIN_DESIRED_WIDTH = max(26, min(limit - 60, side + delta))
    elif key == curses.KEY_PPAGE:
        _SCROLL += max(3, _SCREEN.getmaxyx()[0] - 10)
    elif key == curses.KEY_NPAGE:
        _SCROLL = max(0, _SCROLL - max(3, _SCREEN.getmaxyx()[0] - 10))
    elif key == curses.KEY_RESIZE:
        try:
            curses.update_lines_cols()
        except curses.error:
            pass



def _sel_text():
    """Return selected text (character-level), or ''."""
    if _SEL_START is None or _SEL_END is None:
        return ""
    if _SCREEN is None:
        return ""
    _, width = _SCREEN.getmaxyx()
    limit = min(width - 1, _MAX_WIDTH)
    layout = _pin_layout(limit)
    lw = layout[0] if layout else limit
    visual = _visual_rows(lw - 2)
    sr, sc = _SEL_START
    er, ec = _SEL_END
    if (sr, sc) > (er, ec):
        sr, sc, er, ec = er, ec, sr, sc
    text_parts = []
    for i in range(sr, er + 1):
        if 0 <= i < len(visual):
            body = visual[i][2]
            if i == sr and i == er:
                text_parts.append(body[sc:ec])
            elif i == sr:
                text_parts.append(body[sc:])
            elif i == er:
                text_parts.append(body[:ec])
            else:
                text_parts.append(body)
    return "\n".join(text_parts)


_CLIP_PROC = None
_CLIP_HOLDER = r"""
import sys, tkinter
text = sys.stdin.read()
root = tkinter.Tk()
root.withdraw()
root.clipboard_clear()
root.clipboard_append(text)
root.update()
def check():
    # Exit once another app has taken over the clipboard.
    try:
        if root.clipboard_get() != text:
            root.destroy(); return
    except Exception:
        root.destroy(); return
    root.after(500, check)
root.after(500, check)
root.mainloop()
"""


def _copy_to_clipboard(text):
    """Write *text* to the system clipboard.

    X11/XWayland clipboards are owned by a live window: a short-lived Tk root
    loses the content as soon as it is destroyed, so paste only worked once /
    inside the same app.  Hand the text to a detached holder process that keeps
    ownership until some other program copies something new.
    """
    global _CLIP_PROC
    import shutil, subprocess, sys
    try:
        if _CLIP_PROC is not None and _CLIP_PROC.poll() is None:
            _CLIP_PROC.terminate()
    except Exception:
        pass
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), timeout=2,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except Exception:
                pass
    try:
        _CLIP_PROC = subprocess.Popen([sys.executable, "-c", _CLIP_HOLDER],
                                      stdin=subprocess.PIPE,
                                      stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL,
                                      start_new_session=True)
        _CLIP_PROC.stdin.write(text.encode())
        _CLIP_PROC.stdin.close()
    except Exception:
        pass


_VIS_CACHE = (None, None)              # (key, rows) whole-log wrap cache
_WRAP_CACHE = {}                       # id(row) -> (row, {(width, expanded): chunks})
_WRAP_WIDTHS_KEPT = 8                  # widths remembered per row (resize back-and-forth)
_VIS_LRU = []                          # recent (key, rows) for other widths
_ROWS_GEN = 0                          # bumped on every _ROWS append


def _visual_rows(width):
    """Render event records as colored visual lines, preserving hard breaks.

    Cached: the full list is rebuilt only when _ROWS, _EXPANDED or width
    change, and each record's wrap is memoized so a rebuild after an append
    is cheap. Callers must treat the returned list as read-only.
    """
    global _VIS_CACHE
    key = (width, _ROWS_GEN, len(_ROWS), id(_ROWS[-1]) if _ROWS else 0,
           frozenset(_EXPANDED))
    if _VIS_CACHE[0] == key:
        return _VIS_CACHE[1]
    for _k, _v in _VIS_LRU:
        if _k == key:
            _VIS_CACHE = (key, _v)
            return _v
    rows = []
    body_width = max(6, width - 21)
    seen = {}
    for row in _ROWS:
        stamp, name, message, color, detail, row_id, full_text = row
        expanded = full_text is not None and row_id in _EXPANDED
        hit = _WRAP_CACHE.get(id(row))
        if hit is None or hit[0] is not row:
            hit = (row, {})
        chunks = hit[1].get((body_width, expanded))
        if chunks is None:
            chunks = _wrap(full_text if expanded else message, body_width)
            widths = hit[1]
            if len(widths) >= _WRAP_WIDTHS_KEPT:
                widths.pop(next(iter(widths)))
            widths[(body_width, expanded)] = chunks
        seen[id(row)] = hit
        for i, chunk in enumerate(chunks):
            rows.append((stamp if i == 0 and not detail else "",
                         name if i == 0 else "", chunk, color, detail, i != 0,
                         row_id, full_text))
    _WRAP_CACHE.clear()
    _WRAP_CACHE.update(seen)
    _VIS_CACHE = (key, rows)
    _VIS_LRU.append((key, rows))
    del _VIS_LRU[:-_WRAP_WIDTHS_KEPT]
    return rows


def _tail_visual_rows(width, need):
    """Visual lines for just the newest records, enough to fill `need` lines.

    Used while the panel separator is being dragged, so each frame costs
    O(screen) instead of re-wrapping the whole log at every new width.
    """
    body_width = max(6, width - 21)
    out = []
    for row in reversed(_ROWS):
        stamp, name, message, color, detail, row_id, full_text = row
        expanded = full_text is not None and row_id in _EXPANDED
        chunks = _wrap(full_text if expanded else message, body_width)
        block = [(stamp if i == 0 and not detail else "", name if i == 0 else "",
                  chunk, color, detail, i != 0, row_id, full_text)
                 for i, chunk in enumerate(chunks)]
        out[:0] = block
        if len(out) >= need:
            break
    return out


def _render():
    if not _ACTIVE or _SCREEN is None:
        return
    height, width = _SCREEN.getmaxyx()
    if height < 9 or width < 38:
        _SCREEN.erase()
        _put(0, 0, "ITER · enlarge terminal to at least 38×9", _attr("yellow", True))
        _SCREEN.refresh()
        return
    limit = min(width - 1, _MAX_WIDTH)
    _read_pin_file()
    layout = _pin_layout(limit)
    left_width = layout[0] if layout else limit
    _SCREEN.erase()

    # Header: permanently visible, with contextual inference state.
    _put(0, 1, "◈  I T E R", _attr("pink", True))
    _put(0, 15, "// AUTONOMOUS CONSOLE", _attr("muted"))
    phase = _PHASE
    if phase == "THINKING":
        phase = f"THINKING {time.monotonic() - _PHASE_START:.0f}s"
    phase_color = "violet" if _PHASE == "THINKING" else "green" if _PHASE == "READY" else "yellow"
    _put(0, max(35, limit - len(phase) - 3), phase, _attr(phase_color, True))
    session_x, tool_x, tool_label, model_label = _header_controls(limit)
    _put(1, 2, model_label, _attr("blue"))
    if tool_x is not None:
        _put(1, tool_x, tool_label, _attr("blue"), limit - tool_x)
    if session_x is not None:
        _put(1, session_x, f"SESSION {_SESSION[:8]}", _attr("muted"))
    _put(2, 0, "─" * limit, _attr("cyan"))

    # Log pane: content as well as labels is colored, according to event kind.
    top, bottom = 3, height - 5
    available = bottom - top + 1
    if _PIN_RESIZING:
        # Live separator drag: wrap only the rows that are on screen.
        visual = _tail_visual_rows(left_width - 2, available + max(0, _SCROLL))
    else:
        visual = _visual_rows(left_width - 2)
    max_scroll = max(0, len(visual) - available)
    scroll = min(_SCROLL, max_scroll)
    end = max(0, len(visual) - scroll)
    begin = max(0, end - available)
    for y, (stamp, name, body, color, detail, continuation, _rid, _ftext) in enumerate(visual[begin:end], top):
        _put(y, 1, stamp, _attr("muted"))
        if name:
            marker = "┆" if detail else "◆"
            _put(y, 11, marker, _attr(color, True))
            _put(y, 13, name[:8].ljust(8), _attr(color, True))
        elif continuation:
            _put(y, 11, "│", _attr("muted"))
        # Highlight selected characters with reverse video.
        vis_idx = begin + (y - top)
        body_attr = _attr(color, False)
        if _SEL_START is not None and _SEL_END is not None:
            sr, sc = _SEL_START
            er, ec = _SEL_END
            if (sr, sc) > (er, ec):
                sr, sc, er, ec = er, ec, sr, sc
            max_col = min(len(body), left_width - 23)
            if sr <= vis_idx <= er:
                if vis_idx == sr and vis_idx == er:
                    c1, c2 = min(sc, ec), max(sc, ec)
                    c1 = min(c1, max_col)
                    c2 = min(c2, max_col)
                    _put(y, 22, body[:c1], body_attr, max(1, left_width - 23))
                    if c2 > c1:
                        _put(y, 22 + c1, body[c1:c2], body_attr | curses.A_REVERSE, max(1, left_width - 23 - c1))
                    _put(y, 22 + c2, body[c2:], body_attr, max(1, left_width - 23 - c2))
                elif vis_idx == sr:
                    c1 = min(sc, max_col)
                    _put(y, 22, body[:c1], body_attr, max(1, left_width - 23))
                    _put(y, 22 + c1, body[c1:], body_attr | curses.A_REVERSE, max(1, left_width - 23 - c1))
                elif vis_idx == er:
                    c2 = min(ec, max_col)
                    _put(y, 22, body[:c2], body_attr | curses.A_REVERSE, max(1, left_width - 23))
                    _put(y, 22 + c2, body[c2:], body_attr, max(1, left_width - 23 - c2))
                else:
                    _put(y, 22, body, body_attr | curses.A_REVERSE, max(1, left_width - 23))
            else:
                _put(y, 22, body, body_attr, max(1, left_width - 23))
        else:
            marker_idx = body.find(" … [display clipped")
            if marker_idx >= 0:
                main = body[:marker_idx]
                marker = body[marker_idx:]
                w = _disp_width(main)
                _put(y, 22, main, body_attr, max(1, left_width - 23))
                _put(y, 22 + w, marker, _attr("lime", False), max(1, left_width - 23 - w))
            else:
                _put(y, 22, body, body_attr, max(1, left_width - 23))

    # Native terminal scrollback does not cover curses' fullscreen buffer.
    # Draw a scrollbar that controls this pane's real scroll offset instead.
    if max_scroll:
        thumb_height, thumb_top = _scroll_thumb(len(visual), available, scroll)
        for i in range(available):
            selected = thumb_top <= i < thumb_top + thumb_height
            _put(top + i, left_width - 1, "┃" if selected else "│",
                 _attr("cyan" if selected else "muted"))

    # Right-hand pinned panel, wholly independent of scrolling event rows.
    if layout:
        _, border_x, right_x, right_width = layout
        sep_attr = (_attr("cyan", True) if _PIN_RESIZING
                    else _attr("yellow", True) if _HOVER_SEP else _attr("muted"))
        for y in range(3, bottom + 1):
            _put(y, border_x, "│", sep_attr)
        _put(3, right_x, "◈ PINNED // " + _PIN_TITLE, _attr("cyan", True), right_width)
        _put(4, right_x, (_PIN_TIME or "Awaiting ui_panel"), _attr("muted"), right_width)
        _put(5, right_x, "─" * right_width, _attr("muted"), right_width)
        content_top = 6
        content_bottom = bottom - _slider_rows()
        content_height = max(0, content_bottom - content_top + 1)
        lines = _pin_rows(max(6, right_width - 1))
        max_pin_scroll = max(0, len(lines) - content_height)
        # F3 = up, F4 = down. New panel updates reset scroll to the top.
        pin_scroll = min(_PIN_SCROLL, max_pin_scroll)
        for i, segments in enumerate(lines[pin_scroll:pin_scroll + content_height]):
            x = right_x
            for body, fg, bg, bold, fallback in segments:
                _put(content_top + i, x, body, _sgr_attr(fg, bg, bold, fallback),
                     max(0, right_width - (x - right_x)))
                x += sum(_cw(ch) for ch in body)
        _pb = _pin_sel_bounds()
        if _pb:
            for i, segments in enumerate(lines[pin_scroll:pin_scroll + content_height]):
                _pt = "".join(seg[0] for seg in segments)
                _sp = _pin_row_span(pin_scroll + i, _pt, _pb)
                if _sp:
                    _px = right_x + sum(_cw(ch) for ch in _pt[:_sp[0]])
                    _put(content_top + i, _px, _pt[_sp[0]:_sp[1]], _attr("blue") | curses.A_REVERSE,
                         max(1, right_width - (_px - right_x)))
        if max_pin_scroll:
            progress = f"{pin_scroll + 1}-{min(len(lines), pin_scroll + content_height)}/{len(lines)}"
            _put(content_bottom, max(right_x, limit - len(progress) - 1), progress, _attr("yellow"))
        # Bottom sliders (FAST above DELAY) for main-program variables
        # (click/drag/wheel). Each is hidden when its variable is missing.
        sliders = _active_sliders(bottom)
        if sliders:
            _put(sliders[0][0] - 1, right_x, "─" * right_width, _attr("muted"), right_width)
            bar_x, bar_w = _delay_bar_geometry(right_x, right_width)
        for row, (var, label, lo, hi, _step, unit) in sliders:
            value = _get_var(var)
            _put(row, right_x, label, _attr("light"), right_width)
            shown = max(lo, min(hi, value))
            filled = 1 + round((shown - lo) * (bar_w - 1) / (hi - lo))
            _put(row, bar_x, "■" * filled, _attr("fadeviolet", _SLIDER_DRAG == var), bar_w)
            _put(row, bar_x + filled, "□" * (bar_w - filled), _attr("muted"), bar_w - filled)
            _put(row, bar_x + bar_w, f" {value:>2}{unit}", _attr("light"), 5)

    # Dedicated composer below log: never overwritten by output.
    _put(height-4, 0, "─" * limit, _attr("cyan"))
    _put(height-3, 2, "MESSAGE  ❯", _attr("cyan", True))
    _put(height-3, 17, "Enter send · ↑↓ history · PgUp/Dn logs · Panel: F2 toggle, F3/4 scroll, F5/6 resize · Right-click copy/paste",
         _attr("muted"), max(1, limit - 17))
    _put(height-2, 2, "❯", _attr("yellow", True))
    composer_width = max(1, limit - 6)
    start = 0
    # Horizontal scrolling keeps the insertion cursor visible.
    while sum(_cw(c) for c in _COMPOSER[start:_CURSOR]) > composer_width - 1:
        start += 1
    shown = _take_width(_COMPOSER[start:], composer_width)
    _put(height-2, 5, shown, _attr("yellow", True), composer_width)
    if not _COMPOSER:
        _put(height-2, 5, "Type while Iter runs…", _attr("muted"), composer_width)
    cursor_x = 5 + sum(_cw(c) for c in _COMPOSER[start:_CURSOR])
    _put(height-1, 2, f"● ONLINE  |  {len(_INPUT_QUEUE.queue)} pending",
         _attr("green"))
    if scroll:
        _put(height-1, max(30, limit - 20), f"↑ {scroll} lines above", _attr("yellow"))
    else:
        _put(height-1, max(30, limit - 21), _time_label(), _attr("muted"))
    if _MODEL_MENU and _model_menu_enabled():
        opts = _model_options()
        w = min(limit - 4, max(len(o) for o in opts) + 6)
        _put(2, 2, "┌" + "─" * (w - 2) + "┐", _attr("muted"), w)
        for i, o in enumerate(opts):
            mark = "●" if o == _MODEL else " "
            _put(3 + i, 2, "│" + f" {mark} {o}".ljust(w - 2)[:w - 2] + "│", _attr("light", o == _MODEL), w)
        _put(3 + len(opts), 2, "└" + "─" * (w - 2) + "┘", _attr("muted"), w)
    if _TOOL_MENU and tool_x is not None:
        llm = sys.modules.get("utils")
        cur = getattr(llm, "TOOL_CHOICE", None)
        w = _tool_menu_width()
        _put(2, tool_x, "┌" + "─" * (w - 2) + "┐", _attr("muted"), w)
        for i, o in enumerate(_TOOL_CHOICES):
            mark = "●" if o == cur else " "
            _put(3 + i, tool_x, "│" + f" {mark} {o}".ljust(w - 2)[:w - 2] + "│", _attr("light", o == cur), w)
        _put(3 + len(_TOOL_CHOICES), tool_x, "└" + "─" * (w - 2) + "┘", _attr("muted"), w)
    try:
        _SCREEN.move(height-2, min(cursor_x, limit - 1))
    except curses.error:
        pass
    _SCREEN.refresh()


def _append(label, message, color="muted", detail=False, full_text=None):
    global _SCROLL, _ROW_COUNTER
    message = _clean(message)
    with _LOCK:
        if _ACTIVE and _SCROLL > 0 and _SCREEN is not None:
            _, width = _SCREEN.getmaxyx()
            limit = min(width - 1, _MAX_WIDTH)
            layout = _pin_layout(limit)
            left_width = layout[0] if layout else limit
            _SCROLL += len(_wrap(message, max(6, left_width - 23)))
        _ROW_COUNTER += 1
        _rows_append((_time_label(), str(label).upper(), message, color, detail, _ROW_COUNTER, full_text))
        if _ACTIVE:
            _render()
        else:
            _print_event(label, message, color, detail)



def _append_clipped(label, message, maximum, color, detail=False):
    """Append a clipped row, keeping the full text for click-to-expand."""
    clipped = _clip(message, maximum)
    _append(label, clipped, color, detail,
            full_text=str(message) if "display clipped" in clipped else None)


def _print_event(label, message, color, detail=False):
    """Streaming fallback for non-interactive terminals and redirected stdout."""
    width = min(_MAX_WIDTH, max(40, shutil.get_terminal_size(fallback=(100, 24)).columns))
    prefix = (" " * 12 if detail else f"{_time_label()}  ") + f"{label.upper():<9} "
    for index, part in enumerate(_wrap(message, width - len(prefix) - 1)):
        leader = prefix if index == 0 else " " * len(prefix)
        marker_idx = part.find(" … [display clipped")
        if marker_idx >= 0:
            main = part[:marker_idx]
            marker = part[marker_idx:]
            sys.stdout.write(_style(leader + main, color, bold=False))
            sys.stdout.write(_style(marker, "lime", bold=False) + "\n")
        else:
            sys.stdout.write(_style(leader + part, color, bold=False) + "\n")
    sys.stdout.flush()


def _phase(phase):
    global _PHASE, _PHASE_START
    with _LOCK:
        _PHASE = phase
        _PHASE_START = time.monotonic()


def header(model, session_id, history_count):
    global _MODEL, _SESSION
    _MODEL, _SESSION = str(model), str(session_id)
    with _LOCK:
        _read_pin_file(force=True)
        if _init_curses():
            _rows_append((_time_label(), "SYSTEM", f"Ready · {history_count} history messages · input active", "cyan", False, 0, None))
            _render()
        else:
            _print_event("ITER", f"{model} · session {str(session_id)[:8]} · {history_count} messages", "cyan")
            _print_event("NOTICE", "Classic streaming mode (no fixed input bar)", "yellow")


def tool_call(name, args, ret, failed):
    if name == "send":
        _append("SEND", name, "cyan")
        msg = _send_message(args)
        if msg is not None:
            clipped = _clip(msg, TERMINAL_SEND_CHARS)
            _append("MESSAGE", clipped, "cyan", True,
                    full_text=str(msg) if "display clipped" in clipped else None)
    else:
        _append("TOOL", name, "pink")
        args_full = _arguments_display(name, args)
        args_clipped = _clip(args_full, TERMINAL_ARGS_CHARS)
        _append("ARGS", args_clipped, "violet", True,
                full_text=args_full if "display clipped" in args_clipped else None)
    if ret is not None and str(ret) not in ("", "None"):
        clipped = _clip(ret, TERMINAL_RESULT_CHARS)
        _append("ERROR" if failed else "RESULT", clipped,
                "red" if failed else "green", True,
                full_text=str(ret) if "display clipped" in clipped else None)
    elif failed:
        _append("ERROR", "Tool failed", "red", True)


def llm_start():
    _phase("THINKING")
    _append("INFER", "Generating tool calls", "violet")


def llm_complete(duration, response):
    _phase("READY")
    usage = getattr(response, "usage", None)
    tokens = ""
    if usage is not None:
        in_tokens = getattr(usage, "prompt_tokens", None)
        out_tokens = getattr(usage, "completion_tokens", None)
        if in_tokens is not None or out_tokens is not None:
            tokens = f" · tokens {in_tokens or '?'} → {out_tokens or '?'}"
    first_token = getattr(response, "first_token_seconds", None)
    if first_token is not None:
        tokens += f" · first token {first_token:.1f}s"
    try:
        calls = len(response.choices[0].message.tool_calls or [])
    except (AttributeError, IndexError, TypeError):
        calls = 0
    _append("LLM ✓", f"{duration:.1f}s{tokens} · {calls} tool call(s)", "blue")


def wait(seconds):
    _phase("WAITING")
    _append("STANDBY", f"Checking for input for up to {seconds}s", "muted")


def incoming(message):
    _phase("READY")
    _append_clipped("INPUT", message, TERMINAL_INPUT_CHARS, "cyan")


def status(message):
    _append_clipped("STATUS", message, TERMINAL_INPUT_CHARS, "muted")


def warning(label, message):
    _append_clipped(label, message, TERMINAL_INPUT_CHARS, "yellow")


def error(label, message):
    _append_clipped(label, message, TERMINAL_RESULT_CHARS, "red")


def failure(message):
    _phase("ERROR")
    _append_clipped("FAILURE", message, TERMINAL_RESULT_CHARS, "red")


def retry(message):
    _append_clipped("RETRY", message, TERMINAL_RESULT_CHARS, "yellow")


def stopped():
    _append("OFFLINE", "Iter stopped", "muted")
    _restore_terminal()
    sys.stdout.write("\nIter stopped!\n")
    sys.stdout.flush()
