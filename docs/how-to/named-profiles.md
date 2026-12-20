# Named client profiles

Create a client profile using a generated OpenCode client JSON configuration:

```sh
python3 gateway/named_profiles.py create --home "$HOME" --profile work --port 4001 --config /absolute/path/to/opencode.json
python3 gateway/named_profiles.py list --home "$HOME"
# Supply OPENCODE_STACK_PROFILE_WORK_API_KEY through your private environment.
python3 gateway/named_profiles.py run --home "$HOME" --profile work --binary /absolute/path/to/opencode -- --help
```

The home path must be absolute. Profile names start with a lowercase letter and contain only lowercase letters, digits, or hyphens, up to 32 characters. Profiles live under `~/.local/share/opencode-stack/profiles`. Each profile uses a distinct explicit port, which replaces the loopback port in the generated client configuration. Start and manage the gateway separately. Creating a profile does not start it.

The profile-specific key is required at run time and is passed to the child as `OPENCODE_GATEWAY_KEY`. For a name containing hyphens, uppercase the name and replace hyphens with underscores in the environment variable name. The child receives isolated HOME and XDG directories and does not inherit ambient provider credentials or OpenCode configuration. Configurations with MCP servers are not supported.

The launcher rebuilds only the generated `auto` and `work` aliases. It reserves 4412 for the default gateway and checks other registered profile ports. It does not check whether an unrelated service owns a port. Verify the destination before supplying a key. It disables project configuration and default plugins and uses a minimal system PATH. Client profiles separate session history and settings under the same OS account. They provide no OS sandbox. Separate gateway provisioning, MCP grants and memory services are outside this command.
