# Forge gateway

This directory contains the Linux service code used by the distributed OpenCode installation. It runs in a separate Python process. The Mac client uses the gateway through a loopback SSH tunnel. The local subscription configuration utility in the parent directory is a separate module.

| Tier | Primary | Eligible fallback |
|---|---|---|
| Simple | Luna | DeepSeek Flash |
| Medium | DeepSeek Flash | Terra |
| Complex | Sol | Sonnet |
| Reasoning | Astra | Opus |

The relay allows a single fallback on a 429, 502, 503 or 504 before any visible response. Cancellation, a recovery probe, or a blocked destination prevents retry. Claude consultations are text-only. They exclude tool history, forced tool calls and oversized requests.

Each internal POST gets new headers and ASGI state. This prevents LiteLLM from parsing the previous attempt's cached body. The Go session identifier is derived from the validated OpenCode session and scoped to the calling key. Legacy explicit Forge sessions keep their existing behavior.

## Verification

Run `./test.sh --changed origin/main` from the repository root, using the local name of the target branch. The separate discovery process keeps the Forge imports isolated. The tests exercise the installed LiteLLM parser with synthetic upstream responses. The CLI suite runs the two-turn Go session probe with a loopback provider.

## Deployment boundary

The existing Forge service launches `gateway.py` with Python in isolated mode. Stage the runtime Python files alongside the parent directory's `assignment_classifier.py` and `assignment_rubric.py`. The Claude consultation peer runs separately under its own user account. Review the expected peer identity before changing hosts. The Linux service, model allowlist, credential store, local decision service and native consultation launcher must already exist. Source checkout alone does not provision them.

Keep credentials, generated runtime configuration, host inventories, backups and usage receipts outside Git. Deploy from a reviewed revision, verify the installed files and check both scoped model catalogs after restart. Restore the previous service files if health or authentication checks fail.
