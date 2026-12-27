# Set up the stack on a new Mac

Use this guide with providers you are authorized to use. The repository supplies templates and local tests, not credentials, a PostgreSQL database, hosted access, Ollama weights, or OAuth grants. Fresh-device activation and live plugin and roster sign-off remain manual ([installer follow-up #13](https://github.com/gr3enarr0w/opencode-stack/issues/13)). The [isolated fresh acceptance rehearsal](setup-mac.md#isolated-fresh-acceptance-rehearsal) covers the reversible setup path without touching user jobs, Keychain, profiles, or ports. The [isolated ephemeral Keychain acceptance](setup-mac.md#isolated-ephemeral-keychain-acceptance) exercises fixture Keychain provisioning only inside a disposable home; the generated production wrapper is checked by references and shell syntax, not executed.

| Goal | Start here |
| --- | --- |
| First install | Run the [prerequisite preflight](installer-preflight.md) and the read-only setup preview below. [Prepare an inactive bundle](setup-mac.md) if you want to review generated files before following the manual steps. |
| Upgrade or migrate | Inventory the existing home first. Use [profile migration](#preview-a-reversible-profile-migration) for client settings and [Auto migration](provider-profiles.md#migrate-an-installed-profile) for an existing direct-config LiteLLM deployment. |
| Check what's running | Use the [running-state checks](../reference/verification.md#verify-the-running-installation), not setup output or a checkout's model list. |
| Change routing policy | Review [generated profiles and tiers](provider-profiles.md#route-through-existing-tiers) and [measurement and attribution](../reference/verification.md#explain-a-routing-decision). |
| Experiment | Use the [isolated client trial](trial.md) with a separate, already running gateway, or review the [experiments and design proposals](../experiments.md) index. The trial does not migrate the original client. |
| Keep a historical deployment | See [explicit compatibility mode](provider-profiles.md#choose-a-mode-for-the-installed-gateway). The tracked EnMaaS deployment is provider-specific; the [gateway runbook](../../gateway/README.md) records its verification history, and the former broker and Laya are historical fallback components. |

From the checkout, preview known paths without writing or starting services:

```sh
python3 gateway/setup_mac.py
```

This inventories the current home and reports the read-only lifecycle and trial [handoff commands](setup-mac.md#preview-and-check-prerequisites). It does not search `PATH`, establish file ownership, or inspect running jobs. See [setup preview](setup-mac.md#preview-and-check-prerequisites) for profile validation and disposable-home options.

## Gather the prerequisites

- A Mac that can run the managed OpenCode binaries and host the local 2B Strands model. The checked-in scripts assume Apple silicon paths for Homebrew PostgreSQL. Verify and adapt those paths on a different installation.
- [CPython 3.12](installer-preflight.md), Node.js with TypeScript test support, npm, uv, Git, and Homebrew PostgreSQL matching [versions.json](../../gateway/versions.json).
- For dynamic routing, an Ollama build that serves the [Strands Decider](../reference.md) protocol and the exact `strands-decider:2b-nvfp4` checkpoint. A fixed generated profile does not need the classifier. The presence of the binary or checkpoint does not prove it can serve decision calls.
- A verified Engram binary installed at `~/.local/bin/engram` if you want memory forms and the Engram integration fixture. The repository does not install or pin Engram.
- For each enabled provider, an approved endpoint, API dialect, exact model IDs and any required scoped credential. For the legacy paid configuration, also confirm approved input and output rates.

Confirm the expected loopback ports are available before configuring services. The current layout uses 4412 for LiteLLM, 4414 for PostgreSQL, and 11434 for Ollama. Use 4418 only if you provision the local Grounded Docs service. Consult the [local service reference](../reference.md) for values and component responsibilities.

## Transfer the source and choose a stable installation path

Transfer the Git repository by an approved private method. An ordinary clone from an authorized Git remote or an offline Git bundle retains source history. The existing repository has no configured remote, so choose an authorized transfer method before the move. Keep local databases, virtual environments, private exports, Keychain items, cached weights, and bearer credentials outside the transfer.

The examples below assume the checked-out project is in `~/Development/opencode-stack` and use `~/.config/rex/gateway` as a stable runtime home. Run the transfer only against a new or reviewed installation directory. Avoid copying over an existing gateway without a backup.

```sh
checkout="$HOME/Development/opencode-stack"
live_gateway="$HOME/.config/rex/gateway"
install -d -m 700 "$live_gateway"
rsync -a --exclude='runtime/' --exclude='__pycache__/' \
  --exclude='.DS_Store' "$checkout/gateway/" "$live_gateway/"
```

Use a private [provider profile](provider-profiles.md) for a new deployment. The tracked [LiteLLM configuration](../../gateway/litellm.json) is a provider-specific EnMaaS compatibility example, not a default for new installs. Keep input profiles, local overrides, credentials and resolved tokens outside the checkout.

## Stage the local runtime

From the installed gateway directory, run the tracked [preparation script](../../gateway/prepare-local.sh) after you have the prerequisite tools. It probes a loopback bind, tests and installs the latest stable OpenCode CLI and Python services into the private runtime, downloads the Laya weights, checks the PostgreSQL version, and initializes an empty cluster if needed.

```sh
cd "$HOME/.config/rex/gateway"
sh prepare-local.sh
"$PWD/runtime/opencode/node_modules/.bin/opencode" --version
```

Before updating the runtime, the script checks the LaunchAgent templates and any existing `runtime/launchagents-stage` directory. After successful preparation it stages the jobs there for review. Repeat runs reuse identical files only if the stage directory and files belong to the current user and have no group or world write bits. A partial or modified stage stops preparation before the CLI update. Inspect the differences, move the existing stage to a private backup location and rerun preparation if you want the current templates. A failed dependency install may leave a partial runtime. The script never changes active jobs.

The script downloads dependencies and writes runtime state. It still prepares historical Laya assets; that does not make Laya the active classifier. The script does not install Homebrew, Ollama, or Engram, set the user CLI path, provision database application credentials, create LiteLLM virtual keys, or load LaunchAgents. Make the managed OpenCode executable available at `~/.local/bin/opencode` if you plan to run the integration fixtures. Preserve an existing binary before changing that path. [Link the managed CLI and enable daily checks](update-opencode.md).

For dynamic routing, start Ollama with its installed local startup mechanism. Fetch the exact configured checkpoint using an Ollama build that supports it, then verify it is listed locally.

```sh
ollama pull strands-decider:2b-nvfp4
ollama list
```

If that build cannot resolve or serve the checkpoint, stop and restore a compatible classifier build before enabling routing. When the listener is ready, [inspect local services](operate-services.md) and run the decision fixture later in this guide.

## Verify one local inference request

Before provisioning hosted credentials, use an already installed **completion** model from `ollama list` to exercise a separate smoke proxy. Pick a model that supports chat completions. The Strands checkpoint serves decisions in this stack. The smoke proxy uses neither the production config nor its routing policies.

Choose a free loopback port. This example uses 4416. In a terminal, choose an installed Ollama tag and generate a private config:

```sh
live_gateway="$HOME/.config/rex/gateway"
printf '%s' 'Installed Ollama completion model tag: '
IFS= read -r smoke_model
smoke_dir=$(mktemp -d)
umask 077
python3 - "$smoke_dir/smoke.json" "$smoke_model" <<'PY'
import json
from pathlib import Path
import sys

path, tag = sys.argv[1:]
if not tag or any(char.isspace() for char in tag):
    raise SystemExit("Enter an exact local Ollama model tag.")
config = {
    "model_list": [{
        "model_name": "smoke",
        "litellm_params": {
            "model": "ollama/" + tag,
            "api_base": "http://127.0.0.1:11434"
        }
    }]
}
Path(path).write_text(json.dumps(config), encoding="utf-8")
PY
"$live_gateway/runtime/litellm-venv/bin/litellm"   --config "$smoke_dir/smoke.json" --host 127.0.0.1 --port 4416
```

Once the foreground process reports that it is ready, send a single synthetic request from a second terminal:

```sh
curl --fail --silent --show-error   http://127.0.0.1:4416/v1/chat/completions   -H 'Content-Type: application/json'   -d '{"model":"smoke","messages":[{"role":"user","content":"Reply READY."}],"max_tokens":16}'
```

Expect a completion returned by the selected local Ollama model. A pass confirms the smoke proxy and the completion adapter can communicate over loopback. Stop that foreground proxy with Control-C when finished. Production key enforcement, tier routing, and attachment behavior require their own qualified fixtures later.

## Render and start the dedicated PostgreSQL job

The [LaunchAgent templates](../../gateway/local.opencodestack.postgres.plist) carry a path marker. Preparation stages all templates using the stable absolute gateway path. To stage separately or verify an existing stage, use the following command. It refuses changed files and never starts jobs. Review the output and configure service credentials before installing any job.

```sh
live_gateway="$HOME/.config/rex/gateway"
stage_dir="$live_gateway/runtime/launchagents-stage"
python3 "$live_gateway/stage_launchagents.py" --gateway "$live_gateway" --destination "$stage_dir" --reuse-matching
plutil -lint "$stage_dir/local.opencodestack.postgres.plist"
```

To record ownership for a fresh stage, use a separate destination after preparation:

```sh
recorded_stage="$live_gateway/runtime/launchagents-stage-recorded"
python3 "$live_gateway/stage_launchagents.py" --gateway "$live_gateway" \
  --destination "$recorded_stage" --record-ownership
```

Neither the destination nor its `.ownership.json` sibling may already exist. The parent directory must belong to your user and must not be group- or world-writable. `--record-ownership` cannot be combined with `--check` or `--reuse-matching`. The private manifest at `${recorded_stage}.ownership.json` maps staged plist filenames to SHA-256 hashes of their rendered contents. It records only the staged files; it does not install or start any jobs.

To provision plist files at absent destinations, follow [managed jobs](managed-jobs.md) using the recorded stage. Preview first. Apply publishes files but does not bootstrap jobs. It refuses existing destinations rather than adopting or replacing them. If using managed jobs, do not overwrite or edit its plist files (including the LiteLLM plist) in place; review how the service will get its private environment before publishing a batch.

Alternatively, for manual PostgreSQL installation, use the `install` commands below only if the destination plist is absent. If you used managed jobs, skip the `install` commands. In either case, bootstrap only if the label is not already loaded.

Set `PG_BIN` to the resolved PostgreSQL bin directory (for example, `PG_BIN=$(sh gateway/resolve-postgres.sh 18.3)` from the repository root). For a custom installation, export `OPENCODE_STACK_POSTGRES_BIN` during setup and in the service environment.

```sh
install -d -m 700 "$HOME/Library/LaunchAgents"
install -m 600 "$stage_dir/local.opencodestack.postgres.plist" \
  "$HOME/Library/LaunchAgents/local.opencodestack.postgres.plist"
launchctl bootstrap "gui/$(id -u)" \
  "$HOME/Library/LaunchAgents/local.opencodestack.postgres.plist"
"$PG_BIN"/pg_isready -h 127.0.0.1 -p 4414
```

The [service launcher](../../gateway/run-service.sh) creates a PostgreSQL socket in the runtime directory. The initialized cluster uses peer authentication on the local socket and SCRAM-SHA-256 over TCP. On a **new, empty cluster**, connect over the socket as the macOS account that ran `initdb`:

```sh
"$PG_BIN"/psql -X -v ON_ERROR_STOP=1 \
  -h "$live_gateway/runtime" -p 4414 -d postgres
```

At the interactive prompt, create the application role and database. Choose the password only when `\password` prompts you. The application role owns this new database, so the proxy can initialize and update its schema. Coordinate with the database owner before applying these steps to any existing database.

```sql
CREATE ROLE opencode_stack LOGIN;
\password opencode_stack
CREATE DATABASE opencode_stack OWNER opencode_stack;
\q
```

Verify the role over TCP. This command prompts for the password and passes no credentials in its arguments:

```sh
"$PG_BIN"/psql -X -W \
  -h 127.0.0.1 -p 4414 -U opencode_stack -d opencode_stack \
  -c 'SELECT current_database(), current_user;'
```

Save the application database URL in your local secret store. Use the role and database above, TCP port 4414, and a correctly URL-encoded password. If this is a migration, keep the previous database backup and database encryption key together. Fresh-only SQL does not restore or migrate an existing installation.

## Provision the gateway and client credentials

Set up the device-local secret references before enabling LiteLLM. The launcher requires the database URL and master key in its process environment. It also supports reading the existing Mac's upstream token from Keychain.

| Item | Provisioning point |
| --- | --- |
| Database credentials | Supply `DATABASE_URL` for the dedicated local PostgreSQL database through approved device-local secret injection. |
| Gateway administration and encryption | Supply `LITELLM_MASTER_KEY`. Preserve the existing `LITELLM_SALT_KEY` when importing an encrypted database or OAuth state. The launcher uses the master key as a fallback salt on a clean setup. |
| Upstream inference credential | Create a scoped token for your authorized upstream and reference it from the corresponding LiteLLM adapter. The existing EnMaaS example reads `ENMAAS_KEY` directly or through `ENMAAS_KEYCHAIN_SERVICE`, `ENMAAS_KEYCHAIN_ACCOUNT`, and `ENMAAS_KEYCHAIN_PATH`. An alternative deployment should use its own protected variable and secret injection. |
| OpenCode model key | Create a scoped LiteLLM virtual key for `auto`, the compatibility alias `work` and any required recovery routes. Supply it to the OpenCode process as `OPENCODE_GATEWAY_KEY`. Use a separate scoped key for testing. |
| Optional catalog or MCP keys | Choose approved grants after the gateway is running. Keep the aggregate MCP key independent from inference keys. |

### Select a launcher mode and supply credentials to launchd

Set exactly one selector in the LiteLLM **service** environment before starting or restarting the updated launcher:

- **Generated profile (recommended):** Set `OPENCODE_STACK_PROFILE` to the absolute path of your private provider input JSON and leave `OPENCODE_STACK_LEGACY` unset. Startup regenerates `runtime/profile-litellm.json` and `runtime/profile-opencode.json` with no-paid preflight and account recovery enabled. Use verified local or included routes only; paid routes are not supported in this mode ([admission follow-up #5](https://github.com/gr3enarr0w/opencode-stack/issues/5)). An inactive setup bundle is not automatically used by the service.
- **Legacy compatibility (EnMaaS example):** Set `OPENCODE_STACK_LEGACY=1` and leave `OPENCODE_STACK_PROFILE` unset to use the tracked `litellm.json` with its existing policy and credential checks. Do not use this as a generic provider template. The rollback broker also requires `OPENCODE_STACK_LEGACY=1` and an explicit `OPENCODE_BROKER_MONTHLY_BUDGET_USD` in its service environment.

The launcher refuses to start if both selectors are unset, both are set, or the selected value is invalid. An empty value is not unset. Failed generated preflight does not fall back to legacy or start with old generated output. See [launcher modes](provider-profiles.md#choose-a-mode-for-the-installed-gateway).

The tracked LiteLLM plist does not supply these selectors or private values. launchd does not inherit your interactive shell startup files. Use a device-local wrapper or equivalent approved injection in the service environment.

This **generated-profile example** uses two generic password items in the login Keychain. The service labels are illustrative. Store the complete database URL and master key in those items, and test access as the same logged-in user that runs the service.

Save the wrapper outside the checkout, for example `~/.config/rex/gateway-private/start-litellm.sh`. Restrict its directory to mode `700` and the executable to mode `700`. The file contains service names and paths only.

```sh
#!/bin/sh
set -eu
umask 077

gateway_dir="$HOME/.config/rex/gateway"
keychain="$HOME/Library/Keychains/login.keychain-db"
account=$(/usr/bin/id -un)

read_keychain_item() {
  /usr/bin/security find-generic-password -w \
    -s "$1" -a "$account" "$keychain"
}

DATABASE_URL=$(read_keychain_item 'opencode-stack/database-url')
LITELLM_MASTER_KEY=$(read_keychain_item 'opencode-stack/litellm-master-key')
unset OPENCODE_STACK_LEGACY
OPENCODE_STACK_PROFILE="$HOME/.config/rex/gateway-private/providers.json"

: "${DATABASE_URL:?Missing database URL}"
: "${LITELLM_MASTER_KEY:?Missing LiteLLM master key}"

export DATABASE_URL LITELLM_MASTER_KEY OPENCODE_STACK_PROFILE
exec /bin/sh "$gateway_dir/run-service.sh" litellm
```

For a credentialed profile, resolve and export the variable named by its `api_key_env` in the same private wrapper. When importing encrypted state with a distinct `LITELLM_SALT_KEY`, resolve and export the existing salt too. Check Keychain access controls if the wrapper works interactively but not from launchd.

With **manual plist installation**, use the wrapper's absolute path as the sole `ProgramArguments` item in the rendered LiteLLM plist. Do not put secret values in plists, arguments, or logs, and do not overwrite managed files to make this change. Keep LiteLLM bound to loopback. After validating the plist with `plutil -lint`, bootstrap it in the same user domain as PostgreSQL and check [what is running](../reference/verification.md#verify-the-running-installation). File provisioning alone does not wire the wrapper or activate the gateway.

## Review routing policy before activation

For generated profiles, review the approved endpoint, API dialect, exact model, reasoning effort, and tool and image support for every route and its ordered fallbacks. Keep unreviewed routes disabled. Use [the tier setup guide](provider-profiles.md#route-through-existing-tiers) for dynamic `auto` and `work`, and keep the default eligible when the classifier is unavailable. A fixed profile does not classify requests.

For the **legacy EnMaaS example only**, see the [gateway runbook](../../gateway/README.md#enmaas-client-configuration) and [model evaluation and paid admission](evaluate-models-and-budgets.md). Its [paid admission](../../gateway/paid_admission.py), [attachment routing](../../gateway/attachment_routing.py), and [work routing](../../gateway/work_routing.py) hooks are not generic generated-profile features. Preserve admission denials and scope checks; do not transplant its rates, aliases, or allowlists to another provider.

## Preview a reversible profile migration

From the checkout, run `python3 gateway/migrate_profile.py preview --profile PATH` to list proposed additions from a profile generated by `provider_profiles.py`. The migration adds missing template keys and preserves existing values, including existing arrays. Review paths and permissions in the preview before running `python3 gateway/migrate_profile.py apply --profile PATH`. Use the generated client `opencode.json` from your own machine. The tool retains an existing model choice. Preview and apply stop if provider lists exclude `local-gateway`, if the merged `auto` or `work` model is invalid, or if gateway settings or MCP permissions conflict. Review the reported setting and rerun preview. The tool never widens provider access to resolve a conflict. Close other configuration editors during migration. This only changes the profile; it does not install packages or start services. It saves the original bytes in a private `.opencode-stack-migration.json` alongside the profile. Keep that backup private: it may contain your existing configuration.

From the same checkout, run `python3 gateway/migrate_profile.py rollback` to restore the original profile or remove a newly created one. Use the same `--home` as for apply if you selected a different home. This is client-file rollback only. It does not change the launcher's mode or restart services. Rollback refuses to overwrite subsequent changes. Repeat setup and rollback check the migration record, canonical base64 and JSON snapshots. The profile and backup must be regular files owned by the current user with one link and no group or world write bits. If verification fails, preserve both files and compare them privately with a trusted copy before attempting recovery. These consistency checks cannot authenticate a rewritten record. A repeated apply is a no-op while the migrated profile is unchanged. The tool accepts `--home PATH` for an isolated test home. JSONC profiles and separate configuration files are not merged; review them manually.

## Connect OpenCode and optional tools

Back up the active OpenCode config. In generated mode merge the launcher's `runtime/profile-opencode.json`, preserving existing model choices, permissions, plugins and instructions. Use the [tracked OpenCode template](../../gateway/opencode/opencode.json) as a legacy reference. Repoint local plugin and instruction paths as needed. Verify the effective selection from a fresh process; choose `local-gateway/auto` if you intend to use Auto, and retain `work` for existing clients.

Wire optional connectors and skills separately. The following integrations are examples from the historical deployment, not first-install requirements:

- Use approved authorization flows for Artificial Analysis and Atlassian Rovo. Recreate the service grants and aggregate LiteLLM MCP key for this account. Do not assume the old OAuth state transfers.
- Provision the Grounded Docs listener and its index if you rely on it. The LiteLLM template points to the listener, but the preparation script does not install it.
- For automatic catalog refresh, render the optional discovery and catalog LaunchAgents and set their approved Keychain account and service references. [Refresh the catalog manually](evaluate-models-and-budgets.md) before loading scheduled jobs.
- Bring over the reviewed skill catalog and configure its source paths and permissions. Review [OpenCode settings](../../gateway/OPENCODE_REVIEW.md) for the current installation's optional features and decisions.

## Verify the device before relying on it

**Fixture evidence:** From the checkout, run `./test.sh` without hosted credentials. With the managed OpenCode binary, Engram and local Strands available, `./test.sh --integration` also exercises isolated client state against those local services. If needed, set `OPENCODE_STACK_TEST_PYTHON` to the installed LiteLLM virtual environment's Python. See the [verification inventory](../reference/verification.md#verification-inventory) for what each suite covers.

**Live evidence:** Follow the [running-state checks](../reference/verification.md#verify-the-running-installation) after starting and again after restarting the services. Record what was loaded and which alias the client selected. Hosted attribution and connector checks need separate authorization; mark them unverified if you cannot run them. Keep device secrets, database, logs and feedback exports outside Git.

## Review rollback and cleanup separately

From the checkout, review what the cleanup preview can verify:

```sh
python3 gateway/preview_install.py --home "$HOME"
```

This read-only inventory identifies the migration-verified client profile, any applied, intact managed LaunchAgent batch, and its service-lifecycle journal separately, and retains other known resources as unverified. Drift, an interrupted or unverifiable migration record, an incomplete, drifted, linked or untrusted managed batch, or a pending, mismatched, linked or untrusted lifecycle journal returns a nonzero status. Stop and inspect rather than treating presence as permission to remove a file. The inventory does not cover every resource on the machine or delete anything.

- **Client settings:** Use the [profile rollback](#preview-a-reversible-profile-migration) for a recorded migration, or restore your own reviewed backup for manual edits. For an [Auto YAML migration](provider-profiles.md#migrate-an-installed-profile), restore each matching settings and client backup before restarting.
- **Gateway mode:** Restore the prior input and matching client configuration. If returning to the tracked config, explicitly unset `OPENCODE_STACK_PROFILE`, set `OPENCODE_STACK_LEGACY=1` in the service environment, and restart. If returning to a generated profile, unset legacy and select the prior private input. Recheck the running service and scoped roster after either change.
- **LaunchAgent files:** Stop any jobs you started before removing their files. Use [managed rollback](managed-jobs.md#file-backup-and-recovery) only for a recorded managed batch; it refuses drift, does not unload anything, and refuses once a service-lifecycle journal exists. Manually installed files, runtime state, databases, and grants are not covered.
- **Trial:** Use [trial discard](trial.md#discard-the-trial) to move trial state aside without changing the ordinary client or stopping a gateway.

[All how-to guides](../how-to.md)
