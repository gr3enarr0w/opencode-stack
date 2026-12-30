# OpenCode stack

Local OpenCode V2 and LiteLLM routing with Strands, Engram feedback, catalog refresh, and the curated skill catalog.

## Documentation

- [Tutorial](docs/tutorial.md) — take the local checkout through its first verification and OpenCode use.
- [How-to guides](docs/how-to.md) — operate the stack, troubleshoot it, review decisions, and update models.
- [Reference](docs/reference.md) — look up versions, paths, ports, routing rules, budgets, and feedback formats.
- [Explanation](docs/explanation.md) — understand how OpenCode, LiteLLM, Strands, and Engram fit together.

The [setup checklist](gateway/CHECKLIST.md) tracks remaining work separately from the historical EnMaaS examples in the [gateway runbook](gateway/README.md). See the [verification matrix](docs/reference/verification.md) for fixture coverage and separate live checks.

## Run tests

Run `./test.sh` for Python unit and regression tests plus OpenCode plugin unit tests. The runner needs Node.js with TypeScript test support and Python 3.12 with the pinned LiteLLM Community dependency in [versions.json](gateway/versions.json). It reuses the existing gateway virtual environment when available. On a clean checkout, install the pinned dependency into `.venv`, or set `OPENCODE_STACK_TEST_PYTHON` to a compatible executable. Default tests use fixtures without company credentials or paid calls.

For a fresh source checkout without the installed gateway virtual environment, create a test environment once:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install 'litellm[proxy]==1.113.4'
./test.sh
```

See [versions.json](gateway/versions.json) for the pin when updating the stack. Dependency installation uses the package registry. The test commands themselves use local fixtures.

`./test.sh --signoff` runs the common suites once, then checks both fixture and live local services for one OpenCode binary. It keeps shared gateway probes in order and runs independent scenarios with four workers. Set `OPENCODE_TEST_WORKERS=1` for a serial run or choose up to eight workers. The same variable opts existing CLI checks into parallel execution. Hosted probes remain separate.

`./test.sh --integration` also runs the installed OpenCode V2 loopback integration tests. It requires the local OpenCode binary, Engram, and Strands listener used by the Engram form fixture. Live provider smoke checks are separate and opt-in.

## Provider profiles

The guides describe OpenCode, LiteLLM, classification, and feedback independently of the upstream provider. The EnMaaS deployment is a historical example, not a default profile. Its routes, credential names, rates, and fallback rules are provider-specific. Follow [Set up a new Mac](docs/how-to/set-up-a-new-mac.md) to choose and verify a provider profile. Before moving the example to another upstream, adapt the scoped keys, paid admission, attachment routing, and tier mappings to that deployment and rerun the local tests.

## Deployment files

This checkout is the local Git source baseline. The running installation still uses `~/.config/rex/gateway`, the active OpenCode configuration in `~/.config/opencode`, and existing user LaunchAgents in `~/Library/LaunchAgents`. Changes here do not deploy automatically. The tracked LaunchAgent plists are templates with `__OPENCODE_STACK_GATEWAY__` in place of the installation path. The tracked OpenCode config reads its key through an environment reference.

Keep Keychain items, local credentials, databases, logs, model weights, private exports, and runtime state outside Git. The repo contains company deployment metadata and should be reviewed before adding any remote.

## Work profile in this repository

This copy omits employer-specific endpoints and rates. The personal profile does not use them. Work deployments need their own approved endpoint and pricing configuration. Credentials and runtime state are not included.
