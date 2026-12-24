"""Inspect and filter Auto fallback lists for subscription-only Claude rows.

Native Claude Code remains separate. This tool never logs in, reads credentials,
or changes the input configuration; it only writes a new filtered YAML file.
"""
import argparse
import copy
import os
from pathlib import Path
import stat
import sys


CLAUDE_PREFIX = "anthropic/claude-"
GUIDANCE = (
    "Native Claude Code remains separate; no login or credential access was performed.",
    "Check native Claude sign-in: claude auth status",
    "Sign in to native Claude Code: claude auth login",
    "Use native Claude Code for subscription-only Claude access: claude",
)


class ConfigError(ValueError):
    """Fixed diagnostics safe to show without exposing configuration contents."""


def _yaml():
    try:
        import yaml
    except ImportError:
        raise ConfigError("PyYAML is required for YAML input and output.") from None
    return yaml


def _loader():
    yaml = _yaml()

    class UniqueYAML(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):
            self.flatten_mapping(node)
            mapping = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                try:
                    duplicate = key in mapping
                except TypeError:
                    raise ConfigError("Invalid YAML mapping.") from None
                if duplicate:
                    raise ConfigError("Duplicate YAML mapping key.")
                mapping[key] = self.construct_object(value_node, deep=deep)
            return mapping

    return UniqueYAML


def _is_claude_model(model):
    return isinstance(model, str) and model.startswith(CLAUDE_PREFIX)


def _fallback_fields(router):
    fields = []
    for key in router:
        if not isinstance(key, str):
            raise ConfigError("Router settings keys must be strings.")
        if key == "fallbacks" or key.endswith("_fallbacks"):
            fields.append(key)
    return fields


def _validate_config(config):
    if not isinstance(config, dict):
        raise ConfigError("Input must be a YAML mapping.")
    rows = config.get("model_list")
    if not isinstance(rows, list) or not rows:
        raise ConfigError("Input must contain a non-empty model_list.")
    for row in rows:
        if not isinstance(row, dict):
            raise ConfigError("Every model_list row must be a mapping.")
        name = row.get("model_name")
        params = row.get("litellm_params")
        if not isinstance(name, str) or not name.strip():
            raise ConfigError("Every model_list row requires a model_name.")
        if not isinstance(params, dict):
            raise ConfigError("Every model_list row requires litellm_params.")
        model = params.get("model")
        if not isinstance(model, str) or not model.strip():
            raise ConfigError("Every model_list row requires litellm_params.model.")
    router = config.get("router_settings")
    if router is None:
        return
    if not isinstance(router, dict):
        raise ConfigError("router_settings must be a mapping.")
    for field in _fallback_fields(router):
        entries = router[field]
        if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
            raise ConfigError("Every router_settings fallback field must be a list of mappings.")


def direct_subscription_names(config):
    """Aliases whose registered rows target anthropic/claude-* models."""
    names = set()
    for row in config.get("model_list", []):
        params = row.get("litellm_params", {})
        if _is_claude_model(params.get("model")):
            names.add(row["model_name"])
    return names


def filter_fallback_entries(entries, subscription_names, *, label="fallbacks"):
    """Remove subscription-only targets from one fallback list without mutating it."""
    if not isinstance(entries, list):
        raise ConfigError(f"Invalid {label}; expected a list of mappings.")
    result = []
    stats = {
        "targets": 0,
        "removed_targets": 0,
        "dropped_entries": 0,
        "dropped_mappings": 0,
        "remaining_targets": 0,
        "changed": False,
    }
    for entry in entries:
        if not isinstance(entry, dict):
            raise ConfigError(f"Invalid {label}; expected a list of mappings.")
        if not entry:
            result.append({})
            continue
        filtered_entry = {}
        for source, targets in entry.items():
            if not isinstance(source, str) or not source.strip():
                raise ConfigError(f"Invalid {label}; fallback source must be a name.")
            if not isinstance(targets, list) or any(
                    not isinstance(target, str) or not target.strip() for target in targets):
                raise ConfigError(f"Invalid {label}; fallback targets must be a list of names.")
            stats["targets"] += len(targets)
            kept = []
            for target in targets:
                if target in subscription_names or target.startswith(CLAUDE_PREFIX):
                    stats["removed_targets"] += 1
                    stats["changed"] = True
                else:
                    kept.append(target)
            stats["remaining_targets"] += len(kept)
            if targets and not kept:
                stats["dropped_entries"] += 1
                stats["changed"] = True
            else:
                filtered_entry[source] = kept
        if filtered_entry:
            result.append(filtered_entry)
        elif entry:
            stats["dropped_mappings"] += 1
    return result, stats


def _apply_filter(config):
    filtered = copy.deepcopy(config)
    _validate_config(filtered)
    names = direct_subscription_names(filtered)
    router = filtered.get("router_settings")
    report = {
        "direct_claude_model_rows": sum(
            1 for row in filtered["model_list"]
            if _is_claude_model(row["litellm_params"].get("model"))),
        "direct_claude_aliases": len(names),
        "fallback_lists": 0,
        "fallback_targets": 0,
        "removed_targets": 0,
        "dropped_entries": 0,
        "remaining_targets": 0,
        "changed": False,
    }
    if not isinstance(router, dict):
        return filtered, report
    for field in _fallback_fields(router):
        entries = router[field]
        new_entries, stats = filter_fallback_entries(entries, names, label=field)
        report["fallback_lists"] += 1
        report["fallback_targets"] += stats["targets"]
        report["removed_targets"] += stats["removed_targets"]
        report["dropped_entries"] += stats["dropped_entries"]
        report["remaining_targets"] += stats["remaining_targets"]
        if new_entries != entries:
            router[field] = new_entries
            report["changed"] = True
    return filtered, report


