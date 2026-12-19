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

Run from the checkout with Python 3.12, the pinned LiteLLM proxy installed alongside Python or in the managed gateway environment, and local loopback access.

```sh
for mode in run mini mini-stream tui; do
  python3 -B gateway/opencode/test_cli_ux.py --binary "$(command -v opencode)" --mode "$mode" || exit 1
done
```

The test uses a disposable home and project, a real temporary LiteLLM proxy and a simulated streaming provider. It checks the auto alias and legacy work route in the generated TUI scenario, synthetic credential, response text and retained prompt and assistant reply across turns. The run mode uses `--continue`. The two interactive modes type a follow-up in a pseudo-terminal. Add `--generated` to exercise the generated client instead of the template.

These checks exercise terminal output. They do not inspect visual layout or run the user's plugins, hosted models, MCP connections or Engram approval forms.

## Choose checks by impact

Run `./test.sh --changed main` from a feature branch, substituting the actual target ref. This runs the default suite and compares tracked changes since the merge base plus untracked files against [the tooling paths](../../gateway/tooling_changes.py). Changes to OpenCode integrations trigger the live CLI checks. Standalone command tests run in the default suite. A documentation-only change outside the runtime skips OpenCode. If a change affects tools indirectly, use `./test.sh --cli` explicitly and extend the path list.

`./test.sh --cli` runs the default suite plus terminal and plugin checks. Set `OPENCODE_TEST_BINARY` to an absolute path to select one executable throughout. Upgrade candidates run the terminal and plugin checks before activation. Installed fixtures must be updated alongside the updater. A candidate failure leaves the existing installation active.

OpenCode runs real terminal sessions and its native server. The server fixtures exercise tool execution, bounded output, routing signals, helper isolation, budget recovery and native review forms. They submit form choices through the local API. The provider, classifier replies and Engram save command are simulated. The generated client and scoped conflict cases run when their implementations are present. Check the output for absent features.

Use `./test.sh --integration` to require installed Engram and a local Strands listener for the basic preference workflow. It does not contact paid providers. Record any remaining real-service and visual checks in the PR.
