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

## What stays separate

The launcher runs the existing binary with a private server and stores trial settings, sessions, state and caches under `~/.local/share/opencode-stack/trial`. It ignores ambient provider keys and client configuration. It refuses to take over an unrecognized trial directory. If a check fails, inspect the directory and gateway settings before proceeding.

This is client isolation under your current OS account. Tools can still affect files in your working directory. Use a disposable checkout when evaluating edits. The trial does not provision Engram, MCP grants or plugins. Closing the client retains trial state for later use.

## Discard the trial

Close all trial clients, then run the launcher with the same `OPENCODE_TRIAL_GATEWAY_URL` used to start the trial. You do not need a gateway key, a running gateway, or an OpenCode binary to discard.

```sh
python3 gateway/trial.py --discard
```

Review the source and destination in the preview. Type `discard` to confirm, or press Enter to cancel. The launcher moves the trial directory to `~/.local/share/opencode-stack/trial.discarded/trial`; it does not delete its settings or sessions. It refuses to proceed if the trial is missing, the destination already exists, or ownership checks detect changes, links, or unrecognized state. The ordinary `opencode` command and its sessions are unaffected.

Starting the trial again creates a fresh trial. To restore the retained trial manually, close all trial clients and move the retained `trial` directory back to its original location only if that location is absent. After restoring, you can remove the empty `trial.discarded` directory to make room for a future discard.

Discard does not replace the ordinary installation, start or stop services, or import user data.
