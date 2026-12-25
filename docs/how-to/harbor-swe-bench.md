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

## Limits

This local gate does not access Harbor, download dataset tasks or images, verify that a task ID belongs to the pinned release, start containers, or execute `replay_command`. The operator freezes the real manifest from the pinned public release first. Actual two-container Harbor replays and live image-digest refusal remain separate live evidence; fixture results cover only the manifest gate.

## Run the focused checks

```sh
python3 -B -m unittest discover -s gateway -p test_harbor_manifest.py
```

The tests use synthetic task IDs and digests only. Command-line rejection exits 1 for an invalid manifest, digest, or replay and exits 2 for invalid arguments.

[All how-to guides](../how-to.md)
