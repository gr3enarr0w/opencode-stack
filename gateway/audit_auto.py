#!/usr/bin/env python3
"""Audit supplied post-migration gateway artifacts without contacting services."""
import argparse
import json
from pathlib import Path
import plistlib
import sys
from xml.parsers.expat import ExpatError

# Keep CLI runs read-only even when invoked without Python's -B flag.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

import yaml

from check_install import unique_object
from migrate_profile import validate_access
from provider_profiles import configure_auto


ALIASES = {"auto", "work"}
FALLBACK_FIELDS = ("fallbacks", "context_window_fallbacks", "content_policy_fallbacks")
RECOVERY_CALLBACK = "account_recovery.guard"


class AuditError(ValueError):
    """Only fixed diagnostics may be displayed to the caller."""


class Parser(argparse.ArgumentParser):
    def error(self, message):
        super().error("Invalid arguments; see --help.")


class UniquePlist(dict):
    def __setitem__(self, key, value):
        if key in self:
            raise ValueError("Duplicate plist field")
        super().__setitem__(key, value)


class UniqueYAML(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        self.flatten_mapping(node)
        return unique_object(self.construct_pairs(node, deep=deep))


def load(path, parse, label):
    try:
        if path.is_file():
            value = parse(path.read_bytes())
            if isinstance(value, dict):
                return value
    except (OSError, ValueError, TypeError, AttributeError, LookupError, OverflowError,
            RecursionError, ExpatError, plistlib.InvalidFileException, yaml.YAMLError):
        pass
    raise AuditError(f"Cannot read {label}; expected an unambiguous object.")


def read_json(path, label):
    return load(path, lambda data: json.loads(data, object_pairs_hook=unique_object), label)


def option(arguments, *names):
    values = []
    for index, argument in enumerate(arguments):
        if argument == "--":
            break
        name, separator, value = argument.partition("=")
        if name in names:
            if not separator and index + 1 < len(arguments):
                value = arguments[index + 1]
            values.append(value)
    if len(values) > 1 or any(not value or value.startswith("-") for value in values):
        raise AuditError("Ambiguous launchd gateway arguments.")
    return values[0] if values else None


def matches_path(value, supplied, directory):
    if not isinstance(value, str) or not value or "\0" in value:
        return False
    path = Path(value)
    if not path.is_absolute():
        if not isinstance(directory, str) or not Path(directory).is_absolute() or "\0" in directory:
            return False
        path = Path(directory) / path
    # Do not resolve or open a path taken from the plist.
    return ".." not in path.parts and path == supplied.absolute()


def check_launchd(plist, client, settings):
    arguments = plist.get("ProgramArguments")
    if not isinstance(arguments, list) or not arguments or not all(isinstance(arg, str) for arg in arguments):
        raise AuditError("Invalid launchd ProgramArguments.")
    directory = plist.get("WorkingDirectory")
    if not matches_path(option(arguments[1:], "--config", "-c"), settings, directory):
        raise AuditError("Launchd gateway config reference does not match the supplied LiteLLM settings.")
    env = plist.get("EnvironmentVariables", {})
    if not isinstance(env, dict):
        raise AuditError("Invalid launchd EnvironmentVariables.")
    if "OPENCODE_CONFIG" in env and not matches_path(env["OPENCODE_CONFIG"], client, directory):
        raise AuditError("Launchd OpenCode config reference does not match the supplied active profile.")
    port = option(arguments[1:], "--port", "-p")
    if port is None or not port.isascii() or not port.isdecimal() or len(port) > 5 or not 1 <= int(port) <= 65535:
        raise AuditError("Invalid launchd gateway port.")
    return int(port)


def check_client(client, port, roster):
    providers = client.get("providers")
    provider = providers.get("local-gateway") if isinstance(providers, dict) else None
    if not isinstance(provider, dict):
        raise AuditError("Active profile is missing the local-gateway provider.")
    if provider.get("package") != "@opencode/ai/providers/openai-compatible":
        raise AuditError("Active profile has an unexpected gateway adapter reference.")
    if provider.get("settings") != {"baseURL": f"http://127.0.0.1:{port}/v1",
                                    "apiKey": "{env:OPENCODE_GATEWAY_KEY}"}:
        raise AuditError("Active profile must reference the loopback gateway and scoped key environment variable.")
    try:
        validate_access(client)
    except ValueError:
        raise AuditError("Check active profile provider access and auto/work model definitions.") from None
    selection = client.get("model")
    provider_id, _, model = selection.partition("/") if isinstance(selection, str) else ("", "", "")
    if not provider_id.strip() or not model.strip():
        raise AuditError("Active profile is missing a valid model selection.")
    if provider_id == "local-gateway" and (not isinstance(provider["models"].get(model), dict)
                                           or model not in roster):
        raise AuditError("Active gateway model choice is missing from the profile or scoped roster.")


def model_ids(roster):
    entries = roster.get("data")
    if not isinstance(entries, list) or any(
        not isinstance(entry, dict) or not isinstance(entry.get("id"), str)
        or not entry["id"].strip() or entry["id"] == "*" for entry in entries
    ):
        raise AuditError("Invalid scoped model roster; expected a models response without wildcard grants.")
    return {entry["id"] for entry in entries}


def generated_routes():
    # Use the same route schema as the generator and migration, not provider-specific IDs.
    classifier, default, second = "audit-classifier", "audit-default", "audit-second"
    config = {"model_list": [
        {"model_name": classifier, "litellm_params": {
            "model": "strands_decider/" + classifier, "api_base": "http://127.0.0.1:1/v1",
        }},
        *({"model_name": name, "litellm_params": {"model": "openai/" + name}}
          for name in (default, second)),
    ], "router_settings": {"fallbacks": []}}
    tiers = {"SIMPLE": [default], "MEDIUM": [default], "COMPLEX": [second], "REASONING": [second]}
    configure_auto(config, tiers, classifier, default)
    return {row["model_name"]: row["litellm_params"] for row in config["model_list"]
            if row["model_name"] in ALIASES}, config["router_settings"]


def same_policy(actual, expected):
    # Python treats booleans and integers as equal, but the router schema does not.
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            same_policy(actual[key], value) for key, value in expected.items()
        )
    if isinstance(expected, list):
        return len(actual) == len(expected) and all(map(same_policy, actual, expected))
    return actual == expected


