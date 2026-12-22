"""Interactive ChatGPT account management for Iter."""

import argparse
from contextlib import contextmanager
import os
import uuid

import tui


@contextmanager
def checked():
    """End the run on plan errors instead of retrying indefinitely in Iter's loop."""
    try:
        from chatgpt_auth import ChatGPTError
        yield
    except ModuleNotFoundError as exc:
        raise SystemExit(f"Missing {exc.name}. Install with 'python3 -m pip install -r requirements-chatgpt.txt'.") from None
    except (ChatGPTError, OSError) as exc:
        if tui.terminal_ui_active():
            tui.stopped()
        raise SystemExit(str(exc)) from None


def command():
    parser = argparse.ArgumentParser(description="Manage the ChatGPT account used by Iter.")
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login", help="Continue with ChatGPT")
    login.add_argument("--no-browser", action="store_true", help="print the URL without opening it")
    login.add_argument("--port", type=int, default=1455, help="loopback callback port (0 chooses a free port)")
    commands.add_parser("status", help="show the local ChatGPT profile and plan grant")
    commands.add_parser("models", help="list available ChatGPT model IDs")
    commands.add_parser("logout", help="revoke the current profile's refresh token and remove local tokens")
    args = parser.parse_args()

    with checked():
        from chatgpt_auth import Account, PLAN, USAGE
        account = Account()
        if args.command == "login":
            if not 0 <= args.port <= 65535:
                parser.error("--port must be between 0 and 65535")
            account.login(port=args.port, browser=not args.no_browser)
            print("Iter can use your ChatGPT plan. Start with LLM_BACKEND=chatgpt and set LLM_MODEL.")
        elif args.command == "logout":
            account.logout()
            print(f"Signed out of ChatGPT profile {account.profile}.")
            return
        elif args.command == "models":
            from chatgpt_provider import ChatGPT
            client = ChatGPT(account, str(uuid.uuid4()), timeout=30)
            for model in client.models():
                print(model)
            return
        record = account.read()
        session = record.get("session")
        print(f"ChatGPT profile {account.profile}")
        if not session:
            print("Signed out. Run 'python3 chatgpt_cli.py login'.")
            return
        if record.get("email"):
            print(record["email"])
        print("Plan access granted." if PLAN in session["scope"].split() else "Plan access disabled.")
        print(f"Manage usage at {USAGE}")


def connect(session_id, timeout, model, backup):
    with checked():
        from chatgpt_auth import Account
        from chatgpt_provider import ChatGPT
        if not model or any("/" in m or "#" in m or any(c.isspace() for c in m) for m in (model, backup)):
            raise SystemExit("Set LLM_MODEL to a plain ChatGPT model ID from 'python3 chatgpt_cli.py models'. "
                             "Use the same format for LLM_BACKUP_MODEL.")
        return ChatGPT(Account(), session_id, timeout, os.getenv("REASONING_EFFORT") or None)


if __name__ == "__main__":
    command()
