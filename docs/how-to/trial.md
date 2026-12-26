# Try the stack alongside OpenCode

Use the trial to evaluate the client before deciding whether to replace your existing installation. You can keep using your ordinary `opencode` command throughout the trial.

## Start the trial

This preview requires OpenCode V2 (`@opencode/cli` with `--standalone`, tested on 2.6.4) on PATH and a separate, already running LiteLLM gateway with an `auto` route. Automatic service setup is tracked in [#13](https://github.com/gr3enarr0w/opencode-stack/issues/13). The trial launcher expects two values from the installer or a private environment.

- `OPENCODE_TRIAL_GATEWAY_URL` points to the dedicated loopback gateway, for example `http://127.0.0.1:4512/v1`. Port 4412 is reserved for the existing stack. Verify which service owns the endpoint before using it. Keep this URL stable. The trial refuses to resume against a changed endpoint.
- `OPENCODE_TRIAL_GATEWAY_KEY` is an inference key scoped to the trial. Keep it out of the command line and shell history.

From the checkout, run the following command.

```sh
python3 gateway/trial.py
```

Exit normally and run `opencode` to return to your existing setup. To resume the last trial conversation, run `python3 gateway/trial.py --continue`. Neither action migrates the original installation.

To inspect conflicts and isolation without writing anything, run `python3 gateway/trial.py --preflight`. It reports fresh, existing-trial or interrupted-staging state, verified staging that launch would clear, whether a gateway key is present, the ignored client override names, and the separate trial paths and limits below. It never prints key values, configuration contents or ordinary file data. Launch refuses conflicting trial configuration, ownership or staging before changing any trial state. The preflight endpoint must still be the dedicated loopback URL, and it does not test whether the gateway is reachable or whether the port belongs to the intended service.

## What stays separate

The launcher runs the existing binary with a private server and stores trial settings, sessions, state and caches under `~/.local/share/opencode-stack/trial`. It ignores ambient provider keys and client configuration. It refuses to take over an unrecognized trial directory. If a check fails, inspect the directory and gateway settings before proceeding.

This is client isolation under your current OS account. Tools can still affect files in your working directory. Use a disposable checkout when evaluating edits. The trial does not provision Engram, MCP grants or plugins. Closing the client retains trial state for later use.

## Discard the trial

Close all trial clients, then run the launcher with the same `OPENCODE_TRIAL_GATEWAY_URL` used to start the trial. You do not need a gateway key, a running gateway, or an OpenCode binary to discard.

```sh
python3 gateway/trial.py --discard
```

Review the source and destination in the preview. Type `discard` to confirm, or press Enter to cancel. The launcher moves the trial directory to `~/.local/share/opencode-stack/trial.discarded/trial`; it does not delete its settings or sessions. It refuses to proceed if the trial is missing, the destination already exists, or ownership checks detect changes, links, or unrecognized state. The ordinary `opencode` command and its sessions are unaffected.

An interrupted first launch can leave a private `.trial-<suffix>` staging directory beside the trial. `--discard` also previews and removes only staging directories whose launcher name, ownership and partial content verify against the trial gateway URL. With no completed trial it removes verified staging and exits successfully; starting the trial again also clears verified stale staging before creating a trial. Unrecognized or linked staging entries are refused and left untouched.

Starting the trial again creates a fresh trial. To restore the retained trial manually, close all trial clients and move the retained `trial` directory back to its original location only if that location is absent. After restoring, you can remove the empty `trial.discarded` directory to make room for a future discard.

Discard does not replace the ordinary installation, start or stop services, or import user data. If you already adopted the ordinary profile, discarding the trial does not undo that choice.

## Adopt or roll back the ordinary profile

Close the trial and ordinary clients before changing configuration. With the verified trial still present and its original `OPENCODE_TRIAL_GATEWAY_URL` set, run:

```sh
python3 gateway/trial.py --adopt
```

The preview shows the file, model, ordinary endpoint, and backup location. Type `adopt` to apply, or press Enter to cancel without writing anything. Exiting or resuming the trial never counts as approval.

Adoption requires an existing `~/.config/opencode/opencode.json` without a competing JSONC file or environment config override. It sets the default model to `local-gateway/auto` and configures the `local-gateway` provider for `http://127.0.0.1:4412/v1`, preserving unrelated profile settings. Existing project overrides and access policies still apply. If your ordinary gateway uses another loopback port, use `--ordinary-gateway-url` with that endpoint; it must be different from the trial endpoint. Make sure the ordinary gateway already serves `auto` and that the ordinary client has its own `OPENCODE_GATEWAY_KEY`. Adoption does not provision services or transfer trial credentials, sessions, grants, plugins, or memory.

The launcher writes a private `.opencode-stack-adoption.json` backup beside the ordinary profile before updating it. Treat this backup as sensitive: it contains the original ordinary config. To restore the exact original file contents and permissions, run `python3 gateway/trial.py --rollback-adoption` and type `rollback`. This works even after discarding the trial. The launcher refuses to overwrite a changed profile or use an unrecognized, inconsistent backup; if that happens, review the live config and backup before making manual changes.
