# Try the stack alongside OpenCode

Use the trial to evaluate the client before deciding whether to replace your existing installation. You can keep using your ordinary `opencode` command throughout the trial.

## Start the trial

This preview requires OpenCode V2 (`@opencode/cli` with `--standalone`, tested on 2.6.4) on PATH. A trial uses either a separate, already running LiteLLM gateway or a disposable managed gateway started by the launcher. No existing gateway is required for a managed trial, and the ordinary trial flow needs no manual profile, path, port or binary discovery.

`python3 gateway/setup_mac.py` includes a read-only `handoff.trial` preview. With `OPENCODE_TRIAL_GATEWAY_URL` unset it reports managed mode, runs `gateway/trial.py --preflight` without needing a gateway, and shows whether `OPENCODE_TRIAL_PROFILE` is present. With that URL set it reports external mode and key presence. Setup never creates a trial, starts a gateway, imports ordinary configuration or credentials, or prints paths, credential values, or the trial endpoint.

For an external gateway, supply two values from the installer or a private environment. Failure to validate the dedicated endpoint or resolve conflicting trial state is reported as unverified without changing the home.

- `OPENCODE_TRIAL_GATEWAY_URL` points to the dedicated loopback gateway, for example `http://127.0.0.1:4512/v1`. Port 4412 is reserved for the existing stack. Verify which service owns the endpoint before using it. Keep this URL stable. The trial refuses to resume against a changed endpoint.
- `OPENCODE_TRIAL_GATEWAY_KEY` is an inference key scoped to the trial. Keep it out of the command line and shell history.

To run a managed trial, leave `OPENCODE_TRIAL_GATEWAY_URL` unset. The launcher generates a private gateway configuration, starts a disposable LiteLLM process on an allocated loopback port other than 4412, and stops it when the client exits.

- `OPENCODE_TRIAL_PROFILE` is optional. When set, it must name an absolute path to an owner-only regular JSON provider profile. The profile must provide an `auto` route and cannot configure MCP connectors or grants or paid admission. Keep referenced provider credentials in the environment, not in the profile; missing credential variables fail at launch. Discovery is skipped for an explicit profile. Setup and preflight reuse this private profile reference and never copy ordinary client configuration, credentials, memory, or grants into the trial.
- When `OPENCODE_TRIAL_PROFILE` is unset or empty on a fresh managed trial, the launcher discovers an installed local Ollama chat model that supports tools. It contacts only the fixed loopback endpoint `127.0.0.1:11434` with `GET /api/tags` and `POST /api/show`, with bounded request time and response size and no redirects, proxies, credentials, or ambient host overrides. It ignores embedding/non-chat models, classifiers, and remote or cloud entries. It never downloads or pulls a model. If no suitable local model is installed, launch fails clearly before writing trial state; install a model separately or provide `OPENCODE_TRIAL_PROFILE`. Explicit profiles and existing trials never perform this discovery. The generated `local`, `work`, and `auto` gateway routes use the discovered model tag through `http://127.0.0.1:11434/v1`.
- The LiteLLM executable is taken from `OPENCODE_TRIAL_LITELLM` when set; otherwise the launcher looks next to the invoking Python, on PATH, and at `~/.config/rex/gateway/runtime/litellm-venv/bin/litellm`. OpenCode is discovered from PATH, `~/.local/bin/opencode`, or the installed managed runtime unless `--binary` is supplied; these automatic discoveries are reused for managed trials.
- Managed gateway files are stored under `~/.local/share/opencode-stack/trial/state/gateway`: `config.json` holds the generated configuration, `url` holds the persisted endpoint, `gateway.pid` records the running process, and `gateway.log` holds process output. A per-launch master key is generated and is not stored there. The running gateway is a disposable client-side process, not a provisioned service. Switching an existing trial between external and managed modes is refused until it is discarded.

To evaluate memory in the trial, pass `--engram-binary` with the absolute path to an existing executable regular file owned by your account without group or other write permission. The launcher verifies the file, copies only those bytes into the trial at `~/.local/share/opencode-stack/trial/.local/bin/engram`, and copies the bundled `engram-memory` plugin from beside `trial.py` into the trial configuration. It refuses to start if the executable or bundled plugin is missing or unsafe. Your ordinary `~/.local/bin/engram` and `~/.engram` state are never copied or imported. Subsequent launches may omit the option or repeat the same executable; a different executable or plugin is refused as changed trial configuration. The copied plugin writes fresh trial memory under `~/.local/share/opencode-stack/trial/.engram`.

From the checkout, run the following command.

```sh
python3 gateway/trial.py
```

Exit normally and run `opencode` to return to your existing setup. To resume the last trial conversation, run `python3 gateway/trial.py --continue`. Neither action migrates the original installation.

