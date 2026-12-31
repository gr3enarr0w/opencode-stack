# Build and replay training datasets with Ollama Cloud

`gateway/ollama_cloud_job.py` is a standalone Python 3.11+ POSIX CLI for generation, augmentation, labeling, and verification. It uses `gateway/ollama_cloud_generator.py` and the [direct Ollama Cloud API](https://docs.ollama.com/cloud), not OpenCode or runtime Auto configuration. Cloud does not support structured output: the transport asks for a JSON object in the prompt, omits `format`, and parses the response locally.

## Run and Resume

Keep your domain instructions, schema, cases, and run directories separate. Put a spec like this in `label-job.json`, substituting the exact DeepSeek and Kimi K3 tags confirmed in the Cloud catalog. Bare model names and `:latest` are rejected. A tag records what was requested, not an immutable model digest.

```json
{
  "task": "label",
  "prompt_version": "label-v1",
  "schema_version": "record-v1",
  "writer_model": "deepseek:replace-with-confirmed-tag",
  "verifier_model": "kimi-k3:replace-with-confirmed-tag",
  "writer_prompt": "Copy the input label exactly into the output label field.",
  "verifier_prompt": "Accept only if the candidate label equals the input label exactly.",
  "schema": {"label": "string"},
  "seed": 241,
  "attempts": 3,
  "cases": [{"id": "smoke-1", "source": {"uri": "fixture:label", "revision": "v1"}, "input": {"label": "smoke"}}]
}
```

The `task` is one of `generate`, `augment`, `label`, `verify`. Domain behavior comes from the two prompts; for example, a `verify` spec can pass a pre-existing record as input and ask DeepSeek for an assessment that Kimi checks independently. The schema is a strict shape, not JSON Schema: objects require exactly the listed keys, `[shape]` describes an array of that shape, and leaf types are `string`, `integer`, `boolean`, or `null`. The independent verifier receives the input and schema-valid candidate, not the writer's prompt or reasoning. Its schema is exactly `{"accepted": "boolean"}`; a valid `false` quarantines the case without retrying the verdict.

Inject `OLLAMA_API_KEY` at runtime through your secret manager. Never put it in arguments, input, the spec, or source control. Use non-secret source identifiers and revisions, not authenticated URLs. Keep run artifacts outside source control; they contain input and response data. Start with a new or empty private run directory whose parent already exists:

```sh
python3 -B gateway/ollama_cloud_job.py run --spec label-job.json --run-dir ./label-run
```

Repeat that exact command with the same spec to resume. Each writer and verifier has a separate budget of 1 to 5 attempts, including interrupted requests; transport errors and rate limits get bounded backoff. Checkpoints are atomically replaced. A crash before a response is saved can cost an attempt, but a checkpointed valid writer response or completed case is not requested again. Only one process can work in a given run directory at a time. Exit 0 means exports were written, not that every case was accepted; check `manifest.json` and `quarantine.jsonl`.

All Cloud requests, including retries and verification, share the existing three-slot lock pool across cooperating jobs for one OS user on one host. Use the same OS user and filesystem namespace for all jobs sharing the credential. Do not remove or replace the slot directory or files or a run's `.lock` while jobs are running. The OS releases a dead process's locks, but Cloud may still process a disconnected request. The cap does not coordinate multiple hosts or OS users.

## Replay Offline

```sh
env -u OLLAMA_API_KEY python3 -B gateway/ollama_cloud_job.py replay --run-dir ./label-run
```

Keep `job.json`, `manifest.json`, and all `case-*.json` from the completed run. They contain the normalized spec, source URI and revision per case, prompt/schema versions, exact requested tags, base seed, per-attempt seeds, and parsed responses. Malformed, credential-bearing, and transport-error bodies are not saved; their checkpoints contain fixed error codes. The seed is sent to Cloud but does not guarantee repeatable generation. Offline replay needs neither the original spec file nor credentials. It revalidates the checkpoints and compares the reconstructed manifest (counts and SHA-256 hashes) before replacing `accepted.jsonl` and `quarantine.jsonl` byte-for-byte. The manifest detects changes relative to the saved run; it is not a signature.

## Fixture Tests

```sh
python3 -B -m unittest discover -s gateway -p 'test_ollama_cloud_*.py'
```

Tests mock HTTPS; the transport suite also uses two competing local processes to exercise the cap and slot recovery after a worker kill. No provider credits are used.

## Manual Cloud Smoke Check

Only with explicit authorization to spend provider credits: use the synthetic one-case spec above, confirm actual Cloud tags, and inject the runtime credential without printing it. Run the `run` command against a fresh private directory, confirm `manifest.json` records one accepted case with both model tags and `accepted.jsonl` contains `{"label":"smoke"}` in `record`. Then replay with the credential unset and confirm the export bytes are unchanged. This checks access and response shape, not dataset quality or model independence.

For a single standalone request, `python3 -B gateway/ollama_cloud_generator.py --model "$DEEPSEEK_TAG"` reads a prompt on stdin and prints one JSON object; it does not run retries, task checks, or verification.
