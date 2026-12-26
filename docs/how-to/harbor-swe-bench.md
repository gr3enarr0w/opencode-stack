# Freeze and check a public SWE-bench Verified Harbor subset

`gateway/harbor_manifest.py` is an offline manifest gate for the public SWE-bench Verified comparison. It freezes the Harbor release, selected task IDs, selection rule, image digests, and replay command before execution. It also checks that two replays agree on a passing reference and failing baseline, and refuses to start a task whose observed image digest differs from the frozen digest.

This public Harbor path is independent of the synthetic counterpart pipeline (`gateway/benchmark_privacy.py` and `gateway/eval_repo_tasks.py`). It does not import that pipeline or change its manifests. The initial subset is capped at 25 tasks so it stays a small public pilot rather than a full-scale run.

## Freeze the selection before execution

Prepare a selection JSON object with exactly these fields and pass it on standard input:

| Field | Value |
| --- | --- |
| `release` | Non-empty trimmed printable ASCII string (at most 256 characters) naming the pinned Harbor dataset release. |
| `task_ids` | Non-empty list of 1 to 25 unique SWE-bench task IDs matching `[A-Za-z0-9][A-Za-z0-9._/-]{0,127}`. |
| `selection_rule` | Non-empty trimmed printable ASCII string (at most 256 characters) describing how the IDs were selected from that release. |
| `image_digests` | Object with exactly one entry per task ID, each mapping to `sha256:` followed by 64 lowercase hexadecimal characters. |
| `replay_command` | Non-empty argument vector (1 to 64 non-empty printable ASCII strings, each at most 256 characters). Use argv, not a shell string. |

```sh
python3 -B gateway/harbor_manifest.py freeze < selection.json > frozen-manifest.json
python3 -B gateway/harbor_manifest.py verify < frozen-manifest.json
```

`freeze` adds `schema_version` (`1`) and `manifest_sha256`, a SHA-256 digest over the canonical JSON of the frozen fields. Any later edit to the release, IDs, selection rule, image digests, replay command, or schema version fails `verify` with `rejected: manifest digest mismatch`. The command reads at most 64 KiB, rejects duplicate JSON keys and non-finite numbers, and never echoes malformed input in diagnostics.

Record the frozen manifest with the run artifacts. Apply the recorded `selection_rule` to the pinned `release` to obtain the IDs before freezing; the offline gate checks the manifest shape and integrity, not dataset membership.

## Refuse a changed image digest before start

Provide the frozen manifest and the image digests observed from the local image store:

```json
{
  "manifest": {},
  "observed_images": {},
  "task_id": null
}
```

Replace the empty objects with the frozen manifest and an `observed_images` object keyed by task ID. `task_id` is either `null` or one frozen task ID.

```sh
python3 -B gateway/harbor_manifest.py start < start.json
```

With `task_id: null`, `observed_images` must cover exactly the frozen task IDs and every digest must match its recorded value. With a task ID, only that task is checked and its observed digest must be present. A changed, missing, or malformed digest is rejected with exit status 1 before any task starts; when all tasks are checked, an extra observed task is also rejected. An exact match prints `{"status": "startable", ...}` and exits 0.

The Python entry point for a launcher is `start_task(manifest, task_id, observed_images, runner)`. It runs the injected `runner(manifest, task_id)` only after the same digest check passes. The module itself never pulls or runs a container.

## Check two replay verdicts

Replay evidence uses two run records bound to the frozen manifest digest:

```json
{
  "manifest": {},
  "runs": [
    {"manifest_sha256": "", "verdicts": {}},
    {"manifest_sha256": "", "verdicts": {}}
  ]
}
```

Each `verdicts` object contains exactly one entry per frozen task ID, with exactly `reference` and `baseline` set to `pass` or `fail`.

```sh
python3 -B gateway/harbor_manifest.py replay < replay.json
```

The gate requires exactly two runs, both bound to the same frozen manifest digest. In both runs every reference verdict must be `pass` and every baseline verdict must be `fail`; anything else, including `error`, `timeout`, missing tasks, extra fields, or differing runs, is rejected with exit status 1. A passing check prints `{"status": "verified", ...}` and exits 0.

