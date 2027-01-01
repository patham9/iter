"""Background shell jobs. send starts immediately, tools/shell.py waits briefly.
The oldest active background job is evicted when the K slots are full.
"""
import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

K = int(os.getenv("SHELL_MAX_JOBS", "4"))
TIMEOUT = int(os.getenv("SHELL_TIMEOUT", "3600"))
MAXOUT = int(os.getenv("MAX_TOOL_OUTPUT_CHARS", "100000"))
if K < 1 or TIMEOUT < 1 or MAXOUT < 2:
    raise ValueError("SHELL_MAX_JOBS and SHELL_TIMEOUT must be positive, SHELL_MAX_OUTPUT_CHARS must be at least 2")

RUNTIME = Path(__file__).resolve().parent / ".runtime" / "shell"
INBOX = RUNTIME / "inbox"
RUNNING = RUNTIME / "active"

def _post(text):
    INBOX.mkdir(parents=True, exist_ok=True)
    name = f"{time.time_ns()}-{os.getpid()}"
    tmp = INBOX / ("." + name)
    tmp.write_text(text)
    tmp.rename(INBOX / name)

def _admit(jid):
    # Only workers signal their own children. No persisted PID is trusted.
    RUNNING.mkdir(parents=True, exist_ok=True)
    with (RUNTIME / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        jobs = []
        for path in sorted(RUNNING.glob("[0-9]*")):
            try:
                with path.open() as job:
                    try:
                        fcntl.flock(job, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        jobs.append(path)
                    else:
                        path.unlink()  # stale worker
            except FileNotFoundError:
                pass
        for oldest in jobs[:max(0, len(jobs) - K + 1)]:
            try:
                with oldest.open() as victim:
                    oldest.unlink(missing_ok=True)
                    # Wait for the worker to stop its group before reusing the slot.
                    deadline = time.monotonic() + 1
                    while True:
                        try:
                            fcntl.flock(victim, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            if time.monotonic() >= deadline:
                                raise RuntimeError("Evicted worker did not stop")
                            time.sleep(0.01)
            except FileNotFoundError:
                pass
        slot = (RUNNING / f"{time.monotonic_ns():020d}-{jid}").open("x")
        fcntl.flock(slot, fcntl.LOCK_EX)
        return slot

def _start(cmd, wait):
    # The worker sends exactly one reply over stdout and owns the command
    # until completion, even after the dynamic invocation has exited.
    worker = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--run"],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True,
                              text=True)
    with worker.stdin, worker.stdout:
        worker.stdin.write(json.dumps([cmd, wait]) + "\n")
        worker.stdin.close()
        reply = worker.stdout.readline()
    if not reply:
        raise RuntimeError("Shell worker exited without a reply")
    return json.loads(reply)

def send(content):
    reply = _start(content.strip(), 0)
    if reply.startswith("ERROR"):
        raise RuntimeError(reply)
    return reply

def receive():
    out = []
    for f in sorted(INBOX.glob("[0-9]*")):
        try:
            text = f.read_text()
            f.unlink()
            out.append(text)
        except FileNotFoundError:
            pass
    return {"message": "\n".join(out), "user_task": False}

def _stop(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()

def _output(stream, limit):
    stream.seek(0)
    if not limit:
        return stream.read().decode(errors="replace")
    size = os.fstat(stream.fileno()).st_size
    if size <= limit:
        return stream.read().decode(errors="replace")
    half = limit // 2
    head = stream.read(half)
    stream.seek(-half, os.SEEK_END)
    return (head + f"\n[... {size-2*half} bytes cut ...]\n".encode()
            + stream.read()).decode(errors="replace")

def _run(cmd, wait):
    jid = str(time.time_ns())
    start = time.monotonic()
    slot = proc = None
    code = -1
    try:
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            if not wait:
                slot = _admit(jid)
            proc = subprocess.Popen(cmd, shell=True, start_new_session=True,
                                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr)
            if wait:
                try:
                    proc.wait(timeout=min(wait, TIMEOUT))
                except subprocess.TimeoutExpired:
                    pass
                else:
                    print(json.dumps("SUCCESS, RETURN: " + _output(stdout, None)
                                     + _output(stderr, None)), flush=True)
                    return
                slot = _admit(jid)
            print(json.dumps(f"DEFERRED job {jid}. Result will arrive through [shell]."),
                  flush=True)
            while True:
                left = TIMEOUT - (time.monotonic() - start)
                if not os.path.exists(slot.name):
                    result = "EVICTED (oldest background job)"
                    break
                if left <= 0:
                    result = f"TIMEOUT after {TIMEOUT}s"
                    break
                try:
                    code = proc.wait(timeout=min(left, 0.1))
                except subprocess.TimeoutExpired:
                    continue
                out, err = _output(stdout, 4 * MAXOUT), _output(stderr, 4 * MAXOUT)
                result = (out + ("\n[stderr] " + err if err else "")).strip()
                if len(result) > MAXOUT:
                    h = MAXOUT // 2
                    result = result[:h] + "\n[...]\n" + result[h-MAXOUT:]
                break
    except Exception as exc:
        result = f"ERROR {type(exc).__name__}: {exc}"
        if proc is None or slot is None:
            print(json.dumps(result), flush=True)
            return
    finally:
        if proc is not None and proc.returncode is None:
            _stop(proc)
        if slot is not None:
            Path(slot.name).unlink(missing_ok=True)
            slot.close()
    elapsed = time.monotonic() - start
    _post(f"(job: {jid}, input: {cmd!r}, exit: {code}, {elapsed:.1f}s, result: {result})")

if __name__ == "__main__" and sys.argv[1:] == ["--run"]:
    _run(*json.loads(sys.stdin.readline()))
