# Set up the stack on a new Mac

Use this guide to reproduce the architecture with an upstream model provider you are authorized to use. The repository contains pinned dependencies, templates, and local tests. It does not ship credentials, the PostgreSQL database, hosted-provider access, the Ollama model cache, or connector OAuth grants. The documented local tests passed on the existing Mac. Fresh-device provisioning remains a manual workflow and has not been tested end to end.

Run the [installer preflight](installer-preflight.md) to inspect prerequisites and existing installations before setup.

## Gather the prerequisites

- A Mac that can run the managed OpenCode binaries and host the local 2B Strands model. The checked-in scripts assume Apple silicon paths for Homebrew PostgreSQL. Verify and adapt those paths on a different installation.
- [CPython 3.12](installer-preflight.md), Node.js with TypeScript test support, npm, uv, Git, and Homebrew PostgreSQL matching [versions.json](../../gateway/versions.json).
- An Ollama build that serves the [Strands Decider](../reference.md) protocol and the exact `strands-decider:2b-nvfp4` checkpoint. The presence of an Ollama binary or a similar model name is insufficient to verify that it can serve the decision calls.
- A verified Engram binary installed at `~/.local/bin/engram` if you want memory forms and the Engram integration fixture. The repository does not install or pin Engram.
- An authorized upstream base URL, scoped credential, chosen API dialect, exact model IDs, and published input and output rates for any enabled paid model.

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

Review the source's [provider and connector configuration](../../gateway/litellm.json) before activation. In this checkout it is a worked example for the existing Mac's EnMaaS deployments. Use the matching provider adapter and approved placeholder references for your device. Never copy live upstream credentials, former Keychain records, or resolved tokens into the JSON.

## Stage the local runtime

From the installed gateway directory, run the tracked [preparation script](../../gateway/prepare-local.sh) after you have the prerequisite tools. It probes a loopback bind, tests and installs the latest stable OpenCode CLI and Python services into the private runtime, downloads the Laya weights, checks the PostgreSQL version, and initializes an empty cluster if needed.

```sh
cd "$HOME/.config/rex/gateway"
sh prepare-local.sh
"$PWD/runtime/opencode/node_modules/.bin/opencode" --version
```

Before updating the runtime, the script checks the LaunchAgent templates and any existing `runtime/launchagents-stage` directory. After successful preparation it stages the jobs there for review. Repeat runs reuse identical files only if the stage directory and files belong to the current user and have no group or world write bits. A partial or modified stage stops preparation before the CLI update. Inspect the differences, move the existing stage to a private backup location and rerun preparation if you want the current templates. A failed dependency install may leave a partial runtime. The script never changes active jobs.

The script downloads dependencies and writes runtime state. Laya and the previous broker are optional fallback components. Preparing Laya does not select it as the active classifier. The script does not install Homebrew, Ollama, or Engram, set the user CLI path, provision database application credentials, create LiteLLM virtual keys, or load LaunchAgents. Make the managed OpenCode executable available at `~/.local/bin/opencode` if you plan to run the integration fixtures. Preserve an existing binary before changing that path. [Link the managed CLI and enable daily checks](update-opencode.md).

Start Ollama with its installed local startup mechanism. Fetch the exact configured checkpoint using an Ollama build that supports it, then verify it is listed locally.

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

After validation, install the PostgreSQL plist for the logged-in user and bootstrap it only if the label is not already loaded.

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

### Supply credentials to launchd

The tracked LiteLLM plist cannot supply these private values on its own. launchd starts jobs independently of interactive shell startup files such as `.zshrc`. Use a device-local wrapper or equivalent approved mechanism to resolve references for the service process.

The following example uses three generic password items in the login Keychain. Create the items with your approved Keychain workflow under the current Mac account. The service names are labels for the items and can be changed together with the wrapper. Store the complete database URL, master key, and authorized credential as their respective values. Test access as the same logged-in user under which the service will run.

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
UPSTREAM_GATEWAY_API_KEY=$(read_keychain_item 'opencode-stack/upstream-api-key')

: "${DATABASE_URL:?Missing database URL}"
: "${LITELLM_MASTER_KEY:?Missing LiteLLM master key}"
: "${UPSTREAM_GATEWAY_API_KEY:?Missing upstream credential}"

