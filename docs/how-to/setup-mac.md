# Preview and prepare macOS setup

Run from the repository checkout with Python 3. Setup previews known installation paths and can prepare an inactive bundle for review. It does not install dependencies, edit existing configuration, or start services.

## Preview first

```sh
python3 gateway/setup_mac.py
```

Preview inventories the current home by default. Use `--home /absolute/path/to/home` for a disposable home. The JSON report distinguishes a fresh home from one with known installation resources, including paths whose ownership cannot be verified. This is not a search of `PATH` or a check for running services.

On an existing installation, choose among these paths:

- **Upgrade:** Review the existing OpenCode configuration and use `gateway/migrate_profile.py preview` with a generated `opencode.json` before deciding what to keep. This CLI does not migrate it.
- **Cleanup:** Review candidates with `gateway/install_inventory.py`. A path's presence does not establish ownership or make it safe to remove. This CLI does not remove installed resources.
- **Trial:** Use `--trial` with `--prepare` to acknowledge the existing installation and write a separate, inactive stage. A blocked preflight still warns against acting on the existing setup; it does not prevent an isolated trial.

To validate provider generation without writing files, add `--profile /absolute/path/to/providers.json`. Use the same provider input as `gateway/provider_profiles.py`: `profiles` and `routes`, with optional `helpers`, `routing`, and `connectors`. Supply required provider credentials by environment variable, not as literal values in the profile. `--no-paid` rejects paid routes; `--recovery` requires `--no-paid`. The report shows whether `auto` and `work` use a fixed deployment or dynamic routing. Preview does not validate LaunchAgent templates or call any services.

## Prepare an inactive stage

```sh
python3 gateway/setup_mac.py \
  --profile /absolute/path/to/providers.json \
  --prepare "$HOME/opencode-stack-stage"
```

On an existing installation, add `--trial`. Choose an absolute destination that does not exist, outside known live paths, with an existing parent owned by you and not writable by other users. Symlink traversal is refused. Templates come from the checkout's `gateway` directory by default; `--gateway` can point to a different absolute template directory.

A successful prepare writes `litellm.json`, `opencode.json`, and rendered plists under `LaunchAgents/`. The new directories and files are owner-only; generated credentials use environment references. The plists render the supplied gateway directory into the templates; they are not wired to use the staged JSON automatically. Keep the stage private. A failed prepare rolls back its new files; if rollback cannot finish, the CLI reports that the requested stage needs inspection. A rerun at an existing destination refuses to reuse or replace it. Choose a new destination or inspect and remove your own inactive stage separately.

## Scope

Ready: read-only inventory, provider validation and generation, and fresh LaunchAgent rendering in one CLI. The CLI does not adopt an installation, record ownership, activate jobs, run migration or cleanup, or check a running gateway. Once a separate activation flow is available and the gateway is running, `gateway/check_install.py` can verify the loopback model roster without inference.

The disposable CLI regression suite is `python3 -m unittest discover -s gateway -p test_setup_mac.py`. It uses fixture profiles and templates, not live providers or launchd.
