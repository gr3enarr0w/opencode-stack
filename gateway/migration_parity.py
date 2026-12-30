"""Compare intended and observed OpenCode policy snapshots, without printing values.

Inputs are JSON snapshots with a client configuration and a gateway projection.
No gateway calls, model invocations, credential resolution or configuration writes.
"""

import argparse
import json
from pathlib import Path

FIELDS = ("tiers", "fallbacks", "medium", "effort", "worker", "lead", "output")


def project_client(document):
    providers = document["providers"]

    def models(name):
        entries = providers[name]["models"]
        return {
            alias: {
                field: row["limit"][field] for field in ("input", "context", "output")
            }
            for alias, row in entries.items()
        }

    return {
        "default": document["model"],
        "worker": models("local-gateway"),
        "lead": models("local-orchestrator"),
        "compaction": {key: document["compaction"][key] for key in ("auto", "buffer")},
    }


def compare(expected_client, expected_gateway, client, gateway):
    wanted = project_client(expected_client)
    observed = project_client(client)
    changes = [
        "client." + field for field in wanted if wanted[field] != observed[field]
    ]
    for key in FIELDS:
        if key not in expected_gateway or expected_gateway[key] is None:
            raise ValueError("missing expected field")
        if expected_gateway[key] != gateway.get(key):
            changes.append("gateway." + key)
    return sorted(changes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("expected", type=Path)
    parser.add_argument("observed", type=Path)
    args = parser.parse_args()
    try:
        a, b = (json.loads(p.read_bytes()) for p in (args.expected, args.observed))
        changes = compare(a["client"], a["gateway"], b["client"], b["gateway"])
    except (TypeError, AttributeError, KeyError, ValueError, OSError, RecursionError):
        print("Invalid or unreadable policy snapshot")
        return 2
    print(json.dumps({"differences": changes}))
    return int(bool(changes))


if __name__ == "__main__":
    raise SystemExit(main())
