# Watch the native Claude subscription session

`gateway/claude_session.py` is a small companion to the personal benchmark's native Claude path. It uses the pinned native CLI at `~/.local/bin/claude` and never implements OAuth, reads or exports credentials, or stores raw CLI output.

```sh
python3 gateway/claude_session.py              # status (default)
python3 gateway/claude_session.py --quiet      # one stable line for automation
python3 gateway/claude_session.py login        # explicit interactive login
```

`status` runs the pinned binary's `auth status` in a clean environment (the same helper clears OAuth, API-key, provider-selection, model, `CLAUDE_CONFIG_DIR`, and `OPENCODE_GATEWAY_KEY` overrides) and never invokes login. `login` first runs that same binary's `auth login --claudeai` interactively with inherited terminal I/O, then checks native status in a clean environment. No other command logs in.

## Expiry interpretation

Native JSON status supplies `loginExpiresAt`, the latest estimate as an ISO UTC timestamp. Native `auth status --text` supplies the earlier bound, for example `Sign-in ends: between 2027-01-20 and 2027-01-23 (2027-01-23T11:51:55.341Z)`. Renew before the earlier date; usage does not extend the login, and the tool does not assume a fixed session lifetime.

- **Signed in** reports the earlier renewal date and latest estimate. It warns when the earlier date is within 10 days, and shows a renewal-due warning inside the earlier-to-latest window.
- **Expired** means the latest estimate has passed while native status still reports a login.
- **Signed out** means native status reports `loggedIn: false`; it is kept separate from expired.
- **Unresolved** means the binary is missing, status failed or was malformed, the session is not a `claude.ai` subscription login, or `loginExpiresAt` is missing/invalid.

Status output stays concise and never includes identities, tokens, raw native output, or errors. Default status exits `0` when safely signed in, `1` for a warning, expired or signed-out session, and `2` for unresolved status. Quiet output uses fixed `key=value` fields. Only explicit `login` inherits raw interactive CLI output; a failed login exits `1`.

## Private local state and diagnosis

State lives at `~/.local/state/opencode/claude-session/state.json` (or under `$XDG_STATE_HOME`) with an owner-only `0700` directory and `0600` file. It records only the last known expiry bounds, last status, bounded status transitions, and a logout diagnosis. It never stores identities, tokens, paths, raw CLI messages, or secrets. Unsafe or insecure state is not overwritten; a failure to save state does not hide the status.

On a later signed-out or expired observation, the diagnosis compares the observation time with the prior expiry bounds and reports `within_prior_expiry_window`, `unexpected_early_logout`, `after_prior_expiry_estimate`, or `prior_expiry_unknown`. It does not claim a cause. The first logout diagnosis is retained until a signed-in recovery records a new expiry window.

## Auto preflight

```python
from claude_session import preflight

result = preflight()  # record state; warn via stderr only when attention is needed
```

`preflight()` returns the same safe result dictionary, records state, remains silent for a healthy signed-in session, and writes warnings to stderr for upcoming/expired/signed-out/unresolved status or unrecorded state. Missing binaries, malformed output, unsafe state, and unexpected runner failures are isolated and never raise into Auto's preflight path.

Run the offline fixtures with:

```sh
python3 -m unittest discover -s gateway -p test_claude_session.py
```

Tests use mocked/fake native executables only and never invoke the real provider CLI.
