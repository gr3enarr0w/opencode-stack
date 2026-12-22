# Use Winnow 12B for LiteLLM Auto

Winnow can serve the local SystemOne decision request for a dynamic provider profile. OpenCode keeps using `local-gateway/auto`. The completion tiers and provider accounts come from the existing profile.

## Prepare the Apple Silicon server

Build the pinned [Winnow source release v2026.10.06](https://github.com/EldanRing/winnow-inference/releases/tag/v2026.10.06) with the publisher's Apple Silicon instructions. Check the source archive against the release's SHA-256 before building. For a text-only classifier, download the Q8 weights at [model revision 0b5b7f9](https://huggingface.co/EldanRing/Winnow-12B/tree/0b5b7f98e718cf0faffd0acea3093b86ebf00b56) and verify them against that revision's `SHA256SUMS`. The weights occupy about 12.7 GB on disk. The text-only server does not require a vision projector or a draft model.

Run the following from the verified Winnow source directory. This example uses a dedicated loopback port and an 8K initial context.

```sh
python3 scripts/serve.py --model /path/to/Winnow-12B-Q8_0.gguf \
  --target q8 --text-only --mtp off --alias Winnow-12B \
  --context 8192 --decision-parallel 1 --chat-parallel 1 \
  --host 127.0.0.1 --port 4417
```

For a persistent installation, run the same command as a user service using absolute paths. Keep the source directory, built server, and weights in a stable location.

## Select the classifier

In the private provider profile, use a dedicated connected local profile for the classifier route. Its endpoint is the server root, `http://127.0.0.1:4417`, and the classifier model is `strands_decider/Winnow-12B`. The provider prefix selects LiteLLM's compatible SystemOne transport. The model name selects Winnow on the new endpoint.

```sh
python3 gateway/select_classifier.py /path/to/private-profile.json \
  --select Winnow-12B --endpoint http://127.0.0.1:4417
```

The selector probes the local decision endpoint before writing and records the prior profile for rollback. Reload the LiteLLM service using the updated profile. Use LiteLLM's **Test Routing** with a routine edit and a genuinely complex assignment to check classifier attribution and selected tiers before running hosted development jobs. Test Routing stops after model selection. See the [LiteLLM Auto Router documentation](https://docs.litellm.ai/docs/proxy/auto_routing).

Restore the prior profile using the same selector, then reload LiteLLM.

```sh
python3 gateway/select_classifier.py /path/to/private-profile.json --rollback
```