To inspect conflicts and isolation without writing anything, run `python3 gateway/trial.py --preflight` (or use the read-only `setup_mac.py` handoff). It reports fresh, existing-trial or interrupted-staging state, verified staging that launch would clear, the gateway mode, whether a gateway key or managed profile is present, the ignored client override names, and the separate trial paths and limits below. An existing trial that includes Engram is checked for its copied executable and bundled plugin. It never prints key values, configuration contents or ordinary file data. Launch refuses conflicting trial configuration, ownership or staging before changing any trial state. For an external trial, the preflight endpoint must still be the dedicated loopback URL; for a managed trial, preflight reports only whether `OPENCODE_TRIAL_PROFILE` is present and does not validate the profile, executable, credentials, Ollama model availability or live health. Preflight never performs Ollama discovery, even for an implicit profile; discovery runs before trial writes at launch. Preflight never tests whether the gateway is reachable or whether the port belongs to the intended service.

## What stays separate

The launcher runs the existing binary with a private server and stores trial settings, sessions, state and caches under `~/.local/share/opencode-stack/trial`. It ignores ambient provider keys and client configuration. It refuses to take over an unrecognized trial directory. If a check fails, inspect the directory and gateway settings before proceeding.

This is client isolation under your current OS account. Tools can still affect files in your working directory. Use a disposable checkout when evaluating edits. By default the trial does not provision Engram, MCP grants or plugins. With `--engram-binary`, it provisions only the verified executable copy and bundled Engram memory plugin described above; it still does not configure MCP grants or copy personal plugins. Closing the client retains trial state for later use.

## Discard the trial

Close all trial clients, then run the launcher with the same `OPENCODE_TRIAL_GATEWAY_URL` used to start an external trial. A managed trial needs no gateway URL. You do not need a gateway key, managed profile, running gateway, or OpenCode binary to discard.

```sh
python3 gateway/trial.py --discard
```

Review the source and destination in the preview. Type `discard` to confirm, or press Enter to cancel. The launcher moves the trial directory to `~/.local/share/opencode-stack/trial.discarded/trial`; it does not delete its settings, sessions, copied Engram executable, bundled plugin or fresh trial `.engram` state. It refuses to proceed if the trial is missing, the destination already exists, or ownership or content checks detect changes, links, or unrecognized state, including a changed Engram copy or plugin. The ordinary `opencode` command and its sessions are unaffected.

An interrupted first launch can leave a private `.trial-<suffix>` staging directory beside the trial. `--discard` also previews and removes only staging directories whose launcher name, ownership and partial content verify against the trial gateway URL. Managed staging must have a complete, valid generated gateway configuration, and a persisted `url` requires that gateway configuration to exist because it is written first. When staging includes Engram, the copied executable and complete bundled plugin must match a consistent config and manifest before cleanup. Incomplete or corrupt managed gateway configuration, unexpected files, and links are treated as unverified and left untouched. With no completed trial it removes verified staging and exits successfully; starting the trial again also clears verified stale staging before creating a trial.

Starting the trial again creates a fresh trial. To restore the retained trial manually, close all trial clients and move the retained `trial` directory back to its original location only if that location is absent. After restoring, you can remove the empty `trial.discarded` directory to make room for a future discard.

Discard does not replace the ordinary installation, start or stop services, or import user data. If you already adopted the ordinary profile, discarding the trial does not undo that choice.

## Adopt or roll back the ordinary profile

Close the trial and ordinary clients before changing configuration. With the verified trial still present, set its original `OPENCODE_TRIAL_GATEWAY_URL` for an external trial (managed trials infer their endpoint), and run:

```sh
python3 gateway/trial.py --adopt
```

The preview shows the file, model, ordinary endpoint, and backup location. Type `adopt` to apply, or press Enter to cancel without writing anything. Exiting or resuming the trial never counts as approval.

Adoption requires an existing `~/.config/opencode/opencode.json` without a competing JSONC file or environment config override. It sets the default model to `local-gateway/auto` and configures the `local-gateway` provider for `http://127.0.0.1:4412/v1`, preserving unrelated profile settings. Existing project overrides and access policies still apply. If your ordinary gateway uses another loopback port, use `--ordinary-gateway-url` with that endpoint; it must be different from the trial endpoint. Make sure the ordinary gateway already serves `auto` and that the ordinary client has its own `OPENCODE_GATEWAY_KEY`. Adoption does not provision services or transfer trial credentials, sessions, grants, plugins, or memory.

The launcher writes a private `.opencode-stack-adoption.json` backup beside the ordinary profile before updating it. Treat this backup as sensitive: it contains the original ordinary config. To restore the exact original file contents and permissions, run `python3 gateway/trial.py --rollback-adoption` and type `rollback`. This works even after discarding the trial. The launcher refuses to overwrite a changed profile or use an unrecognized, inconsistent backup; if that happens, review the live config and backup before making manual changes.
