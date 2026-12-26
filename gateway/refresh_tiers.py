"""Refresh a local tier assignment artifact when a snapshot is delivered."""

import argparse
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
from math import isfinite
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import sleep

if __package__:
    from .replay_tiers import TIERS, invalid_constant, replay, timestamp, unique_object
else:
    from replay_tiers import TIERS, invalid_constant, replay, timestamp, unique_object


ACCESS_EXCLUSIONS = {"outage", "availability_unknown", "allowance_window_closed_needs_new_snapshot",
                     "allowance_exhausted_for_task", "paid_budget_window_closed_needs_new_snapshot",
                     "over_paid_budget"}


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique_object, parse_float=Decimal,
                      parse_constant=invalid_constant)


def check_capture(current, previous):
    if current["account"] != previous["account"]:
        raise ValueError("Snapshot account differs from last known good")
    if timestamp(current["captured_at"], "captured_at") < timestamp(previous["captured_at"], "captured_at"):
        raise ValueError("Snapshot predates last known good capture")


def guarded_tiers(current, previous, last_good, at):
    """Retain only previously selected deployments with current access evidence."""
    tiers = {tier: [] for tier in TIERS}
    reasons = dict.fromkeys(TIERS, "current_access_unverified")
    if not isinstance(current, dict):
        return tiers, reasons
    try:
        # Invalid new AA evidence cannot authorize anything. Use the prior scores
        # only to check eligibility, not to choose a replacement deployment.
        checked = replay({**current, "aa": previous["aa"]}, at)
        check_capture(current, previous)
    except (ValueError, InvalidOperation):
        return tiers, reasons

    unverified_nonpaid = any(row["kind"] != "paid" and row["status"] == "available"
                             and set(checked["excluded"].get(row["id"], ())) - ACCESS_EXCLUSIONS
                             for row in current["roster"])
    old_routes = {row["id"]: row for row in previous["roster"]}
    new_routes = {row["id"]: row for row in current["roster"]}
    for tier, targets in last_good["tiers"].items():
        if not targets:
            reasons[tier] = "no_last_good_route"
            continue
        target = targets[0]
        old, new = old_routes[target], new_routes.get(target, {})
        if any(new.get(key) != old[key] for key in ("model", "kind")):
            reasons[tier] = "deployment_removed_or_changed"
        elif target in checked["excluded"]:
            reasons[tier] = checked["excluded"][target][0]
        elif target in checked["paid_held_in_reserve"]:
            reasons[tier] = "paid_held_in_reserve"
        elif new["kind"] == "paid" and unverified_nonpaid:
            reasons[tier] = "nonpaid_access_unverified"
        else:
            tiers[tier] = targets
            reasons[tier] = "last_good_route_still_eligible"
    return tiers, reasons


def publish(path, state):
    content = json.dumps(state, indent=2, allow_nan=False) + "\n"
    pending = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False,
                                mode="w", encoding="utf-8") as output:
            pending = Path(output.name)
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(pending, path)
    finally:
        if pending is not None:
            pending.unlink(missing_ok=True)


def refresh(snapshot_path, output_path, at):
    """Process one delivery; return a concise, JSON-serializable outcome."""
    instant = timestamp(at, "refresh time")
    if snapshot_path.resolve() == output_path.resolve():
        raise ValueError("Snapshot and assignment paths must differ")
    try:
        saved = decode(output_path.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("Invalid assignment artifact")
    except FileNotFoundError:
        saved = None
    last_good = previous = None
    if saved is not None:
        try:
            last_good = saved["last_good"]
            previous = decode(last_good["snapshot_json"])
            if replay(previous, last_good["at"])["tiers"] != last_good["tiers"]:
                raise ValueError("Stored tiers do not match stored evidence")
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise ValueError("Invalid assignment artifact") from exc
        if instant < timestamp(last_good["at"], "accepted time"):
            raise ValueError("Refresh time predates last accepted delivery")

    current = None
    try:
        raw = snapshot_path.read_text(encoding="utf-8")
        current = decode(raw)
        report = replay(current, at)
        if previous is not None:
            check_capture(current, previous)
        for route, exclusions in report["excluded"].items():
            missing = set(exclusions) - ACCESS_EXCLUSIONS
            if missing:
                raise ValueError(f"Incomplete evidence for {route}: {', '.join(sorted(missing))}")
    except (OSError, ValueError, InvalidOperation) as exc:
        if last_good is None:
            tiers = {tier: [] for tier in TIERS}
            reasons = dict.fromkeys(TIERS, "no_last_good_route")
        else:
            tiers, reasons = guarded_tiers(current, previous, last_good, at)
            state = {"last_good": last_good, "tiers": tiers, "reasons": reasons}
            if state != saved:
                publish(output_path, state)
        return {"status": "rejected", "error": str(exc), "tiers": tiers, "reasons": reasons}

    tiers = report["tiers"]
    reasons = {tier: decision["reason"] for tier, decision in report["decisions"].items()}
    # Keep the same accepted delivery on an identical replay so polling does not rewrite it.
    if last_good is None or current != previous or tiers != last_good["tiers"]:
        last_good = {"snapshot_json": raw, "at": at, "tiers": tiers}
    state = {"last_good": last_good, "tiers": tiers, "reasons": reasons, "pool": report["pool"],
             "excluded": report["excluded"]}
    changed = state != saved
    if changed:
        publish(output_path, state)
    return {"status": "updated" if changed else "unchanged",
            "tiers": tiers, "reasons": reasons, "pool": report["pool"], "excluded": report["excluded"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True, help="Complete account snapshot (JSON)")
    parser.add_argument("--output", type=Path, required=True, help="Local assignment artifact (JSON)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--at", help="Explicit refresh time in UTC (one shot)")
    mode.add_argument("--watch", type=float, metavar="SECONDS", help="Poll the local snapshot using UTC now")
    args = parser.parse_args()
    if args.watch is not None and (not isfinite(args.watch) or args.watch <= 0):
        parser.error("--watch must be a positive, finite interval")
    prior_result = None
    try:
        while True:
            at = args.at if args.watch is None else datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            result = refresh(args.snapshot, args.output, at)
            if (args.watch is None or result["status"] == "updated"
                    or (result["status"] == "rejected" and result != prior_result)):
                print(json.dumps(result, allow_nan=False), flush=True)
            if args.watch is None:
                if result["status"] == "rejected":
                    raise SystemExit(2)
                return
            prior_result = result
            sleep(args.watch)
    except KeyboardInterrupt:
        if args.watch is None:
            raise
    except (OSError, ValueError, InvalidOperation) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
