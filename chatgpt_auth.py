"""Local Sign in with ChatGPT for Iter. Only the parent process needs this module."""

import base64
import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import jwt
from filelock import FileLock

ISSUER = "https://auth.openai.com"
RESOURCE = "https://api.openai.com/v1"
USAGE = "https://chatgpt.com/settings/usage"
REGISTER = "dynamic_agent_client"
PLAN = "chatgpt.tokens.use.direct"
SCOPES = f"openid profile email offline_access resource.invoke {PLAN}"
REVOKED = {"invalid_grant", "invalid_refresh_token", "token_expired", "refresh_token_expired",
           "refresh_token_invalidated", "refresh_token_reused"}


class ChatGPTError(Exception):
    """Safe to display. Never include raw token responses or authorization headers."""


class RetryableChatGPTError(ChatGPTError):
    """A service failure that can be retried after releasing the profile lock."""


def _write(path, value):
    # A rotating refresh token and its replacement access token must change together.
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _callback(params, port, browser):
    result = {}

    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass  # The request URL contains the authorization code.

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query, keep_blank_values=True)
            if (url.path != "/auth/callback" or query.get("state") != [params["state"]]
                    or any(len(values) != 1 for values in query.values())):
                self.send_error(400)
                return
            result.update({key: values[0] for key, values in query.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Return to Iter to finish signing in. You can close this tab.")

    with HTTPServer(("127.0.0.1", port), Handler) as server:
        params["redirect_uri"] = f"http://127.0.0.1:{server.server_port}/auth/callback"
        url = f"{ISSUER}/api/accounts/authorize?{urlencode(params)}"
        print(f"Continue with ChatGPT in your browser to authorize Iter.\n{url}", flush=True)
        if browser:
            webbrowser.open(url)
        server.timeout = 1
        deadline = time.monotonic() + 600
        while not result and time.monotonic() < deadline:
            server.handle_request()
    if not result:
        raise ChatGPTError("Timed out waiting for the sign-in callback.")
    if "error" in result or not result.get("code"):
        raise ChatGPTError("ChatGPT sign-in was declined or incomplete.")
    return result


def _identity(token, client_id, nonce):
    if not isinstance(token, str) or not token:
        raise ChatGPTError("Missing ChatGPT ID token.")
    try:
        keys = jwt.PyJWKClient(f"{ISSUER}/.well-known/jwks.json", timeout=30)
        key = keys.get_signing_key_from_jwt(token)
        claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=client_id, issuer=ISSUER,
                            options={"require": ["exp", "sub", "nonce"]})
    except (jwt.PyJWTError, TypeError, ValueError, OSError):
        raise ChatGPTError("Could not verify the ChatGPT ID token.") from None
    if claims["nonce"] != nonce or not claims["sub"]:
        raise ChatGPTError("Invalid ChatGPT sign-in identity or nonce.")
    return claims


def _post(endpoint, **fields):
    try:
        return httpx.post(f"{ISSUER}/api/accounts/oauth/{endpoint}", data=fields, timeout=30)
    except httpx.HTTPError:
        raise RetryableChatGPTError("Cannot reach ChatGPT authentication. Check your network and try again.") from None


def _tokens(client_id, **fields):
    response = _post("token", client_id=client_id, resource=RESOURCE, **fields)
    failure = ChatGPTError if response.status_code in (400, 401, 403) else RetryableChatGPTError
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise failure(f"Invalid ChatGPT token response (HTTP {response.status_code}).")
    if not response.is_success or "error" in data:
        if fields["grant_type"] == "refresh_token" and str(data.get("error")) in REVOKED:
            return None
        raise failure(f"ChatGPT token exchange failed (HTTP {response.status_code}).")
    if (not isinstance(data.get("expires_in"), int) or data["expires_in"] <= 0
            or not isinstance(data.get("access_token"), str) or not data["access_token"]
            or (data.get("refresh_token") is not None and not isinstance(data["refresh_token"], str))
            or not isinstance(data.get("scope", ""), str)
            or str(data.get("token_type", "")).lower() != "bearer"):
        raise RetryableChatGPTError("ChatGPT returned incomplete credentials.")
    return data


def _session(token, previous=None):
    previous = previous or {}
    return {
        "access_token": token["access_token"],
        "refresh_token": token.get("refresh_token") or previous.get("refresh_token"),
        "id_token": token.get("id_token") or previous.get("id_token"),
        "scope": token.get("scope", previous.get("scope", "")),
        "expires_at": time.time() + token["expires_in"],
    }


class Account:
    """Each local profile owns one workspace registration, including after logout."""

    def __init__(self):
        root = Path(os.getenv("ITER_CHATGPT_HOME") or "~/.config/iter").expanduser()
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.profile = os.getenv("ITER_CHATGPT_PROFILE", "default")
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", self.profile):
            raise ChatGPTError("ITER_CHATGPT_PROFILE must contain only letters, digits, _ or -.")
        self.path = root / f"{self.profile}.json"
        self.lock = FileLock(str(self.path.with_suffix(".lock")), timeout=45)

    def _host_id(self):
        path = self.path.parent / "host-id"
        with FileLock(str(path.parent / ".host-id.lock"), timeout=10):
            if not path.exists():
                _write(path, uuid.uuid4().urn)
            try:
                host_id = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(host_id, str) and uuid.UUID(host_id).urn == host_id:
                    return host_id
            except ValueError:
                pass
            raise ChatGPTError(f"Invalid ChatGPT host ID in {path}.")

    def read(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except ValueError:
            raise ChatGPTError(f"Invalid ChatGPT profile {self.profile}.") from None
        if (not isinstance(data, dict) or not isinstance(data.get("client_id"), str)
                or data["client_id"] in ("", REGISTER) or not isinstance(data.get("session", {}), dict)
                or ("session" in data and not isinstance(data["session"].get("scope"), str))):
            raise ChatGPTError(f"Invalid ChatGPT profile {self.profile}.")
        return data

    def login(self, *, port=1455, browser=True):
        with self.lock:
            account = self.read()
            verifier = secrets.token_urlsafe(48)
            digest = hashlib.sha256(verifier.encode()).digest()
            params = {
                "client_id": account.get("client_id", REGISTER), "ext_agent_host_id": self._host_id(),
                "response_type": "code", "resource": RESOURCE, "scope": SCOPES,
                "state": secrets.token_urlsafe(32), "nonce": secrets.token_urlsafe(32),
                "code_challenge_method": "S256",
                "code_challenge": base64.urlsafe_b64encode(digest).decode().rstrip("="),
            }
            if not account:
                params["agent_name_hint"] = "Iter"
            elif "session" in account and PLAN not in account["session"]["scope"].split():
                params["prompt"] = "consent"
            result = _callback(params, port, browser)
            issued = result.get("client_id", account.get("client_id"))
            if not issued or issued == REGISTER or (account and issued != account["client_id"]):
                raise ChatGPTError("Missing or unexpected OAuth client ID.")
            if not account:
                account["client_id"] = issued
                _write(self.path, account)  # Reuse the registration even if the code expires.
            token = _tokens(issued, grant_type="authorization_code", code=result["code"],
                            code_verifier=verifier, redirect_uri=params["redirect_uri"])
            claims = _identity(token.get("id_token"), issued, params["nonce"])
            if account.get("subject", claims["sub"]) != claims["sub"]:
                raise ChatGPTError("This profile belongs to another account. Select a new ITER_CHATGPT_PROFILE.")
            account.update(subject=claims["sub"], email=claims.get("email"), session=_session(token))
            _write(self.path, account)
            self._check_plan(account["session"])

    @staticmethod
    def _check_plan(session):
        if not session:
            raise ChatGPTError("Sign in first with 'python3 chatgpt_cli.py login'.")
        if (not isinstance(session.get("expires_at"), (int, float))
                or not isinstance(session.get("access_token"), str) or not session["access_token"]):
            raise ChatGPTError("Invalid ChatGPT session. Run 'python3 chatgpt_cli.py login'.")
        if PLAN not in session["scope"].split():
            raise ChatGPTError("Run 'python3 chatgpt_cli.py login' and allow Iter to use your ChatGPT plan.")
        if not isinstance(session.get("refresh_token"), str) or not session["refresh_token"]:
            raise ChatGPTError("Missing refresh token. Run 'python3 chatgpt_cli.py login' again.")

    def access_token(self, *, rejected=None, refresh=True):
        # Re-read under the lock. Another process may have already refreshed this token.
        with self.lock:
            account = self.read()
            session = account.get("session")
            self._check_plan(session)
            if refresh and (session["expires_at"] <= time.time() + 120 or session["access_token"] == rejected):
                token = _tokens(account["client_id"], grant_type="refresh_token",
                                refresh_token=session["refresh_token"])
                if token is None:
                    del account["session"]
                    _write(self.path, account)
                    raise ChatGPTError("ChatGPT session expired or revoked. Run 'python3 chatgpt_cli.py login'.")
                session = account["session"] = _session(token, session)
                _write(self.path, account)
                self._check_plan(session)
            return session["access_token"]

    def logout(self):
        with self.lock:
            account = self.read()
            session = account.pop("session", None)
            if session:
                if session.get("refresh_token"):
                    response = _post("revoke", client_id=account["client_id"],
                                     token=session["refresh_token"], token_type_hint="refresh_token")
                    if not response.is_success:
                        raise ChatGPTError("Could not revoke ChatGPT access. Retry logout or disconnect in ChatGPT settings.")
                _write(self.path, account)
