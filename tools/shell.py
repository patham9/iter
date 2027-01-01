import os
import runpy
from pathlib import Path

DESCRIPTION = ("Execute a shell command. Slow commands continue in the background "
               "and report through [shell]. Do not retry a deferred command.")
SYNC_WAIT = float(os.getenv("SHELL_SYNC_WAIT", "180"))
if not 0 <= SYNC_WAIT < float("inf"):
    raise ValueError("SHELL_SYNC_WAIT must be finite and nonnegative")

def run(cmd):
    channel = Path(__file__).resolve().parents[1] / "channels" / "shell.py"
    return runpy.run_path(str(channel))["_start"](cmd, SYNC_WAIT)