def check_generated_policy(route, targets_by_name, redirects, info, settings):
    invalid = "Invalid LiteLLM classifier, default, or tier routing settings."
    policy = route["complexity_router_config"]
    classifier_config = policy.get("opensource_classifier_config") if isinstance(policy, dict) else None
    assignment = isinstance(policy, dict) and policy.get("classifier_type") == "custom"
    if assignment:
        classifier_config = {"deployment_name": info.get("assignment_classifier")}
        callbacks = settings.get("litellm_settings", {})
        callbacks = callbacks.get("callbacks") if isinstance(callbacks, dict) else None
        if (not isinstance(callbacks, list)
                or callbacks.count("assignment_classifier.stamp") != 1
                or callbacks.count("work_routing.task_meter") != 1):
            raise AuditError(invalid)
    tiers = policy.get("tiers") if isinstance(policy, dict) else None
    if not isinstance(classifier_config, dict) or not isinstance(tiers, dict) or any(
        not isinstance(targets, list) for targets in tiers.values()
    ):
        raise AuditError(invalid)
    classifier = classifier_config.get("deployment_name")
    default = route["complexity_router_default_model"]
    selected = [classifier, default, *(target for targets in tiers.values() for target in targets)]
    if any(not isinstance(name, str) or not name.strip() or name in ALIASES | {"*"}
           or name in redirects or len(targets_by_name.get(name, ())) != 1 for name in selected):
        raise AuditError(invalid)

    # Re-run the generator on copies of the referenced deployments, not on the audit input.
    rows = []
    for name in dict.fromkeys(selected):
        row = targets_by_name[name][0]
        params = row.get("litellm_params")
        if (not isinstance(params, dict) or not isinstance(params.get("model"), str)
                or not params["model"].strip() or not isinstance(row.get("model_info", {}), dict)
                or (name == classifier and not isinstance(params.get("api_base"), str))):
            raise AuditError(invalid)
        rows.append(row.copy())
    try:
        configure_auto({"model_list": rows}, tiers, classifier, default, assignment_routing=assignment)
    except ValueError:
        raise AuditError(invalid) from None
    generated = next(row["litellm_params"] for row in rows if row["model_name"] == "auto")
    if any(not same_policy(route[key], value) for key, value in generated.items()):
        raise AuditError("LiteLLM aliases do not match the generated routing settings.")
    return classifier