export DATABASE_URL LITELLM_MASTER_KEY UPSTREAM_GATEWAY_API_KEY
exec /bin/sh "$gateway_dir/run-service.sh" litellm
```

Match `UPSTREAM_GATEWAY_API_KEY` to the adapter's config reference, for example `os.environ/UPSTREAM_GATEWAY_API_KEY`. Keep the gateway bound to loopback. A local-only provider can omit the upstream credential and its check when the adapter needs no key. If you are importing encrypted state with a distinct `LITELLM_SALT_KEY`, resolve and export that existing value through the same mechanism before startup. Check Keychain access controls when an interactive read succeeds but the LaunchAgent cannot resolve an item.

Use the wrapper's absolute path as the sole `ProgramArguments` item in the rendered LiteLLM plist. Do not put secret values in the plist, arguments, or logs. After validating the installed plist with `plutil -lint`, bootstrap it in the same user domain as PostgreSQL and check [loopback liveness](operate-services.md). Before using a different upstream provider with the production profile, update and test its admission guard and model allowlists. The local smoke proxy above is the credential-free adapter check.

## Adapt provider routing and price controls before activation

1. Configure only approved deployments. Match endpoint, API dialect, model ID, reasoning effort, context, and image or tool capabilities. Keep unreviewed routes blocked. Retain the `work` alias and the local `strands-decider-local` deployment.
2. Record the actual company price for each enabled deployment and the corresponding per-token rates in LiteLLM. Set appropriately scoped budget windows and use disposable fixtures to check free recovery, ordered fallback, and refusal when reserves cannot be made.
3. Review [paid admission](../../gateway/paid_admission.py), [attachment routing](../../gateway/attachment_routing.py), and [work routing](../../gateway/work_routing.py) for deployment-specific scopes and allowlists. The current example checks EnMaaS URLs, specific alias names, approved image models, and existing budget windows. Switching providers requires code and fixture updates alongside the deployment JSON. Preserve the denial behavior until the replacement is verified.
4. Confirm the separate testing credential and smoke-test authorization before any real billable request. Follow [model evaluation and paid admission](evaluate-models-and-budgets.md) for the checks to record.

### Worked example for the existing Mac

For this Mac's EnMaaS integration, use the approved EnMaaS base URL, company rates, and the scope already documented in the [gateway runbook](../../gateway/README.md#enmaas-client-configuration). The [reference](../reference.md) records its aliases and budget windows. Treat them as example policy values when provisioning a different provider.

## Preview a reversible profile migration

From the checkout, run `python3 gateway/migrate_profile.py preview --profile PATH` to list proposed additions from a profile generated by `provider_profiles.py`. The migration adds missing template keys and preserves existing values, including existing arrays. Review paths and permissions in the preview before running `python3 gateway/migrate_profile.py apply --profile PATH`. Use the generated client `opencode.json` from your own machine. The tool retains an existing model choice. Preview and apply stop if provider lists exclude `local-gateway`, if the merged `auto` or `work` model is invalid, or if gateway settings or MCP permissions conflict. Review the reported setting and rerun preview. The tool never widens provider access to resolve a conflict. Close other configuration editors during migration. This only changes the profile; it does not install packages or start services. It saves the original bytes in a private `.opencode-stack-migration.json` alongside the profile. Keep that backup private: it may contain your existing configuration.

Run `python3 gateway/migrate_profile.py rollback` to restore the original profile or remove a newly created one. Rollback refuses to overwrite subsequent changes. Repeat setup and rollback check the migration record, canonical base64 and JSON snapshots. The profile and backup must be regular files owned by the current user with one link and no group or world write bits. If verification fails, preserve both files and compare them privately with a trusted copy before attempting recovery. These consistency checks cannot authenticate a rewritten record. A repeated apply is a no-op while the migrated profile is unchanged. The tool accepts `--home PATH` for an isolated test home. JSONC profiles and separate configuration files are not merged; review them manually.

## Connect OpenCode and optional tools

Merge the [tracked OpenCode template](../../gateway/opencode/opencode.json) into the new device's user config under `~/.config/opencode`. Back up existing settings first. Repoint local plugin packages and instruction files to the installed files if the relative paths no longer resolve from the active config. Merge provider and tool policies with the host configuration and verify the resulting permission rules. Load the pinned DCP plugin and select `local-gateway/auto` from a fresh OpenCode process.

The checked-in OpenCode template covers the gateway and local plugins. Wire optional connector and skill integrations separately if you need to match this Mac:

- Use approved authorization flows for Artificial Analysis and Atlassian Rovo. Recreate the service grants and aggregate LiteLLM MCP key for this account. Do not assume the old OAuth state transfers.
- Provision the Grounded Docs listener and its index if you rely on it. The LiteLLM template points to the listener, but the preparation script does not install it.
- For automatic catalog refresh, render the optional discovery and catalog LaunchAgents and set their approved Keychain account and service references. [Refresh the catalog manually](evaluate-models-and-budgets.md) before loading scheduled jobs.
- Bring over the reviewed skill catalog and configure its source paths and permissions. Review [OpenCode settings](../../gateway/OPENCODE_REVIEW.md) for the current installation's optional features and decisions.

## Verify the device before relying on it

1. From the checkout run `./test.sh`. Confirm the Python and plugin unit tests pass without a hosted request.
2. With the managed OpenCode binary, Engram, and local Strands listener available, run `./test.sh --integration`. Confirm the isolated task signals and Engram forms work. The gateway's installation path may require `OPENCODE_STACK_TEST_PYTHON` to point to the installed LiteLLM virtual environment.
3. Check that LiteLLM binds to loopback, the scoped key discovers `auto` and `work`, and the current OpenCode session resolves that alias. Validate enabled connector access with an [authorized MCP read](verify-mcp.md).
4. After authorization, run a small provider smoke request on each newly approved real route. Record the effective deployment, response, and accrued charge when available. Use the local fixtures for budget exhaustion and outage scenarios.
5. After restarting the user services, verify they still start from the new paths and reload the expected model configuration. Keep the new device's secrets, database, logs, and feedback exports outside Git.

For an upgrade or cleanup review, run `python3 gateway/preview_install.py --home "$HOME"` from the repository root. The read-only preview identifies the migration-verified profile and retains other known resources as unverified. Drift or an interrupted or unverifiable migration returns a nonzero status and requires manual review. It does not remove or modify anything. This inventory does not cover every resource on the machine.

[All how-to guides](../how-to.md)
