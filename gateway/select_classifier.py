"""Select or restore a dynamic profile's local LiteLLM Auto classifier."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from compare_local_classifiers import compare, endpoint


def reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def classifier_profile(original):
    config = json.loads(original, parse_constant=reject_constant)
    alias = config["routing"]["classifier"]
    route, = [r for r in config["routes"] if r["alias"] == alias]
    profile, = [p for p in config["profiles"] if p["id"] == route["profile"]]
    if (route.get("enabled", True) is not True or profile["connected"] is not True
            or profile.get("paid", False) is not False or not route["model"].startswith("strands_decider/")):
        raise ValueError("Expected an enabled unpaid SystemOne classifier")
    base = endpoint(profile["endpoint"])
    if urlsplit(base).path not in ("", "/"):
        raise ValueError("Classifier endpoint must be a loopback server root")
    return config, route, base


def change_endpoint(config, route, target):
    if any(c.isspace() or ord(c) < 32 or c == "\\" for c in target):
        raise ValueError("Invalid classifier endpoint")
    target = endpoint(target)
    url = urlsplit(target)
    if url.path not in ("", "/") or not url.port:
        raise ValueError("Classifier endpoint must be a loopback server root with a port")
    profile, = [p for p in config["profiles"] if p["id"] == route["profile"]]
    if profile.get("api_key_env") or any(
        other is not route and other["profile"] == profile["id"] for other in config["routes"]
    ):
        raise ValueError("Endpoint changes require a dedicated classifier profile without a credential")
    profile["endpoint"] = target
    return target


def selection(original, model, target_endpoint=None):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", model):
        raise ValueError("Expected a local model name")
    config, route, base = classifier_profile(original)
    if target_endpoint is not None:
        base = change_endpoint(config, route, target_endpoint)
    route["model"] = "strands_decider/" + model
    result = compare(base.rstrip("/") + "/v1/systemone", model, 18)
    print(json.dumps(result, sort_keys=True))
    if result["errors"] or not result["coverage"]:
        raise ValueError("Classifier comparison failed or answered no cases")
    return profile_bytes(config)


def profile_bytes(config):
    return (json.dumps(config, indent=2, ensure_ascii=False) + "\n").encode()


def check_backup(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise ValueError("Rollback file must be regular, owned by the current user, single-linked, and not writable by others")


def backup_version(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_rollback(backup, original):
    initial = backup.lstat()
    check_backup(initial)
    # Validate the opened inode before reading it, not just the directory entry.
    with os.fdopen(os.open(backup, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        check_backup(info)
        if backup_version(info) != backup_version(initial):
            raise ValueError("Rollback file changed while opening it")
        record = json.load(stream)
    if (not isinstance(record, dict) or not isinstance(record.get("prior"), str)
            or not isinstance(record.get("selected_sha256"), str)):
        raise ValueError("Malformed rollback record")
    if hashlib.sha256(original).hexdigest() != record["selected_sha256"]:
        raise ValueError("Profile changed since selection. Refusing to overwrite edits")
    try:
        replacement = record["prior"].encode("utf-8", errors="surrogateescape")
        prior_config, prior_route, prior_endpoint = classifier_profile(replacement)
        _, selected_route, selected_endpoint = classifier_profile(original)
        prior_route["model"] = selected_route["model"]
        if prior_endpoint != selected_endpoint:
            change_endpoint(prior_config, prior_route, selected_endpoint)
        if profile_bytes(prior_config) != original:
            raise ValueError("Prior profile does not match the selected profile")
    except (ValueError, TypeError, KeyError, AttributeError, argparse.ArgumentTypeError) as error:
        raise ValueError("Malformed or unrelated prior classifier profile") from error
    return replacement, info


def publish_backup(backup, original, replacement):
    staged = NamedTemporaryFile(mode="w", encoding="utf-8", dir=backup.parent, delete=False)
    try:
        with staged:
            # Preserve the exact prior bytes even when the profile isn't UTF-8.
            json.dump({"prior": original.decode("utf-8", errors="surrogateescape"),
                       "selected_sha256": hashlib.sha256(replacement).hexdigest()}, staged)
        os.link(staged.name, backup)
    finally:
        Path(staged.name).unlink(missing_ok=True)


def update(path, model, target_endpoint=None):
    backup = path.with_name(path.name + ".classifier-rollback")
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
        raise ValueError("Expected an independent profile file")
    original = path.read_bytes()
    if model is None and target_endpoint is not None:
        raise ValueError("--endpoint requires --select")
    if model is not None:
        if backup.exists() or backup.is_symlink():
            raise ValueError("Roll back the previous selection first")
        replacement = (selection(original, model) if target_endpoint is None
                       else selection(original, model, target_endpoint))
    else:
        replacement, backup_info = read_rollback(backup, original)
    with NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        temp = Path(staged.name)
        try:
            staged.write(replacement)
            staged.close()
            if path.is_symlink() or path.read_bytes() != original:
                raise ValueError("Profile changed while checking the classifier")
            if model is not None:
                publish_backup(backup, original, replacement)
            else:
                current_backup = backup.lstat()
                check_backup(current_backup)
                if backup_version(current_backup) != backup_version(backup_info):
                    raise ValueError("Rollback file changed while preparing the restore")
            os.replace(temp, path)
            if model is None:
                backup.unlink()
        finally:
            temp.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--select", metavar="MODEL")
    action.add_argument("--rollback", action="store_true")
    parser.add_argument("--endpoint", metavar="LOOPBACK_URL")
    args = parser.parse_args()
    try:
        update(args.profile, args.select, args.endpoint)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, argparse.ArgumentTypeError) as error:
        parser.error(str(error))