def plan_filter(config):
    """Return a filtered copy and safe counts after validating idempotence."""
    filtered, report = _apply_filter(config)
    again, second = _apply_filter(filtered)
    if (again != filtered or second["removed_targets"] or second["dropped_entries"]
            or second["changed"]):
        raise ConfigError("Subscription-only fallback filter is not idempotent.")
    report["idempotent"] = True
    return filtered, report


def filter_config(config):
    return plan_filter(config)[0]


def inspect_config(config):
    return plan_filter(config)[1]


def _load_yaml(data):
    yaml = _yaml()
    try:
        config = yaml.load(data, Loader=_loader())
    except ConfigError:
        raise
    except (yaml.YAMLError, UnicodeDecodeError, ValueError, TypeError, RecursionError):
        raise ConfigError("Input must be a valid YAML mapping.") from None
    if not isinstance(config, dict):
        raise ConfigError("Input must be a YAML mapping.")
    _validate_config(config)
    return config


def _dump_yaml(config):
    yaml = _yaml()
    try:
        return yaml.safe_dump(config, sort_keys=False, allow_unicode=True).encode("utf-8")
    except (yaml.YAMLError, UnicodeEncodeError, ValueError, TypeError):
        raise ConfigError("Cannot serialize the filtered YAML config.") from None


def _same_path(left, right):
    left_real = os.path.realpath(os.path.abspath(os.fspath(left)))
    right_real = os.path.realpath(os.path.abspath(os.fspath(right)))
    if left_real == right_real:
        return True
    try:
        return Path(left).exists() and Path(right).exists() and os.path.samefile(left, right)
    except OSError:
        return False


def _write_new_private(path, data):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ConfigError("Output must be a regular file.")
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as output:
            fd = -1
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
    except Exception:
        if fd >= 0:
            os.close(fd)
        try:
            Path(path).unlink()
        except OSError:
            pass
        raise


def _normalize_argv(argv):
    args = list(sys.argv[1:] if argv is None else argv)
    command = None
    if args and args[0] in ("inspect", "filter"):
        command = args.pop(0)
        if (command == "filter" and len(args) >= 2
                and not args[0].startswith("-") and not args[1].startswith("-")):
            args = [args[0], "--output", args[1], *args[2:]]
    return args, command


def _report_lines(report):
    return [
        f"Registered direct anthropic/claude-* model rows kept: {report['direct_claude_model_rows']}",
        f"Fallback lists inspected: {report['fallback_lists']}",
        f"Fallback targets inspected: {report['fallback_targets']}",
        f"Subscription-only fallback targets removed: {report['removed_targets']}",
        f"Newly empty fallback entries dropped: {report['dropped_entries']}",
        f"Remaining fallback targets: {report['remaining_targets']}",
        f"Policy change required: {'yes' if report['changed'] else 'no'}",
        f"Idempotent filter: {'yes' if report['idempotent'] else 'no'}",
        *GUIDANCE,
    ]


def main(argv=None):
    args, command = _normalize_argv(argv)
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("input", nargs="?", type=Path, help="Existing LiteLLM YAML config to read")
    parser.add_argument("--input", dest="input_option", type=Path, help="Existing LiteLLM YAML config to read")
    parser.add_argument("--output", "-o", type=Path, help="New filtered YAML file; created exclusively with mode 0600")
    parser.add_argument("--inspect", action="store_true", help="Report the filter plan without writing")
    args = parser.parse_args(args)
    if args.input is not None and args.input_option is not None:
        parser.error("Provide the input path once.")
    input_path = args.input_option or args.input
    if input_path is None:
        parser.error("An input YAML path is required.")
    if command == "inspect" and args.output is not None:
        parser.error("inspect does not accept --output.")
    if command == "filter" and args.output is None:
        parser.error("filter requires a new output path.")
    if args.inspect and args.output is not None:
        parser.error("Use either --inspect or --output, not both.")
    try:
        try:
            with open(input_path, "rb") as source:
                raw = source.read()
        except OSError:
            raise ConfigError("Cannot read the input YAML config.") from None
        config = _load_yaml(raw)
        filtered, report = plan_filter(config)
        if args.output is not None:
            if _same_path(input_path, args.output):
                raise ConfigError("Output must be a separate new file, not the input config.")
            rendered = _dump_yaml(filtered)
            try:
                _write_new_private(args.output, rendered)
            except FileExistsError:
                raise ConfigError("Output already exists; provide a new file.") from None
            except OSError:
                raise ConfigError("Cannot create the output file with mode 0600.") from None
        for line in _report_lines(report):
            print(line)
        if args.output is not None:
            print("Wrote a new filtered YAML config; the input file was not changed.")
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
