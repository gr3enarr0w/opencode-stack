# Update and test the OpenCode CLI on macOS

The gateway tracks the npm `latest` tag for `@opencode/cli`. Other packages retain their own pins. On an installed gateway, run the following to check now.

```sh
cd "$HOME/.config/rex/gateway"
runtime/litellm-venv/bin/python -B update_opencode.py
runtime/opencode/node_modules/.bin/opencode --version
```

The updater resolves the stable version, stages the native macOS executable without running npm install scripts, checks its version and runs three CLI smoke tests. A failed test leaves the existing installation in place. A successful switch archives the previous installation in `runtime/opencode-rollback.tar`. Start a new CLI process to use the updated version.

Use a single managed binary. On a fresh installation, create the link below. If it already exists, inspect it and preserve any independent installation before replacing it.

```sh
mkdir -p "$HOME/.local/bin"
ln -s "$HOME/.config/rex/gateway/runtime/opencode/node_modules/.bin/opencode" "$HOME/.local/bin/opencode"
command -v opencode
opencode --version
```

## Daily checks

Render [the LaunchAgent template](../../gateway/local.opencodestack.cli-update.plist) with the absolute installed gateway path as in [the setup guide](set-up-a-new-mac.md). Check the job's PATH includes npm and Node. Install the rendered file under `~/Library/LaunchAgents` and bootstrap it in the user domain. It checks at 09:15 local time. Read `runtime/cli-update.log` and `runtime/cli-update.err` for results. This job only updates the CLI.

To roll back, unload the job with `launchctl bootout "gui/$(id -u)/local.opencodestack.cli-update"`. After closing active sessions, inspect the archive, move the current runtime/opencode directory aside and extract the archive under runtime. Verify the CLI version before re-enabling automatic updates.

## Live terminal checks

Run from the checkout with Python 3.12 and local loopback access.

```sh
for mode in run mini tui; do
  python3 -B gateway/opencode/test_cli_ux.py --binary "$(command -v opencode)" --mode "$mode" || exit 1
done
```

The test uses a disposable home and project, a private OpenCode server and a simulated streaming provider. It checks the work alias, synthetic credential, response text and retained user prompt across turns. The run mode uses `--continue`. The two interactive modes type a follow-up in a pseudo-terminal. With the optional profile generator installed, add `--generated` to exercise the generated client instead of the template.

These checks exercise terminal output. They do not inspect visual layout or run the user's plugins, hosted models, MCP connections or Engram approval forms.
