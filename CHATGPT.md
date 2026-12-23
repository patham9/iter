# Use Iter with a ChatGPT plan

[Sign in with ChatGPT](https://developers.openai.com/siwc/token-sharing-open-source)
lets eligible accounts authorize Iter to use their plan. Requests count toward
your [ChatGPT usage](https://chatgpt.com/settings/usage). Signing in leaves
Iter's default OpenAI-compatible backend unchanged.

## Sign in

From the Iter checkout, install the optional dependencies and authorize the
account and workspace you want to use. Grant plan access when prompted.

```sh
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements-chatgpt.txt
python3 chatgpt_cli.py login
python3 chatgpt_cli.py status
python3 chatgpt_cli.py models
```

The account commands run separately from the agent. `status` reads the local
profile and `models` fetches the available model IDs.

For SSH, forward the callback port with `ssh -L 1455:127.0.0.1:1455 HOST`.
Run `python3 chatgpt_cli.py login --no-browser --port 1455` on the remote host
and open the printed URL in your local browser.

## Run Iter

Replace `MODEL_ID` with a plain ID printed by `models`.

```sh
LLM_BACKEND=chatgpt LLM_MODEL=MODEL_ID python3 iter.py
```

This selects the subscription for one invocation. `LLM_PROVIDER` and
`LLM_BACKUP_PROVIDER` keep their usual routing meaning on the default backend.
Setting either variable alone always leaves the backend unchanged.

**Iter runs continuously.** It can make requests while idle. Press `Ctrl+C` to
stop it. Iter reuses local history, memory and tools across runs. Use separate
checkouts if you want to keep conversations apart.

- `REASONING_EFFORT` sets an optional effort supported by the model.
- `LLM_BACKUP_MODEL` can select another model on the same plan after a refusal
  or empty response. Plan errors stop the run without switching to API billing.
- `TOOL_CHOICE` defaults to `required`. The terminal toggle works on this backend.
- `LLM_TIMEOUT` controls the timeout per attempt. The first-token and stall timers
  apply only to the default Chat Completions backend.

Iter retries the same inference after interrupted streams, network failures,
temporary rate limits and unrecognized service errors. It waits 1, 2, 4 and 8
seconds, then 15 seconds between attempts until success or interruption.
A longer `Retry-After` header takes precedence. Each new inference starts with
a fresh retry schedule. Only a completed response can trigger local tools.
Interrupted generations may still count toward plan usage.

An HTTP 401 prompts one credential refresh. Repeated rejection, invalid requests,
permission errors and explicit quota exhaustion stop the run. An HTTP 429
without a recognized permanent error code is retried. The separate `models`
command makes at most three attempts.

The adapter uses the [streaming Responses API](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)
with `store=false`. It ignores API keys, `BASE_URL`, provider routing and
`MAX_TOKENS`. The reported input count includes cached tokens.

## Manage profiles

By default, Iter saves the profile in `~/.config/iter/default.json`. To use a
different directory or account, set `ITER_CHATGPT_HOME` or `ITER_CHATGPT_PROFILE`
before signing in. Use the same settings for the CLI and the agent. Each
profile has its own grant. Iter refreshes credentials automatically and
serializes updates across processes.

**Keep credentials outside the checkout.** Iter's tools run with your OS
permissions and can read files accessible to your user. Run trusted tools in a
dedicated environment.

Run `python3 chatgpt_cli.py logout` to revoke the current profile's refresh token
and remove its local tokens. The registration remains available for a later login.

## Test offline

Run `python3 -m unittest discover -s tests -v` with the optional dependencies
installed. The tests use temporary profiles, a local callback and simulated
inference responses.
