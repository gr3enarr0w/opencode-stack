# Placement preview

Use [install_plan.py](../gateway/install_plan.py) to validate an installation
placement plan and print a deterministic, read-only preview. The preview
describes hosts, service ownership, versions, data locations, client endpoints,
conflicts and warnings before any provisioning or deployment step.

The preview does not write files, start or stop services, open network
connections, use SSH, or read credential values. For a local host it inspects
the known read-only inventory used by
[preview_install.py](../gateway/preview_install.py) and declared local data
paths, including directory entry names for unmanaged contents; it never reads
file contents from those paths. Remote hosts, remote data paths and remote
provider endpoints are declared-only and are never contacted or inspected.

## Command

```sh
python3 -B gateway/install_plan.py --plan plan.json --home "$HOME"
```

`--input` is accepted as an alias for `--plan`, and `--plan -` reads one JSON
plan from standard input. The report is written to standard output as sorted
JSON. A ready preview exits `0`. A semantically blocked plan prints a blocked
report and exits `1`. Malformed, unsafe or unreadable JSON input and an invalid
home exit `2` without printing a report. Preview errors do not echo plan
contents or credential values.

## Supported profiles

| Profile | Hosts | Placement | Providers |
| --- | --- | --- | --- |
| `local` | One local host | Client and all server services are local | Loopback providers only; the preview verifies the single-machine offline posture |
| `split` | One local host and one remote gateway host | The client stays local; LiteLLM, classification, storage, secrets and accounting are placed together on the remote host | Remote HTTPS providers, or loopback providers reachable only from the gateway host |
| `local-employer-models` | One local host | Client and all server services are local | Remote HTTPS employer providers only; the client still addresses the local gateway |

In every profile the client addresses only the configured gateway endpoint and
never talks directly to a provider. A remote gateway is reported separately
from a remote provider.

## Plan schema

The top-level value is a JSON object with `schema_version` set to `1`, a
`profile`, a nonempty `hosts` list, a `services` object and a nonempty
`providers` list. Unknown fields are rejected.

```json
{
  "schema_version": 1,
  "profile": "local",
  "name": "example-local",
  "hosts": [
    {"id": "workstation", "kind": "local"}
  ],
  "services": {
    "client": {
      "host": "workstation",
      "ownership": "managed",
      "version": "@opencode/cli@latest",
      "endpoint": "http://127.0.0.1:4412/v1",
      "provider": "local-gateway",
      "model": "local-gateway/auto",
      "gateway_key_ref": "env:OPENCODE_GATEWAY_KEY",
      "data_paths": [".config/opencode", ".local/state/opencode"]
    },
    "litellm": {
      "host": "workstation",
      "ownership": "managed",
      "version": "litellm[proxy]==1.113.4",
      "endpoint": "http://127.0.0.1:4412/v1",
      "data_paths": [".config/rex/gateway/runtime"]
    },
    "classification": {
      "host": "workstation",
      "ownership": "managed",
      "version": "classifier-model",
      "endpoint": "http://127.0.0.1:11434/v1/systemone",
      "model": "strands-decider:2b-nvfp4",
      "data_paths": [".config/rex/gateway/runtime/classifier"]
    },
    "storage": {
      "host": "workstation",
      "ownership": "managed",
      "version": "18.3",
      "data_paths": [".config/rex/gateway/runtime/postgres"]
    },
    "secrets": {
      "host": "workstation",
      "ownership": "managed",
      "version": "service-references-v1",
      "backend": "keychain",
      "references": [
        "env:OPENCODE_GATEWAY_KEY",
        "keychain:opencode-stack/database-url",
        "keychain:opencode-stack/litellm-master-key"
      ]
    },
    "accounting": {
      "host": "workstation",
      "ownership": "managed",
      "version": "ledger-v1",
      "data_paths": [".config/rex/gateway/runtime/work-task-usage.jsonl"]
    }
  },
  "providers": [
    {
      "id": "local-ollama",
      "endpoint": "http://127.0.0.1:11434/v1",
      "paid": false,
      "credential_ref": null
    }
  ]
}
```

The canonical service keys are `client`, `litellm`, `classification`,
`storage`, `secrets` and `accounting`. The aliases `gateway` for `litellm` and
`classifier` for `classification` are normalized in the report.

Hosts have a stable `id` and `kind` of `local` or `remote`. A remote host also
requires a non-loopback `address`. A local host's data paths, including the
client's, must be relative to the local home; remote data paths must be
absolute. Each data path may be claimed by only one service on a host.

