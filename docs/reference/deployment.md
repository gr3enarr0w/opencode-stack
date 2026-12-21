# Deployment and configuration

Versions, paths, process endpoints, and credential references. See the [reference index](../reference.md) for related sections.

## Deployment interfaces

| Component | Profile input | Interface |
| --- | --- | --- |
| OpenCode | Local gateway base URL, scoped client key, configured model alias | OpenAI-style Chat Completions for this client adapter, including the streaming behavior and model capabilities declared in its config |
| LiteLLM | Local listener, PostgreSQL connection, admin credential, native router configuration and callback modules | Client inference and MCP endpoints plus provider-specific upstream adapters |
| Strands | Runtime, model tag, and System One endpoint | Local classifier request and response. Preserve the installed System One contract if changing the local classifier runtime. |
| Engram | Local executable, private state, and OpenCode plugins | Local memory and reviewed feedback. No inference-provider credential is passed to the Engram executable. |

The profile supplies hosts, ports, actual model and service identifiers, and a distinct upstream credential. See [Upstream provider profile](provider-profile.md) for the adapter dependencies.

## Current Mac example versions and endpoints

| Component | Version or identifier | Endpoint or execution context |
| --- | --- | --- |
| OpenCode CLI | `@opencode/cli@latest` | Local CLI. Default model is `local-gateway/auto`. |
| LiteLLM Community | `litellm[proxy]==1.113.4` | `http://127.0.0.1:4412`, with `/v1` for inference and `/mcp` for tool discovery and calls |
| Ollama and Strands | `strands-decider:2b-nvfp4` | Ollama at `http://127.0.0.1:11434`. The System One endpoint is `/v1/systemone`. LiteLLM calls the `strands-decider-local` deployment. |
| PostgreSQL | Homebrew PostgreSQL 18.3 baseline | `127.0.0.1:4414` with a dedicated cluster for LiteLLM |
| Engram | v3.7.2 verified | Local executable called by OpenCode’s memory plugin |
| OpenCode Dynamic Context Pruning | `@tarquinen/opencode-dcp@3.2.2` | OpenCode plugin. The project also enables native compaction. |
| Grounded Docs | Installed local MCP package | `http://127.0.0.1:4418/mcp` behind LiteLLM |
| Previous broker | Local Python service | `127.0.0.1:4411`, retained for rollback |
| Laya | `laya[serve]==0.6.0` | Optional classifier service on `127.0.0.1:4413` |
| SkillRouter research pilot | Vendored upstream revision | Optional local service on `127.0.0.1:4417` |

The normal inference path uses native LiteLLM Auto Router and Strands. Laya and the SkillRouter pilot have their own experiments and are outside that path. Python tooling uses Python 3.12. Testing also uses Node.js with TypeScript test support. The full dependency pins and vendored revision are recorded in [versions.json](../../gateway/versions.json) and [SkillRouter upstream notes](../../gateway/SkillRouter/UPSTREAM.md).

## Current Mac example source and installed files

| Item | Tracked checkout | Current installation or generated location |
| --- | --- | --- |
| Gateway models, pricing, and MCP configuration | [gateway/litellm.json](../../gateway/litellm.json) | `~/.config/rex/gateway/litellm.json` |
| OpenCode model, routing and memory plugins, limits, permissions | [gateway/opencode/opencode.json](../../gateway/opencode/opencode.json) and [plugin sources](../../gateway/opencode/plugins/) | `~/.config/opencode/opencode.json` and local plugin packages under `~/.config/rex/gateway/opencode/plugins/` |
| DCP settings and handoff instructions | [gateway/opencode/dcp.jsonc](../../gateway/opencode/dcp.jsonc) and [sprint instructions](../../gateway/opencode/sprint-instructions.md) | `~/.config/opencode/dcp.jsonc` and the live project’s configured instruction files |
| LaunchAgent configuration | `gateway/local.opencodestack.*.plist` templates | `~/Library/LaunchAgents/local.opencodestack.*.plist` |
| Database, virtual environments, model snapshots, logs | Generated locally | `~/.config/rex/gateway/runtime/` |
| OpenCode task results and sprint handoffs | Generated locally | `${XDG_STATE_HOME:-~/.local/state}/opencode/routing/outcomes.jsonl` and `${XDG_STATE_HOME:-~/.local/state}/opencode/sprint-handoffs/` |
| LiteLLM task usage and routing telemetry | Generated locally | `~/.config/rex/gateway/runtime/work-task-usage.jsonl` |
| Engram policy and reviewed feedback | Generated locally | `~/.engram/opencode-policy/policy.sqlite3`, `decisions.sqlite3`, and the `engram/` state subdirectory, with notes scoped by project |