def check_routes(settings):
    rows = settings.get("model_list")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or
            not isinstance(row.get("model_name"), str) for row in rows):
        raise AuditError("Invalid LiteLLM model list.")
    router = settings.get("router_settings", {})
    if not isinstance(router, dict):
        raise AuditError("Invalid LiteLLM router settings.")
    redirects = router.get("model_group_alias", {})
    if not isinstance(redirects, dict) or redirects.get("work") != "auto" or "auto" in redirects:
        raise AuditError("LiteLLM must redirect work to auto without overriding auto.")
    matches = [row for row in rows if row["model_name"] == "auto"]
    if len(matches) != 1 or any(row["model_name"] == "work" for row in rows):
        raise AuditError("LiteLLM must define one auto route and no work deployment.")
    route = matches[0].get("litellm_params")
    info = matches[0].get("model_info", {})
    if not isinstance(route, dict) or not isinstance(info, dict) or info.get("blocked"):
        raise AuditError("Invalid or blocked LiteLLM auto route.")
    expected, generated_router = generated_routes()
    if route.get("model") != expected["auto"]["model"]:
        raise AuditError("LiteLLM alias routing is static; expected dynamic auto after migration.")
    if not expected["auto"].keys() <= route.keys():
        raise AuditError("LiteLLM alias route is missing generated routing settings.")
    groups = info.get("access_groups", [])
    if not isinstance(groups, list) or not all(isinstance(group, str) for group in groups):
        raise AuditError("Invalid LiteLLM auto access groups.")
    targets_by_name = {}
    for row in rows:
        targets_by_name.setdefault(row["model_name"], []).append(row)
    classifier = check_generated_policy(route, targets_by_name, redirects, info, settings)
    for field in FALLBACK_FIELDS:
        entries = router.get(field, [])
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise AuditError("Invalid LiteLLM fallback settings.")
        seen = False
        for entry in entries:
            if "*" in entry or "work" in entry:
                raise AuditError("Invalid LiteLLM alias fallback policy.")
            if "auto" not in entry:
                continue
            targets = entry["auto"]
            if seen or not isinstance(targets, list) or not all(
                isinstance(target, str) and target not in ALIASES | {"*", classifier}
                and target not in redirects and target in targets_by_name
                and all(isinstance(info, dict) and not info.get("blocked")
                        for info in (row.get("model_info", {}) for row in targets_by_name[target]))
                for target in targets
            ):
                raise AuditError("Invalid LiteLLM alias fallback targets.")
            seen = True
    check_recovery_ownership(rows, settings)


def check_recovery_callback(callbacks):
    """Require the known guard, or fail closed on custom or duplicate callbacks."""
    if callbacks is None:
        callbacks = []
    elif not isinstance(callbacks, list):
        raise AuditError("Invalid LiteLLM recovery callback settings.")
    guards = callbacks.count(RECOVERY_CALLBACK)
    if guards > 1:
        raise AuditError(
            "Duplicate account recovery guard callbacks are not allowed in LiteLLM recovery alias ownership.")
    if guards == 1:
        return
    if callbacks:
        raise AuditError(
            "LiteLLM recovery callback is not the expected account recovery guard; "
            "custom callbacks are unverified and require manual confirmation.")
    raise AuditError(
        "Account recovery guard callback is absent from LiteLLM recovery alias ownership.")


