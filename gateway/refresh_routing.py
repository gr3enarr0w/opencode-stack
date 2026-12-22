"""Generate provider configs from a current, accepted local tier refresh.

The profile JSON uses provider_profiles' profiles and routes. Route aliases must
match roster IDs, profiles must declare paid: false and the snapshot account,
and route models must be provider/<exact upstream model ID>. Use trusted local
inputs: replay checks consistency and freshness, not provenance. For multiple
winners, provide routing.classifier; the refreshed SIMPLE winner is the default.
"""

import argparse
from datetime import datetime, timezone
from decimal import InvalidOperation
import json
from pathlib import Path

if __package__:
    from . import provider_profiles
    from .refresh_tiers import ACCESS_EXCLUSIONS, TIERS, decode, replay, timestamp
else:
    import provider_profiles
    from refresh_tiers import ACCESS_EXCLUSIONS, TIERS, decode, replay, timestamp


def current_tiers(snapshot_path, assignments_path, at):
    try:
        raw = snapshot_path.read_text(encoding="utf-8")
        saved = decode(assignments_path.read_text(encoding="utf-8"))
        last = saved["last_good"]
        snapshot = decode(raw)
        accepted = decode(last["snapshot_json"])
        if (accepted != snapshot
                or timestamp(last["at"], "accepted time") > timestamp(at, "generation time")):
            raise ValueError("refresh does not match the current delivery and time")
        report = replay(snapshot, at)
        if replay(accepted, last["at"])["tiers"] != last["tiers"]:
            raise ValueError("last accepted tiers do not match their evidence")
        if any(set(reasons) - ACCESS_EXCLUSIONS for reasons in report["excluded"].values()):
            raise ValueError("incomplete refresh evidence")
        reasons = {tier: decision["reason"] for tier, decision in report["decisions"].items()}
        if (last["tiers"] != report["tiers"] or saved["tiers"] != report["tiers"]
                or saved["pool"] != report["pool"] or saved["excluded"] != report["excluded"]
                or saved["reasons"] != reasons):
            raise ValueError("refresh does not match current replay")
    except (OSError, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        raise ValueError("current accepted tier refresh required") from exc
    tiers = report["tiers"]
    if set(tiers) != set(TIERS) or any(len(targets) != 1 for targets in tiers.values()):
        raise ValueError("every refreshed tier must have exactly one winner")
    return snapshot, tiers


def index(rows, key):
    if not isinstance(rows, list):
        raise ValueError(f"expected a list of rows with {key}")
    result = {}
    for row in rows:
        identity = row.get(key) if isinstance(row, dict) else None
        if not isinstance(identity, str) or not identity or identity in result:
            raise ValueError(f"invalid or duplicate {key}")
        result[identity] = row
    return result


def generate(data, snapshot_path, assignments_path, *, at=None, environ=None):
    """Pin auto/work to a sole winner, or install the refreshed dynamic tiers."""
    if at is None:
        at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    snapshot, tiers = current_tiers(snapshot_path, assignments_path, at)
    if not isinstance(data, dict) or set(data) - {"profiles", "routes", "routing"}:
        raise ValueError("unsupported refreshed profile settings")
    routing = data.get("routing")
    if routing is not None and (not isinstance(routing, dict) or set(routing) != {"classifier"}
                                or not isinstance(routing["classifier"], str) or not routing["classifier"]):
        raise ValueError("refreshed routing accepts only a classifier; tiers and default come from refresh")
    profiles = index(data.get("profiles"), "id")
    routes = index(data.get("routes"), "alias")
    roster = index(snapshot["roster"], "id")
    winners = {targets[0] for targets in tiers.values()}
    selected = []

    def select(alias):
        route = routes.get(alias)
        if (alias in {"auto", "work"} or route is None or route.get("enabled", True) is not True
                or route.get("fallbacks", []) != []):
            raise ValueError(f"unavailable or unsupported refreshed route: {alias}")
        pid = route.get("profile")
        profile = profiles.get(pid) if isinstance(pid, str) else None
        if profile is None or profile.get("connected") is not True or profile.get("paid") is not False:
            raise ValueError(f"connected, explicitly non-paid profile required for {alias}")
        if not isinstance(profile.get("endpoint"), str) or not isinstance(route.get("model"), str):
            raise ValueError(f"endpoint and model strings required for {alias}")
        selected.append(route)
        return route, profile

    for alias in sorted(winners):
        evidence = roster[alias]
        if evidence["kind"] not in {"unlimited", "included"}:
            raise ValueError(f"paid or unsupported refreshed winner: {alias}")
        route, profile = select(alias)
        if profile.get("account") != snapshot["account"]:
            raise ValueError(f"account mismatch for {alias}")
        adapter, _, upstream = route["model"].partition("/")
        if (not provider_profiles.IDENTIFIER.fullmatch(adapter) or adapter in {"strands_decider", "auto_router"}
                or not upstream or upstream != evidence["model"]):
            raise ValueError(f"model mismatch for {alias}")

    policy = None
    if len(winners) > 1:
        if routing is None or routing["classifier"] in winners or routing["classifier"] in roster:
            raise ValueError("multiple refreshed winners require a separate local classifier")
        classifier = routing["classifier"]
        select(classifier)
        policy = {"classifier": classifier, "default": tiers["SIMPLE"][0], "tiers": tiers}
    used = dict.fromkeys(route["profile"] for route in selected)
    return provider_profiles.generate([profiles[pid] for pid in used], selected, environ=environ,
                                      allow_paid=False, routing=policy)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output_directory", type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--assignments", required=True, type=Path)
    parser.add_argument("--at", help="Explicit UTC time for deterministic replay (default: now)")
    args = parser.parse_args()
    created = []
    try:
        configs = generate(decode(args.input.read_text(encoding="utf-8")), args.snapshot, args.assignments, at=args.at)
        outputs = [json.dumps(config, indent=2, allow_nan=False) + "\n" for config in configs]
        args.output_directory.mkdir(parents=True, exist_ok=True)
        for name, content in zip(("litellm.json", "opencode.json"), outputs):
            path = args.output_directory / name
            with path.open("x", encoding="utf-8") as stream:
                created.append(path)
                stream.write(content)
    except (OSError, KeyError, TypeError, ValueError, InvalidOperation) as exc:
        for path in created:
            path.unlink()
        parser.error(str(exc))


if __name__ == "__main__":
    main()
