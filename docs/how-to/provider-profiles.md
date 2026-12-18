# Provider profiles

Use `python gateway/provider_profiles.py profiles.json output-directory` to preflight connected profiles and generate separate `litellm.json` and `opencode.json` files. Use a fresh output directory to avoid collisions with existing files. Keep the input profile with your local gateway configuration. Set the named provider credential environment variables before generation. The outputs use environment references for provider credentials, `LITELLM_MASTER_KEY`, `DATABASE_URL`, and the OpenCode client key `OPENCODE_GATEWAY_KEY`.

For example:

```json
{
  "profiles": [
    {"id": "local", "operator": "local", "account": "personal", "connected": true, "endpoint": "http://127.0.0.1:11434/v1"},
    {"id": "remote", "operator": "provider", "account": "personal", "connected": true, "endpoint": "https://api.provider.com/v1", "paid": true, "api_key_env": "PROVIDER_KEY"}
  ],
  "routes": [
    {"alias": "work", "profile": "local", "model": "openai/local-model", "capabilities": {"tools": true}},
    {"alias": "vision", "profile": "remote", "model": "openai/vision-model", "effort": "high", "capabilities": {"image": true, "tools": true}}
  ],
  "helpers": {"text": ["work"], "image": ["vision"]}
}
```

Each connected profile explicitly identifies its operator, account and endpoint. Routes independently specify the LiteLLM model identifier, stable client alias, effort and capabilities, so two accounts can expose the same upstream model with different settings. OpenCode always uses `local-gateway/work`. Define a `work` route explicitly or the generator copies the first enabled route and its fallbacks to that alias. Set `enabled` to false to remove a route; disconnected profiles cannot be used by enabled routes. Paid profiles require a populated credential environment variable.

Optional `helpers.text` and `helpers.image` arrays list enabled route aliases in preference order. The generator creates corresponding OpenCode subagents and stable LiteLLM aliases, with the remaining entries as fallbacks. Image helpers require image-capable routes. Routes can also specify `fallbacks` as an ordered list of enabled aliases; image-capable routes require image-capable fallbacks, and tool-capable routes require tool-capable fallbacks. Cycles are rejected. Remove references when disabling routes. No fallback to an unlisted paid route is added.

Generation validates all enabled routes and references before writing either output. Use `--no-paid` to require `paid: false` on enabled remote profiles and reject profiles marked paid. A loopback profile can omit the field. Preflight relies on the configured account and capability information and runs without contacting providers.

## Opt in on the installed gateway

Set `OPENCODE_STACK_PROFILE` in the gateway service environment to the absolute path of the private input JSON. The LiteLLM launcher regenerates both configurations on startup, using the gateway virtual environment and `--no-paid`. Use only verified included or local routes here. The example above deliberately includes a paid account for offline generation and will fail this launch check. Provider-independent budget admission is tracked in [#5](https://github.com/gr3enarr0w/opencode-stack/issues/5).

The service reads `runtime/profile-litellm.json`. Merge the generated `runtime/profile-opencode.json` into the active client after backing it up. Preserve the installed plugins and instructions. The profile uses explicit routes and helpers. The legacy complexity, billing and attachment callbacks are specific to the earlier deployment and do not run on this path. [Automatic tier selection](https://github.com/gr3enarr0w/opencode-stack/issues/7) is separate work.

To roll back, unset the variable, restore the previous client configuration and restart the service. A failed profile preflight stops startup.