def check_recovery_ownership(rows, settings):
    """Check configured recovery bindings without exposing account or key data."""
    owners = {}
    aliases = set()
    mapped = False
    for row in rows:
        info = row.get("model_info", {})
        deployment = info.get("id", "") if isinstance(info, dict) else ""
        if not isinstance(deployment, str) or not deployment.startswith("stack."):
            continue
        name = row["model_name"]
        parts = deployment.split(".", 2)
        if (name in ALIASES or len(parts) != 3 or parts[0] != "stack"
                or not parts[1] or parts[2] != name):
            raise AuditError("Invalid LiteLLM recovery alias ownership.")
        account, alias = parts[1], parts[2]
        if alias in aliases:
            raise AuditError("Ambiguous LiteLLM recovery alias ownership.")
        aliases.add(alias)
        mapped = True
        params = row.get("litellm_params")
        params = params if isinstance(params, dict) else {}
        model = params.get("model")
        credential = params.get("api_key")
        if isinstance(model, str) and model.startswith("chatgpt/"):
            slots = [("oauth", "chatgpt")]
        elif credential:
            slots = [("env" if isinstance(credential, str)
                      and credential.startswith("os.environ/") else "key", credential)]
        else:
            slots = []
        for slot in slots:
            if owners.setdefault(slot, account) != account:
                raise AuditError("Ambiguous LiteLLM recovery credential ownership.")
    if mapped:
        settings_block = settings.get("litellm_settings", {})
        callbacks = settings_block.get("callbacks") if isinstance(settings_block, dict) else None
        check_recovery_callback(callbacks)


def audit(plist, client, settings, roster, before_client=None, before_roster=None):
    port = check_launchd(load(plist, lambda data: plistlib.loads(data, dict_type=UniquePlist), "launchd plist"),
                         client, settings)
    active = read_json(client, "active OpenCode profile")
    routes = load(settings, lambda data: yaml.load(data, Loader=UniqueYAML), "LiteLLM settings")
    grants = model_ids(read_json(roster, "scoped model roster"))
    check_routes(routes)
    if not ALIASES <= grants:
        raise AuditError("Scoped model roster is missing auto or work.")
    check_client(active, port, grants)
    if before_client is not None:
        before = read_json(before_client, "pre-migration OpenCode profile")
        if "model" in before and before["model"] != active.get("model"):
            raise AuditError("Explicit OpenCode model choice changed since the supplied baseline.")
        for field in ("enabled_providers", "disabled_providers", "permissions", "policies"):
            if field in before and before[field] != active.get(field):
                raise AuditError("OpenCode provider access or permissions changed since the supplied baseline.")
    if before_roster is not None:
        before = model_ids(read_json(before_roster, "pre-migration scoped model roster"))
        if before - ALIASES != grants - ALIASES:
            raise AuditError("Concrete scoped model grants changed since the supplied baseline.")


def main(argv=None):
    parser = Parser(prog="audit_auto.py", description=__doc__, allow_abbrev=False)
    parser.add_argument("--plist", type=Path, required=True, help="launchd plist")
    parser.add_argument("--client", type=Path, required=True, help="active OpenCode JSON config")
    parser.add_argument("--settings", type=Path, required=True, help="generated LiteLLM YAML settings")
    parser.add_argument("--roster", type=Path, required=True, help="saved scoped /v1/models JSON response")
    parser.add_argument("--before-client", type=Path, help="pre-migration OpenCode JSON config")
    parser.add_argument("--before-roster", type=Path, help="pre-migration roster for the same scope")
    args = parser.parse_args(argv)
    try:
        audit(**vars(args))
    except AuditError as exc:
        print(exc, file=sys.stderr)
        return 1
    except RecursionError:
        print("Cannot compare audit inputs; check for recursive or deeply nested values.", file=sys.stderr)
        return 1
    print("Audit passed: profile references match and scoped auto/work routes share dynamic policy.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
