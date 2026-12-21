# Check the local services

Use this procedure to locate a startup failure without changing launch definitions or sending an inference request.

## Check the gateway and run tests

Check the installed LiteLLM LaunchAgent and its loopback liveness endpoint:

```sh
launchctl print "gui/$(id -u)/local.opencodestack.litellm" >/dev/null
curl --fail --silent --show-error http://127.0.0.1:4412/health/liveliness
```

If the endpoint is unavailable, check the installed PostgreSQL service, the existing LaunchAgent, and the credential references used by [run-service.sh](../../gateway/run-service.sh). Run the checks locally. The LaunchAgent output and local logs can contain private configuration.

After confirming the listener belongs to the intended gateway, supply the scoped `OPENCODE_GATEWAY_KEY` in the environment and check a generated or migrated client from the repository root.

```sh
python3 -B gateway/check_install.py --client "$HOME/.config/opencode/opencode.json"
```

This read-only check requires the generated adapter, environment key reference, Auto default and local gateway settings. It rejects a disabled or excluded gateway provider or a missing key before making any network request. After local validation, it sends one `GET /v1/models` with the supplied key to IPv4 loopback, with no redirects or billable inference. Use `--port` only for a trusted alternate local listener. A deliberately retained custom default or a file-based key reference will fail this generated-profile check.

Success means the supplied file passed the static checks and the listener returned `auto` and the legacy `work` alias in its roster. It does not prove the listener's identity, that it enforced authentication, or that the key can invoke either alias. It also does not resolve OpenCode overrides, verify plugin loading, or exercise upstream inference, routing, fallbacks, or budgets. The checkout's loopback fixture checks request behavior and redaction without contacting a live LiteLLM service.

Use the checkout test runner for changes:

```sh
cd "$HOME/Development/opencode-stack"
./test.sh
./test.sh --integration
```

The integration option requires the installed OpenCode CLI, Engram, and the local Strands listener. For a clean checkout, install the LiteLLM pin from [versions.json](../../gateway/versions.json) into a Python 3.12 virtual environment. Set `OPENCODE_STACK_TEST_PYTHON` to override the interpreter if needed.

### Diagnose a startup or connectivity failure

Check dependencies independently before restarting the gateway. PostgreSQL is the dedicated local cluster on port 4414. Ollama hosts the pinned Strands classifier on port 11434.

Set `PG_BIN` to the resolved PostgreSQL bin directory (for example, `PG_BIN=$(sh gateway/resolve-postgres.sh 18.3)` from the repository root). For a custom installation, export `OPENCODE_STACK_POSTGRES_BIN` during setup and in the service environment.

```sh
"$PG_BIN"/pg_isready -h 127.0.0.1 -p 4414
curl --fail --silent --show-error http://127.0.0.1:11434/api/tags |
  grep -Fq 'strands-decider:2b-nvfp4'
```

A successful first check reports that PostgreSQL accepts connections. A successful second check finds the pinned model in the local catalog. If either dependency is down, use its installed startup mechanism before restarting LiteLLM. The PostgreSQL LaunchAgent label is `local.opencodestack.postgres`. The checkout's LaunchAgent files are templates. Before loading a new one, render `__OPENCODE_STACK_GATEWAY__` as the intended absolute installation path, merge the host-specific service settings and Keychain references, and validate the rendered file with `plutil -lint`. Use the already installed definitions for the current setup. The [service launcher](../../gateway/run-service.sh) gives the exact startup prerequisites.

When health succeeds but OpenCode fails, confirm a fresh session uses `local-gateway/auto` and that the active local provider points to `http://127.0.0.1:4412/v1`. Check connector grants separately for MCP failures. Liveness only proves the gateway accepts connections. If authorization fails, confirm the key reference and scope before retrying. If an authorized model is unavailable, check its deployment state, the request's required modality, and the actual fallback or budget outcome in the private runtime usage file.

## Restart only the affected service

Confirm your user LaunchAgent is loaded before restarting it. If the PostgreSQL probe fails, restore the installed PostgreSQL service before touching LiteLLM. If only the Strands catalog check fails, inspect the local Ollama service and selected model pin. Restart LiteLLM after its dependencies recover if the liveness check still fails. Use the bounded readiness and rollback commands in [Deploy a configuration change](deploy-config.md).

| Result | Check next |
| --- | --- |
| LaunchAgent unavailable | Confirm the per-user domain and the installed label. Avoid loading the checkout template directly. |
| Gateway unhealthy, PostgreSQL ready | Check the installed config policy and references to the database URL, master key, and provider credential. |
| Gateway healthy, OpenCode fails | Check the resolved OpenCode provider, model alias, and key scope from a fresh process. |
| Model catalog available, classification fails | Check that Ollama can serve the pinned Strands model and run the loopback routing fixture. |
| Inference works, MCP fails | Check the connector's grant and scoped access with an authorized read. |

[All how-to guides](../how-to.md)