`ownership` is `managed` or `unmanaged`. `adopt` defaults to `false` and must
be set to `true` explicitly to accept a service declared as unmanaged or a
detected local resource that is not proven to belong to the plan. Every
service requires a `version`. Client, LiteLLM, storage and accounting require
declared data paths; client, LiteLLM and classification require endpoints.
Client and LiteLLM endpoints must agree and use the `/v1` path. The client also
requires `provider`, a matching `provider/model` alias and an `env:` gateway key
reference.

The `secrets` service declares a `backend` of `keychain` or `environment` and
at least one token reference. References use only `env:NAME` or
`keychain:SERVICE` form. The client gateway key reference and every provider
credential reference must be listed there. Remote provider endpoints require a
credential reference and HTTPS. Remote gateway and service endpoints also
require HTTPS.

## Version checks

The preview compares declared client, LiteLLM and storage versions with the
tracked pins in [versions.json](../gateway/versions.json). A mismatch is
reported as a `version_conflict` and blocks the plan. Services without a
tracked pin still report their declared version.

## Conflicts, adoption and recovery

A blocked report includes human-readable `conflicts` and stable
`conflict_codes`. Rejection covers incomplete or conflicting placement, a
client or server component placed on the wrong host, a remote gateway or
provider where the profile forbids it, a remote plain-HTTP endpoint, an
unlisted or malformed credential reference, a version mismatch, unsupported
fields and inline credentials.

The preview never adopts or modifies a resource. Detected unmanaged local
resources are listed in `local_inventory` and reported against their local
service, including existing entries under declared local data paths such as
`.config/opencode/skills` or a custom gateway data path. A local path is never
attached to a service placed on a remote host; local leftovers for remote
services remain visible in `local_inventory` without being adopted through a
remote service. To continue planning, review the resource and set `adopt: true`
on the owning local service only when adopting it is intended. Adoption is
reported per path: only detected resources are listed in `adopted_paths`, and
each `data_locations` entry records `adopted` only for its own path, including
adopted paths outside the declared data paths. A blocked local inventory, such
as drifted migration state or an unverified managed job batch, remains a
conflict; review the
[installation lifecycle guide](how-to/installation-lifecycle.md) before
retrying.

Credential references are shown by name only. URL userinfo, query or fragment
credentials, literal secret-looking fields or values and placeholder values are
rejected without echoing the value. Use environment variables or keychain
references instead.

## Deterministic report

The report includes the plan digest, hosts and topology, service ownership and
placement, provider classifications, version comparisons, sorted data
locations, client endpoints, client placement, client settings, local
inventory summary, conflicts and warnings. `preview_digest` covers the
complete report. Sorted keys and lists, canonical digests and normalized
endpoints make repeated previews of the same plan and home byte-for-byte
identical.

The `client_placement` section keeps the TUI, desktop, Orchestrator, skills,
MCP servers, plugins, permissions and repository operations on the local client
host and reports that placement explicitly.

The `client_settings` section renders `terminal` and `desktop` settings
independently from the same plan, with the same provider, model, gateway
endpoint, environment reference and explicit `policies` denying direct
provider use (`provider.use` on `*`) while allowing only the configured
gateway provider. Direct provider access is therefore restricted by the
rendered policy, not only described by summary fields. `terminal_digest`,
`desktop_digest`, `settings_digest` and the computed `equivalent` flag confirm
whether the two surfaces match.

Local inventory summaries contain only home-relative paths. The report does
not include the absolute local home path or any credential value.

## Verification

Run the focused fixture tests from the repository root:

```sh
python3 -B -m unittest discover -s gateway -p 'test_install_plan.py' -v
python3 -B -m unittest discover -s gateway -p 'test_preview_install.py' -v
python3 -B -m unittest gateway.test_tooling_changes gateway.test_docs_links -v
```

The fixture suite covers all three profiles, deterministic repeated output,
read-only home snapshots, unmanaged and adopted resources including declared
data paths and per-location adoption, split plans with local leftovers,
blocked local inventory, incomplete and conflicting plans, exposed
credentials, client endpoint equivalence, client placement and gateway-only
client policies, and the absence of subprocess or network use in the preview
path. It uses isolated temporary homes and requires no live services.

These fixtures do not prove that a real remote host, SSH trust, TLS
certificate, keychain entry or provider credential is valid. That remains a
separate live check. Use the [verification matrix](reference/verification.md)
to inspect the running installation, confirm the loaded gateway and compare the
live model roster with the intended configuration after any approved
deployment. No automatic test in this preview suite performs SSH, network
requests, paid inference or writes to user state.
