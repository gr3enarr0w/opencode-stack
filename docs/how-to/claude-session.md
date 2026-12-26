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

## Optional subscription quota capture and readout

Quota readout starts unknown and is opt-in. Capture only supported quota observations from a local statusline JSON payload or Claude SDK `RateLimitEvent` JSON/JSONL, never credentials or whole transcripts.

```sh
python3 gateway/claude_quota.py status --quiet
python3 gateway/claude_quota.py capture --source statusline --input /path/to/statusline.json
python3 gateway/claude_quota.py capture --source rate-limit-event < /path/to/events.jsonl
python3 gateway/claude_session.py status --quiet --quota
```

Stored observations live in the private sibling `quota.json` (`0600` in a `0700` directory). Each window records its own observation time, and a window past its reset time is reported unknown instead of as a current reading. Missing values stay unknown and are never treated as zero. `--source rate_limit_event` is accepted as an alias; capture writes no state when no supported observation is found. Readout never writes state or reads credentials.

### Claude Code `statusLine` integration

The `statusline` subcommand is a Claude Code `statusLine` command. It reads one bounded JSON object from stdin, captures only optional `rate_limits` (`five_hour` and `seven_day`) using the existing private statusline helper, and prints one short line for display:

```sh
python3 gateway/claude_quota.py statusline
# Claude 5h 25% | 7d 30%
```

Absent, expired or unreadable windows render as `unknown` (for example `Claude 5h unknown | 7d unknown`). Invalid, oversized or non-JSON input and private state errors are ignored without crashing, leaking stdin fields (prompts, tokens, paths), or changing stored state; the exit status stays `0` so the status line can keep rendering. The command never modifies Claude Code settings.

Add this snippet to your user `~/.claude/settings.json` or a project `.claude/settings.json` yourself; this repository never edits Claude Code settings. Use an absolute repository path because Claude Code runs status line commands from the session's working directory:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python3 /absolute/path/to/opencode-stack/gateway/claude_quota.py statusline"
  }
}
```

The status line command writes to the same private `quota.json` state as explicit `capture --source statusline`, so later `claude_quota.py status --quiet` and `claude_session.py status --quiet --quota` readouts show the captured values.

## Scoped native Claude SDK selection and fallback

`gateway/opencode/dispatch.py` has a scoped native Claude SDK path for four read-only stages: `plan`, `consult`, `review`, and `verify`. `--gateway-alias` is a CLI option of this scoped dispatcher only; other providers, routes, and generated settings are unaffected.

`gateway/opencode/claude_routes.py` selects or declines the SDK for each stage. An explicit `--gateway-alias` naming `claude-sonnet-5-5` (Sonnet 5.5) or `claude-opus-5-5` (Opus 5.5) selects that model immediately for any of the four stages with no retries. Unknown `claude-*` aliases are rejected rather than silently directed. Other explicit non-Auto aliases keep their existing path, and user route overrides do not apply to them.

For Auto (`--gateway-alias` omitted or `auto`), there is no SDK primary by default: OpenCode runs first, and only a typed `account_recovery_required` HTTP 424 before any text or tool content may trigger one native SDK fallback. Any other status (including 401 denials), an untyped or post-content error, or another phase fails closed without invoking the SDK. Auto fallback defaults are: `plan` uses Sonnet; `review` and `verify` use Opus, and those three defaults apply only when `claude_sdk.key_present()` reports that the private scoped key is present; `consult` keeps the existing tier mapping (`COMPLEX` Sonnet, `REASONING` Opus, unknown or absent tier none). User overrides replace these defaults.

### User route overrides

Optional private `~/.config/rex/gateway-private/claude-routes.json` holds user choices outside tracked templates. It must be an owner-only regular file (no symlink, group, or other access) containing strict JSON. Its `stages` object maps any of `plan`, `consult`, `review`, and `verify` to a nonempty array; absent stages use defaults. `["auto"]` disables the SDK for that stage, `["auto", "<approved-model>"]` keeps ordinary Auto primary with one eligible typed-424 native fallback, and `["<approved-model>"]` chooses the SDK as primary immediately. Only `auto` and approved model names are accepted; duplicates, other names or permutations, malformed JSON, and unsafe files are rejected without echoing their values.

One complete configuration example:

```json
{
  "stages": {
    "plan": ["auto", "claude-sonnet-5-5"],
    "consult": ["auto", "claude-sonnet-5-5"],
    "review": ["auto", "claude-opus-5-5"],
    "verify": ["auto", "claude-opus-5-5"]
  }
}
```

Prerequisites:

- The pinned native CLI at `~/.local/bin/claude`, signed in with a verified school `claude.ai` subscription login. The existing school identity is the default expectation. An optional private `~/.config/rex/gateway-private/claude-sdk-account` (`0600`, regular file) containing one exact email address overrides that expectation; the signed-in address is matched case-insensitively, and malformed or unsafe files fail closed.
- A separate supervisor-provisioned private credential at `~/.config/rex/gateway-private/claude-sdk-key` (`0600`, regular file). Its model scope must contain exactly the two approved Claude aliases; the SDK path never reads the gateway master key.
- The fixed local gateway at `http://127.0.0.1:4412`.

Each native invocation is fresh and one-shot in an isolated empty working directory with no tools, memory, session history, or slash commands (`-p --no-session-persistence --strict-mcp-config --disable-slash-commands --setting-sources "" --system-prompt ... --tools "" --output-format json --model ...`, plus `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` and `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`). Provider and key environment overrides are stripped; the scoped credential is supplied only through the gateway header. It never replays arbitrary tools or grants repository access.

- `plan`, `review`, and `verify` receive only read-only snapshots of the assigned approved files, supplied as data in the prompt's `files` map. Snapshots are UTF-8 text with a 96 KiB (98,304-byte) aggregate limit across the call's approved files; unsafe, changed, hardlinked, binary, or non-UTF-8 paths fail closed. Missing approved files are represented as `null` only for planning; review and verify require their assigned files to exist.
- `consult` receives only the disputed question and evidence as data, not the full assignment or repository, and returns the exact nonempty JSON `decision`/`evidence` object.

Failures, unexpected models, denials, or side effects fail closed without exposing credentials or raw output. When the scoped key is present, Auto dispatch checks the native Claude session before relying on the fallback and warns or fails closed when the session needs renewal. It never starts an interactive login; use the explicit `claude_session.py login` command to renew the subscription session.

Write turns and delivery stay ordinary Auto dispatch and never invoke the native SDK automatically; a Claude alias used for delivery maps to Auto. There is no automated native SDK invocation for writes or interactive chat. This policy is not an interactive Claude chat session, not a replacement for the configured gateway, and not a direct raw Claude API migration.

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