## Replay a pinned task from trusted local fixtures

`gateway/harbor_replay.py` runs a pinned task twice in fresh disposable fixture directories and feeds the resulting verdicts to the manifest gate. It remains offline and never pulls images, starts Harbor containers, or contacts a provider.

> **Warning:** The CLI executes supplied fixture `tests` and fixture code with the host permissions of the current user. Temporary directories are not security isolation or a container boundary. Never supply untrusted inputs. Passing `--trusted-local-fixtures` explicitly is required; without it the CLI rejects the invocation before reading the request or running any fixture tests.

Prepare a replay request with exactly `manifest` and `fixtures`:

```json
{
  "manifest": {},
  "fixtures": [
    {
      "task_id": "repo__project-1001",
      "tool_revision": "harbor@0.1.0",
      "seed": 7,
      "image_digest": "sha256:...",
      "files": {"solution.py": "def add(a, b):\n    return a - b\n"},
      "reference_patch": {"solution.py": "def add(a, b):\n    return a + b\n"},
      "baseline_patch": {},
      "tests": "from solution import add\nassert add(2, 3) == 5\n"
    }
  ]
}
```

`fixtures` must cover each frozen task ID exactly once. Each fixture contains `files` (the visible starting repository), `reference_patch` (the hidden passing answer), `baseline_patch` (the hidden failing baseline, which may be `{}`), and `tests` (the hidden verifier source). `tool_revision`, `seed`, and `image_digest` pin the fixture inputs. File paths are relative ASCII paths without parent traversal; the hidden verifier filename is reserved and cannot appear as any path component.

```sh
python3 -B gateway/harbor_replay.py --trusted-local-fixtures < replay-request.json > replay-evidence.json
```

A missing `--trusted-local-fixtures` flag is rejected with exit status 2 before the request is read or any fixture test executes.

Before either run starts, the image digest gate checks every task's digest. A changed or missing digest, a malformed manifest, or a non-matching digest for any task is rejected with exit status 1 before any fixture agent or verifier executes. Reference and baseline variants each get a fresh workspace, clean home and temporary directory, and an allowlisted environment; host environment values are not forwarded. The harness scans the agent-visible workspace and environment for hidden answers, tests, and any `host_env` canary values supplied through the Python API before grading. It fails rather than continuing if hidden material is visible. The frozen reference replay command (`replay_command`), release, selection rule, task inputs, per-attempt workspace file hashes, verdicts, seeds, and tool revisions are retained in the JSON report. Raw hidden answers, hidden tests, and host credentials are never copied into the report.

`run_replay(manifest, fixtures, agent=None, host_env=None)` returns the verified report. Without an injected `agent`, the reference variant applies `reference_patch` and the baseline variant applies `baseline_patch`. The report is rejected unless both runs agree and every task has a passing reference and a failing baseline. The fixture tests also start a loopback simulated paid endpoint, pass dummy host credentials, and check that a fixture agent sees none of the canaries and that the simulated endpoint receives zero requests.

## Limits

This local gate does not access Harbor, download dataset tasks or images, verify that a task ID belongs to the pinned release, start containers, or execute `replay_command`. The operator freezes the real manifest from the pinned public release first. `harbor_replay.py` uses fresh temporary directories and an allowlisted environment for local deterministic fixtures; temporary directories are not security isolation, and supplied fixture tests run with host permissions after explicit `--trusted-local-fixtures` opt-in. It does not run Harbor itself or enforce kernel-level network isolation. Actual two-container Harbor replays, live image-digest refusal, and hosted traffic controls remain separate live evidence.

## Run the focused checks

```sh
python3 -B -m unittest discover -s gateway -p 'test_harbor_*.py'
```

The tests use synthetic task IDs, digests, credentials, and loopback fixtures only. Command-line rejection exits 1 for an invalid manifest, digest, replay, or request and exits 2 for invalid arguments, including a missing explicit `--trusted-local-fixtures` opt-in.

[All how-to guides](../how-to.md)