The repository is a source baseline. Editing files under `~/Development/opencode-stack` does not deploy them to the existing installation. Tracked LaunchAgent templates use `__OPENCODE_STACK_GATEWAY__` for the installation directory. Service startup and optional preparation are defined in [run-service.sh](../../gateway/run-service.sh) and [prepare-local.sh](../../gateway/prepare-local.sh).

### Configuration and credentials

| Variable | Reader and purpose |
| --- | --- |
| `OPENCODE_GATEWAY_KEY` | The tracked OpenCode template references this scoped LiteLLM inference key. |
| `LITELLM_MASTER_KEY` | LiteLLM administrative credential. |
| `DATABASE_URL` | Connection string for LiteLLM’s private PostgreSQL database. |
| `ENMAAS_KEY` | **Current Mac example only.** The inference credential referenced by EnMaaS deployments. A different upstream profile supplies its own configured credential reference. |
| `ENMAAS_KEYCHAIN_SERVICE`, `ENMAAS_KEYCHAIN_ACCOUNT`, `ENMAAS_KEYCHAIN_PATH` | **Current Mac example only.** Optional EnMaaS login Keychain lookup. Setting the service makes the account and path required. |
| `LITELLM_SALT_KEY` | Existing encryption salt used by LiteLLM. The launcher falls back to the master key when the salt is unset. |
| `AA_API_KEY` | Artificial Analysis API credential. The catalog launcher falls back to a login Keychain lookup. |
| `AA_KEYCHAIN_SERVICE`, `AA_KEYCHAIN_ACCOUNT`, `AA_KEYCHAIN_PATH` | Override the service name, current login account, or login Keychain path used by catalog credential lookup. |
| `OPENCODE_STACK_TEST_PYTHON` | Override the Python executable selected by [test.sh](../../test.sh). |

The repository contains deployment metadata and credential references. Credential material, local state, and private feedback exports belong in the local installation. The LiteLLM config enables fail-closed budget enforcement and disables prompt storage in spend logs.

## Fresh-device installation inputs

| Input | Required for | Installation profile |
| --- | --- | --- |
| Checkout and a new or existing OpenCode config | All profiles | The checkout is the source. Deploy or merge config explicitly, preserving other installed providers and policy rules. Resolve both plugin paths and instruction paths in the active config. |
| Python 3.12 at `/Library/Frameworks/Python.framework/Versions/3.12/bin/python3`, Node.js/npm, and `uv` | Runtime preparation | These are the executable paths and package tools used by `prepare-local.sh`. Node.js also runs the TypeScript tests. |
| OpenCode `@opencode/cli@latest` and LiteLLM Community `1.113.4` | Inference runtime | Use the [tested CLI update workflow](../how-to/update-opencode.md) and the pinned LiteLLM package. Native OpenCode integration tests expect `~/.local/bin/opencode`. |
| Homebrew PostgreSQL 18.3 | Inference runtime | The launcher resolves the pinned version from Homebrew on Apple Silicon or Intel, or from `OPENCODE_STACK_POSTGRES_BIN`. Set the override in the service environment as well as during setup. Prepare a local cluster, role, and LiteLLM database with a machine-local `DATABASE_URL`. |
| Ollama with `strands-decider:2b-nvfp4` | Four-tier routing, skill selection, Engram classification | Provide loopback System One at `127.0.0.1:11434/v1/systemone`. The current release expects this model tag and endpoint. |
| LiteLLM administrative credential, provider credential, and scoped inference key | Authenticated inference | Provision the selected provider’s credential for the new installation. Set the production key’s model scope and budget window to match the chosen profile. For the Mac example, the provider credential is `ENMAAS_KEY`. Set up a separate testing key for separately authorized paid smokes. |
| DCP plugin pin and `gateway/opencode/dcp.jsonc` | Full compaction setup | OpenCode can use native compaction independently of the optional DCP plugin. |
| Engram v3.7.2 at `~/.local/bin/engram` | Local memory and preference form integration | The plugin writes to a fresh private local state directory when needed. Prior memories and review exports are separate data, outside the repository. |
| MCP key, upstream grants, and any local MCP servers | Tool discovery and calls | Provision a distinct LiteLLM MCP key, initialize the intended OAuth grants, and run Grounded Docs if that server is enabled. Its process is separate from the tracked core launcher. |
| Artificial Analysis key and two catalog LaunchAgents | Scheduled catalog refresh | Optional for inference. Fill in the deployment path, use the local Keychain or environment credential, and create writable runtime state. |
| Previous broker, Laya, and SkillRouter pilot | Rollback and research | Optional. The preparation script currently includes Laya installation and public model download even though the native route uses Strands. Grounded Docs and SkillRouter pilot jobs are outside the tracked set of LaunchAgent templates. |

The tracked preparation script creates a runtime directory and checks the PostgreSQL binary version. It does not supply company credentials, create LiteLLM scoped keys, start Ollama, install Engram, or load the LaunchAgents. See [deployment how-to](../how-to.md) for the workflow.
