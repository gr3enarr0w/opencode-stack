# Development checks

- Run `./test.sh --changed main` from a feature branch (substitute the actual target ref). Extend `gateway/tooling_changes.py` when adding new integration paths. Add a regression for the behavior that changed. Reproduce bug fixes on the previous version first.
- When a change can affect OpenCode tools, plugins, permissions, routing, skill loading, MCP access or the CLI, extend the relevant scenario and run `./test.sh --cli`. Assert an observable result and the relevant failure, denial or recovery behavior. Keep older cases running.
- For an independent command-line tool, run that command against representative input and check its output and exit status. Documentation-only and unrelated changes do not require a live OpenCode session.
- Preserve isolated user state. Use local fixtures for automatic checks. Report the actual binary, services, simulated dependencies and unverified cases. Run the separate live-service suite when the affected integration is available. Never spend provider credits or write to a user's memory as part of automatic testing.
- For tooling releases, record concurrent CLI results and the applicable live evidence. Use `./test.sh --comprehensive` only with explicit hosted usage authorization. Missing services, serial retries and fixture results cannot establish full readiness. See [verification](docs/reference/verification.md).
