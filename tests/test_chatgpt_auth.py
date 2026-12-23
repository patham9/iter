import base64
import hashlib
import http.client
import io
import json
import multiprocessing
import os
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

import chatgpt_auth as auth


def token(**overrides):
    data = dict(access_token="access", refresh_token="refresh", expires_in=3600,
                scope=auth.SCOPES, token_type="Bearer")
    return httpx.Response(200, json={**data, **overrides})


def refresh_worker(start):
    def rotate(endpoint, **form):
        assert endpoint == "token" and form["refresh_token"] == "refresh"
        time.sleep(0.1)
        return token(access_token="new", refresh_token="rotated")

    with patch.object(auth, "_post", rotate):
        start.wait(5)
        assert auth.Account().access_token() == "new"


class Authentication(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, ITER_CHATGPT_HOME=tmp.name, ITER_CHATGPT_PROFILE="test")
        env.start()
        self.addCleanup(env.stop)
        self.account = auth.Account()

    def save_session(self, **overrides):
        session = auth._session(token().json())
        session.update(overrides)
        auth._write(self.account.path, dict(client_id="issued", subject="alice", session=session))

    def test_loopback_registration_and_reauthorization(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        requests = []
        statuses = []
        workers = []

        def visit(url):
            params = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            requests.append(params)
            callback = urlsplit(params["redirect_uri"])
            self.assertEqual(callback.hostname, "127.0.0.1")
            self.assertEqual(callback.path, "/auth/callback")
            def browser():
                for state in ("incorrect", params["state"]):
                    connection = http.client.HTTPConnection(callback.hostname, callback.port, timeout=5)
                    query = f"?state={state}&code=code"
                    if params["client_id"] == auth.REGISTER:
                        query += "&client_id=issued"
                    connection.request("GET", callback.path + query)
                    statuses.append(connection.getresponse().status)
                    connection.close()
            thread = threading.Thread(target=browser)
            workers.append(thread)
            thread.start()

        def exchange(endpoint, **form):
            params = requests[-1]
            self.assertEqual(endpoint, "token")
            self.assertEqual(form["client_id"], "issued")
            self.assertEqual(form["resource"], auth.RESOURCE)
            self.assertEqual(form["redirect_uri"], params["redirect_uri"])
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            self.assertEqual(params["code_challenge"], base64.urlsafe_b64encode(digest).decode().rstrip("="))
            claims = dict(sub="alice", iss=auth.ISSUER, aud="issued", nonce=params["nonce"], exp=time.time()+60)
            return token(id_token=jwt.encode(claims, key, algorithm="RS256", headers={"kid": "test"}))

        with patch.object(auth.webbrowser, "open", visit), patch.object(auth, "_post", exchange), \
             patch.object(jwt, "PyJWKClient") as keys, patch("sys.stdout", new_callable=io.StringIO):
            keys.return_value.get_signing_key_from_jwt.return_value.key = key.public_key()
            for _ in range(2):
                self.account.login(port=0)
                workers[-1].join(5)
            self.assertEqual(statuses, [400, 200, 400, 200])
        first, second = requests
        self.assertEqual(first["client_id"], auth.REGISTER)
        self.assertEqual(first["agent_name_hint"], "Iter")
        self.assertEqual(first["ext_agent_host_id"], second["ext_agent_host_id"])
        self.assertNotEqual(first["nonce"], second["nonce"])
        self.assertEqual(second["client_id"], "issued")
        self.assertNotIn("agent_name_hint", second)
        self.assertEqual(self.account.access_token(), "access")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.account.path.stat().st_mode), 0o600)

    def test_signed_id_token_validation(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        claims = dict(sub="alice", iss=auth.ISSUER, aud="issued", nonce="ok", exp=time.time()+60)
        with patch.object(jwt, "PyJWKClient") as keys:
            result = keys.return_value.get_signing_key_from_jwt.return_value
            result.key = key.public_key()
            for change in ({"aud": "other"}, {"iss": "other"}, {"exp": 1}, {"nonce": "other"}):
                signed = jwt.encode({**claims, **change}, key, algorithm="RS256")
                with self.assertRaises(auth.ChatGPTError):
                    auth._identity(signed, "issued", "ok")
            result.key = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
            with self.assertRaises(auth.ChatGPTError):
                auth._identity(jwt.encode(claims, key, algorithm="RS256"), "issued", "ok")

    def test_missing_consent_and_profile_isolation(self):
        self.save_session(scope="openid profile")
        with self.assertRaisesRegex(auth.ChatGPTError, "allow Iter"):
            self.account.access_token()
        with patch.dict(os.environ, ITER_CHATGPT_PROFILE="work"):
            with self.assertRaisesRegex(auth.ChatGPTError, "login"):
                auth.Account().access_token()

    def test_host_id_and_profile_locks_are_distinct(self):
        with patch.dict(os.environ, ITER_CHATGPT_PROFILE="host-id"):
            other = auth.Account()
            with other.lock:
                self.assertEqual(other._host_id(), self.account._host_id())

    def test_malformed_profile_is_not_used_or_overwritten(self):
        self.account.path.write_text('{"client_id":"issued","session":{"access_token":"private"}}')
        with self.assertRaisesRegex(auth.ChatGPTError, "Invalid ChatGPT profile"):
            self.account.access_token()
        self.assertIn("private", self.account.path.read_text())

    def test_different_identity_does_not_replace_active_session(self):
        self.save_session()
        original = self.account.read()
        def callback(params, port, browser):
            params["redirect_uri"] = "http://127.0.0.1:1455/auth/callback"
            return {"code": "code"}
        with patch.object(auth, "_callback", callback), patch.object(auth, "_post", return_value=token()), \
             patch.object(auth, "_identity", return_value={"sub": "bob"}):
            with self.assertRaisesRegex(auth.ChatGPTError, "another account"):
                self.account.login()
        self.assertEqual(self.account.read(), original)

    def test_concurrent_refresh_rotates_only_once(self):
        self.save_session(expires_at=0)
        ctx = multiprocessing.get_context("spawn")
        start = ctx.Event()
        processes = [ctx.Process(target=refresh_worker, args=(start,)) for _ in range(2)]
        for p in processes:
            p.start()
        start.set()
        for p in processes:
            p.join(10)
            self.assertEqual(p.exitcode, 0)
        self.assertEqual(self.account.read()["session"]["refresh_token"], "rotated")
        self.assertEqual(self.account.access_token(rejected="access"), "new")

    def test_network_failure_preserves_session_and_revoked_refresh_clears_it(self):
        self.save_session(expires_at=0)
        with patch.object(auth.httpx, "post", side_effect=httpx.ConnectError("private")):
            with self.assertRaises(auth.ChatGPTError) as failure:
                self.account.access_token()
        self.assertNotIn("private", str(failure.exception))
        self.assertIn("session", self.account.read())
        with patch.object(auth, "_post", return_value=httpx.Response(400, json={"error": "invalid_grant"})):
            with self.assertRaisesRegex(auth.ChatGPTError, "revoked"):
                self.account.access_token()
        self.assertEqual(self.account.read(), {"client_id": "issued", "subject": "alice"})

    def test_expired_token_refresh_recovers_before_inference(self):
        from chatgpt_provider import ChatGPT

        self.save_session(expires_at=0)
        event = {"type": "response.completed", "response": {"id": "resp", "model": "demo", "output": []}}

        def infer(request):
            self.assertEqual(request.headers["Authorization"], "Bearer fresh")
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  content=f"data: {json.dumps(event)}\n\n")

        delays = []

        def wait(seconds):
            self.assertFalse(self.account.lock.is_locked)
            self.assertEqual(self.account.read()["session"]["refresh_token"], "refresh")
            delays.append(seconds)
            self.assertLessEqual(len(delays), 3)

        responses = [httpx.ConnectError("private"), httpx.Response(503), token(refresh_token={"bad": True}),
                     token(access_token="fresh", refresh_token="rotated")]
        with httpx.Client(transport=httpx.MockTransport(infer)) as http, \
             patch.object(auth.httpx, "post", side_effect=responses) as post, \
             patch("chatgpt_provider.time.sleep", wait), patch("sys.stderr", new_callable=io.StringIO) as log:
            client = ChatGPT(self.account, "session", http_client=http)
            post.assert_not_called()
            client.complete("demo", "", messages=[], tools=[], tool_choice="auto")
        self.assertEqual(delays, [1, 2, 4])
        self.assertEqual(self.account.read()["session"]["refresh_token"], "rotated")
        self.assertNotIn("private", log.getvalue())

    def test_logout_revokes_and_retains_registration(self):
        self.save_session()
        with patch.object(auth, "_post", return_value=httpx.Response(200)) as post:
            self.account.logout()
        post.assert_called_once_with("revoke", client_id="issued", token="refresh", token_type_hint="refresh_token")
        self.assertNotIn("session", self.account.read())
        self.assertEqual(self.account.read()["client_id"], "issued")
