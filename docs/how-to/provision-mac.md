# Provision a Mac unattended

`gateway/provision_mac.py` composes the existing setup, migration, private service-input, activation and health CLIs into a noninteractive installation. It is a fresh installer plus resume/rollback for installations it owns, not a general upgrade tool: it refuses an untracked client config, gateway directory, LaunchAgent batch or lifecycle journal. For an existing installation not created by this installer, use the [installation inventory](installation-lifecycle.md), [setup and staging](setup-mac.md) and migration workflows instead.

Run from the checkout on Python 3. Commands default to `$HOME` and the checkout's `gateway` directory; `--home` and `--gateway` select an absolute home or clean source directory. Both refuse symlink traversal; source links and required-file omissions are refused.

## Before you start

- Run the [prerequisite preflight](installer-preflight.md). Apply requires no preflight errors; occupied 4412/4414 ports block as conflicts unless this installation's managed lifecycle is already active. The installer does not install system packages, Homebrew, Ollama, or Engram.
- Generate a private provider profile with [provider profiles](provider-profiles.md) and keep it outside the gateway source directory. Validation uses the generated no-paid recovery contract; failed validation, missing credentials, active client config overrides, or unresolved conflicts block before any write. Supply credentials in the environment: `OPENCODE_GATEWAY_KEY`, each enabled provider's `api_key_env`, and `OPENCODE_ORCHESTRATOR_KEY` when the generated client includes `local-orchestrator`. Reports show names, routing and a profile digest, never credentials or profile paths.
- Create private login-Keychain items through an approved local flow before starting services: `opencode-stack/database-url`, `opencode-stack/litellm-master-key`, optional `opencode-stack/litellm-salt-key`, and `opencode-stack/provider/VARIABLE` for each credentialed provider environment variable. The installer writes only the owner-only profile and Keychain-reference wrapper under `~/.config/rex/gateway-private`; it does not create or delete Keychain items.
- Expect fresh-home ownership paths: `~/.config/rex/gateway` (copied source), `gateway/runtime/` (dependencies), `~/.config/rex/gateway-install-stage`, and the private ownership record `~/.config/rex/.opencode-stack-provision.json`. Existing files outside these managed paths are preserved.

## Preview and apply

Preview is read-only and starts nothing. With `--profile`, it also validates the profile and reports missing credentials or conflicts:

```sh
python3 -B gateway/provision_mac.py --profile "$HOME/.config/rex/providers.json"
```

Apply requires the same `--profile` and exported credentials. Activation requires macOS and the unprivileged logged-in GUI user; root is refused:

```sh
python3 -B gateway/provision_mac.py --profile "$HOME/.config/rex/providers.json" --apply
```

Apply records profile-digest ownership, copies clean source to the stable home, provisions the runtime, stages configs and LaunchAgent templates, applies managed jobs and private service inputs, migrates the OpenCode profile, activates LaunchAgents, and checks health. Health validates the client alias and loopback roster through `GET /v1/models` only; no inference is sent. It waits up to about 120 seconds for cold startup and migrations, starting at 0.5-second intervals with capped exponential backoff (8 seconds maximum), and returns as soon as the roster verifies.

Planned runs print a JSON report. Exit 0 means `ready`/`planned`/`applied`; exit 1 means `blocked`/`failed` or an input error; argparse uses exit 2 for invalid arguments. A failed report includes completed `steps` and a safe `error`; some input errors are stderr-only.

Rerun the same apply command to repeat or resume an interrupted installation. The profile digest must match the ownership record; roll back before changing profiles. Runtime and migration steps skip already-applied work. If post-activation health still fails after the bounded wait, setup remains applied: check the activated services and scoped keys, then rerun apply or roll back.

## Runtime CLI

`gateway/provision_runtime.py` can be previewed or applied alone against an installed gateway:

```sh
python3 -B gateway/provision_runtime.py --gateway "$HOME/.config/rex/gateway"
python3 -B gateway/provision_runtime.py --gateway "$HOME/.config/rex/gateway" --apply
```

It validates source pins from `versions.json`, templates, plugins and skills, then applies the Python, PostgreSQL, LiteLLM, Prisma, OpenCode, DCP, Ollama model check, optional Engram (`~/.local/bin/engram`, otherwise `unavailable` with a warning), plugins and LaunchAgent staging components in an isolated workspace. It resolves Python/PostgreSQL with the source resolvers and requires `uv`, `npm` and `ollama` on `PATH`; it never installs system packages, creates credentials, writes client config or starts services. Preview reports `absent`, `applied` or `interrupted`; apply refuses an unmanaged runtime directory, component drift or changed fixed pins. A nonblocking lock rejects concurrent provisioning. Rerun `--apply` after interruption; there is no runtime rollback, so move a drifted or unwanted runtime aside only after inspection.

## Check drift and roll back

Use read-only previews to check drift: the installer preview, `provision_runtime.py` preview (verifies applied component digests and files), `python3 -B gateway/preview_install.py --home "$HOME"`, and the setup stage preview and [local service checks](operate-services.md). A health-only check against the activated gateway is:

```sh
OPENCODE_GATEWAY_KEY=... python3 -B gateway/check_install.py --client "$HOME/.config/opencode/opencode.json"
```

Preview rollback, then apply it; no profile is required:

```sh
python3 -B gateway/provision_mac.py --rollback
python3 -B gateway/provision_mac.py --rollback --apply
```

Rollback refuses drift, unverified or unowned artifacts. It uninstalls managed LaunchAgents (recovering an interrupted lifecycle first), rolls back private service inputs and the reversible client migration, removes verified copied source, staging and the ownership record. It retains `gateway/runtime/`, Keychain items and unrelated or untracked files. Because retained runtime leaves the installed gateway directory in place, review and move that runtime aside before a fresh install if needed.

## Rehearsal

Use the isolated rehearsals before a real Mac:

```sh
python3 -B gateway/acceptance_mac.py
python3 -B gateway/keychain_live_acceptance.py
python3 -B -m unittest discover -s gateway -p 'test_provision*.py'
```

The setup and Keychain rehearsals use disposable homes with fake `launchctl`/`security` boundaries; the provision tests use isolated homes and injected activation/health seams. They do not verify real login-Keychain access, GUI activation, live plugin loading, effective alias or gateway routing. Verify those on a fresh Mac and against an existing installation with the [local service checks](operate-services.md).

[All how-to guides](../how-to.md)
