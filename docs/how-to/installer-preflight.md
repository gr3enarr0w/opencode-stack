# Installer preflight

Run `python3 gateway/setup_preflight.py --home "$HOME"` before following [new Mac setup](set-up-a-new-mac.md). The command inspects default installation paths, executable availability for the documented Python and PostgreSQL paths, tool availability, and IPv4 loopback binds. It makes no installation changes and does not read configuration contents or contact services. It reports override variables without printing their values; review their effective paths yourself, including project-specific configuration.

Exit 0 means the checked prerequisites passed; warnings still require review. Exit 1 means a required check failed; argparse uses exit 2 for invalid arguments. A port warning can represent an existing stack service, another process, or a bind permission failure. Identify the owner before choosing whether to reuse or change ports. Availability is only a snapshot and does not establish IPv6 availability.

For existing artifacts, back up and review state before an upgrade. A clean setup needs a new empty location; a side-by-side installation needs distinct configuration, runtime paths, and ports. Detection covers default paths and flags configuration overrides as existing; inspect their effective paths and other installations manually. Tool presence does not verify versions, database readiness, model compatibility, credentials, or provider access. Follow the setup guide for those checks; no live services or provider calls are tested here.

## Python runtime

Run `/bin/sh gateway/resolve-python.sh` to see which installed CPython 3.12 executable setup, the broker and catalog jobs will use. They check the Python.org framework, then `python3.12` in absolute PATH entries and the standard Apple Silicon and Intel Homebrew bin directories, then offline uv discovery. No Python download is attempted. Only use trusted executables.

To pin an interpreter, set `OPENCODE_STACK_PYTHON` to an absolute executable path in both your shell and the relevant LaunchAgent environments. An invalid override stops startup. LaunchAgents may have a different PATH, so the resolver also checks for uv under `~/.local/bin` and both Homebrew bin directories. The LiteLLM and Laya services keep their own virtual environments.
