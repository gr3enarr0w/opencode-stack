#!/usr/bin/env python3
"""Preview or provision the private local runtime for an installed gateway.

The command reuses the gateway's pinned resolvers, update script and
LaunchAgent staging script.  It never starts services, installs system
packages, writes personal client configuration, creates credentials or runs
the historical Laya and rollback-broker steps.
"""

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import plistlib
import re
from secrets import token_hex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
from xml.parsers.expat import ExpatError

# Running the CLI must not create bytecode caches in a gateway checkout.
if __name__ == "__main__":
    sys.dont_write_bytecode = True

from managed_jobs import (absolute_directory, directory, file_at, make_directory,
                          private_file, read_json, validate_plist)

RUNTIME_NAME = "runtime"
STATE_NAME = ".opencode-stack-runtime.json"
STATE_LIMIT = 64_000
SOURCE_LIMIT = 4_000_000
TEXT_LIMIT = 1_000_000
STAGE_LIMIT = 256_000
ENGRAM_LIMIT = 256 * 1024 * 1024
STRANDS_MODEL = "strands-decider:2b-nvfp4"
OLLAMA_ENDPOINT = "127.0.0.1:11434"
DCP_PACKAGE = "@tarquinen/opencode-dcp"
STAGE_NAME = "launchagents-stage"
STAGE_MANIFEST = STAGE_NAME + ".ownership.json"
OPENCODE_TMP_PREFIX = "oc-"
DEFAULT_PATH = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
DIGEST_RE = re.compile(r"[0-9a-f]{64}")
GATEWAY_MARKER = "__OPENCODE_STACK_GATEWAY__"
POSTGRES_RE = re.compile(r"[0-9]+(?:\.[0-9]+){1,2}")
REQUIREMENT_RE = re.compile(r"[A-Za-z0-9_.\[\]=<>!@/+~,-]+")
SKILL_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")

COMPONENTS = (
    "python", "postgres", "litellm", "prisma", "opencode", "dcp",
    "plugins", "launchagents", "ollama", "engram",
)
MANAGED_DIRS = {
    "litellm": "litellm-venv",
    "postgres": "postgres",
    "opencode": "opencode",
    "dcp": "dcp",
    "launchagents": STAGE_NAME,
}
STATUSES = {"pending", "in-progress", "interrupted", "applied", "unavailable"}
DCP_REPAIRABLE = frozenset({
    "Managed DCP node_modules is missing.",
    "Managed DCP package is missing.",
    "Managed DCP package metadata is missing.",
})

PLUGIN_FILES = {
    "local-routing": ("index.ts",),
    "engram-memory": ("index.ts", "memory.py", "decision_feedback.py", "instructions.md"),
    "engram-decision-review": ("index.ts",),
    "local-skill-router": ("index.ts",),
    "tracker-reconciliation": ("index.ts",),
}
LOCAL_PLUGINS = tuple("./plugins/" + name for name in PLUGIN_FILES)


class ProvisionError(ValueError):
    """A diagnostic safe to print without paths or private values."""


def _sha(data):
    return sha256(data).hexdigest()


def _identity(info):
    return info.st_dev, info.st_ino


def _digest_of(*parts):
    digest = sha256()
    for part in parts:
        raw = part if isinstance(part, bytes) else str(part).encode("utf-8")
        digest.update(len(raw).to_bytes(8, "big"))
        digest.update(raw)
    return digest.hexdigest()


def _safe(message):
    return ProvisionError(message)


def _read_source(path, limit=SOURCE_LIMIT):
    try:
        with ExitStack() as stack:
            parent = absolute_directory(stack, path.parent)
            info, data = file_at(parent, path.name, limit)
    except (OSError, ValueError, RecursionError):
        raise _safe("Cannot safely read required gateway input: " + path.name) from None
    if info.st_nlink != 1:
        raise _safe("Gateway input must not be hard-linked: " + path.name)
    return data


def _directory_identity(path):
    """Inspect an existing managed path without following a final symlink."""
    try:
        with ExitStack() as stack:
            parent = absolute_directory(stack, path.parent)
            fd = directory(stack, parent, path.name)
            return _identity(os.fstat(fd))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise _safe("Unsafe managed runtime path: " + path.name) from None


def _open_gateway(stack, gateway):
    if not gateway.is_absolute() or ".." in gateway.parts or not gateway.name:
        raise _safe("Gateway must be an absolute directory without parent traversal.")
    if not gateway.is_dir():
        raise _safe("Gateway must be an existing absolute directory.")
    try:
        return absolute_directory(stack, gateway)
    except (OSError, ValueError, RecursionError):
        raise _safe("Gateway directory cannot be verified safely.") from None


def _open_runtime(stack, gateway_fd, create):
    try:
        return directory(stack, gateway_fd, RUNTIME_NAME, private=True)
    except FileNotFoundError:
        if not create:
            return None
    except (OSError, ValueError, RecursionError):
        raise _safe("Existing runtime directory is unsafe; inspect it before rerunning.") from None
    if not create:
        return None
    try:
        return make_directory(stack, gateway_fd, RUNTIME_NAME)
    except FileExistsError:
        try:
            return directory(stack, gateway_fd, RUNTIME_NAME, private=True)
        except (OSError, ValueError, RecursionError):
            raise _safe("Runtime directory changed or is unsafe.") from None
    except (OSError, ValueError, RecursionError):
        raise _safe("Cannot create a private runtime directory.") from None


def _open_child_dir(stack, parent_fd, name, label):
    try:
        return directory(stack, parent_fd, name)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        raise _safe("Unsafe managed runtime directory: " + label) from None


def _executable_at(parent_fd, name, label, *, follow=True):
    try:
        if follow:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=True)
            if not stat.S_ISREG(info.st_mode) or not info.st_mode & stat.S_IXUSR:
                raise OSError
            return True
        info = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        try:
            opened = os.fstat(info)
        finally:
            os.close(info)
        if (not stat.S_ISREG(opened.st_mode) or opened.st_uid != os.geteuid()
                or opened.st_mode & 0o022 or not opened.st_mode & stat.S_IXUSR):
            raise OSError
        return True
    except OSError:
        raise _safe("Expected managed executable is missing or unsafe: " + label) from None


def _read_managed_file(fd, name, limit, label, *, private=False):
    try:
        if private:
            return private_file(fd, name, limit)
        info, data = file_at(fd, name, limit)
    except (OSError, ValueError, RecursionError):
        raise _safe("Managed runtime file is missing or unsafe: " + label) from None
    if info.st_nlink != 1:
        raise _safe("Managed runtime file must not be hard-linked: " + label)
    return data


def _load_sources(gateway):
    """Validate gateway inputs and return exact pins plus a source digest."""
    try:
        versions = read_json(_read_source(gateway / "versions.json"))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise _safe("Gateway versions.json is invalid.") from None
    if not isinstance(versions, dict):
        raise _safe("Gateway versions.json is invalid.")
    for name in ("opencode_npm", "dcp_npm", "litellm_requirement",
                 "prisma_requirement", "postgres_local"):
        if not isinstance(versions.get(name), str) or not versions[name]:
            raise _safe("Gateway versions.json is missing a required pin.")
    specs = {name: versions[name] for name in
             ("opencode_npm", "dcp_npm", "litellm_requirement",
              "prisma_requirement", "postgres_local")}
    if specs["opencode_npm"] != "@opencode/cli@latest":
        raise _safe("Expected the stable OpenCode channel pin.")
    dcp = re.fullmatch(r"(@[a-z0-9_.-]+/[a-z0-9_.-]+)@([0-9]+\.[0-9]+\.[0-9]+)",
                       specs["dcp_npm"])
    if dcp is None or dcp.group(1) != DCP_PACKAGE:
        raise _safe("Expected the pinned DCP package version.")
    specs["dcp_name"] = dcp.group(1)
    specs["dcp_version"] = dcp.group(2)
    for key in ("litellm_requirement", "prisma_requirement"):
        value = specs[key]
        if (not REQUIREMENT_RE.fullmatch(value) or value.startswith("-")
                or "==" not in value):
            raise _safe("Required Python dependency pin is invalid.")
    if not POSTGRES_RE.fullmatch(specs["postgres_local"]):
        raise _safe("Pinned PostgreSQL version is invalid.")
    for name in ("resolve-python.sh", "resolve-postgres.sh",
                 "install_inventory.py", "update_opencode.py", "stage_launchagents.py"):
        _read_source(gateway / name)

    # Validate the tracked client defaults and local plugin/skill sources.
    digest = sha256()
    try:
        client = read_json(_read_source(gateway / "opencode" / "opencode.json"))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise _safe("Gateway OpenCode template is invalid.") from None
    plugins = client.get("plugins") if isinstance(client, dict) else None
    if not isinstance(plugins, list) or not all(isinstance(entry, dict) for entry in plugins):
        raise _safe("Gateway OpenCode template has no valid plugin list.")
    packages = [entry.get("package") for entry in plugins]
    if specs["dcp_npm"] not in packages:
        raise _safe("OpenCode template does not match the pinned DCP version.")
    for package in LOCAL_PLUGINS:
        if package not in packages:
            raise _safe("OpenCode template is missing a required local plugin.")
    instructions = client.get("instructions")
    if (not isinstance(instructions, list)
            or "./sprint-instructions.md" not in instructions
            or "./plugins/engram-memory/instructions.md" not in instructions):
        raise _safe("OpenCode template is missing required instructions.")
    digest.update(_read_source(gateway / "opencode" / "opencode.json"))
    _read_source(gateway / "opencode" / "sprint-instructions.md")
    try:
        read_json(_read_source(gateway / "opencode" / "dcp.jsonc"))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise _safe("Gateway DCP settings are invalid.") from None

    for plugin, files in PLUGIN_FILES.items():
        folder = gateway / "opencode" / "plugins" / plugin
        for filename in files:
            data = _read_source(folder / filename, TEXT_LIMIT)
            digest.update(plugin.encode("ascii"))
            digest.update(filename.encode("ascii"))
            digest.update(sha256(data).digest())

    try:
        catalog = read_json(_read_source(gateway / "opencode" / "upstream-skills" / "catalog.json"))
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise _safe("Gateway skill catalog is invalid.") from None
    if not isinstance(catalog, list) or not catalog:
        raise _safe("Gateway skill catalog is empty or invalid.")
    seen = set()
    for entry in catalog:
        if not isinstance(entry, dict):
            raise _safe("Gateway skill catalog contains an invalid entry.")
        skill = entry.get("id")
        if not isinstance(skill, str) or not SKILL_RE.fullmatch(skill) or skill in seen:
            raise _safe("Gateway skill catalog contains an invalid identifier.")
        seen.add(skill)
        data = _read_source(gateway / "opencode" / "upstream-skills" / skill / "SKILL.md",
                            TEXT_LIMIT)
        digest.update(b"skill")
        digest.update(skill.encode("ascii"))
        digest.update(sha256(data).digest())

    # Require renderable, labelled templates with the gateway marker before
    # doing any dependency work or creating the runtime directory.
    template_digest = sha256()
    try:
        with ExitStack() as stack:
            gateway_fd = absolute_directory(stack, gateway)
            names = sorted(name for name in os.listdir(gateway_fd)
                           if name.startswith("local.opencodestack.") and name.endswith(".plist"))
            if not names:
                raise ValueError
            for name in names:
                info, data = file_at(gateway_fd, name, STAGE_LIMIT)
                if info.st_nlink != 1:
                    raise ValueError
                validate_plist(name, data)
                parsed = plistlib.loads(data, fmt=plistlib.FMT_XML)
                arguments = parsed.get("ProgramArguments")
                if (not isinstance(arguments, list)
                        or not any(GATEWAY_MARKER in argument for argument in arguments)):
                    raise ValueError
                encoded = name.encode("utf-8")
                template_digest.update(len(encoded).to_bytes(8, "big"))
                template_digest.update(encoded)
                template_digest.update(sha256(data).digest())
    except (OSError, ValueError, TypeError, IndexError, AttributeError,
            OverflowError, ExpatError, RecursionError):
        raise _safe("Gateway LaunchAgent templates are missing or invalid.") from None

    specs["plugins_digest"] = digest.hexdigest()
    specs["launchagents_digest"] = _digest_of(
        "launchagents", template_digest.hexdigest())
    specs["ollama_digest"] = _digest_of("ollama", STRANDS_MODEL)
    specs["litellm_digest"] = _digest_of("litellm", specs["litellm_requirement"])
    specs["prisma_digest"] = _digest_of("prisma", specs["prisma_requirement"])
    specs["opencode_digest"] = _digest_of("opencode", specs["opencode_npm"])
    specs["postgres_digest"] = _digest_of("postgres", specs["postgres_local"])
    specs["dcp_digest"] = _digest_of("dcp", specs["dcp_npm"])
    return specs


def _fixed_digest(specs):
    return {
        "postgres": specs["postgres_digest"],
        "litellm": specs["litellm_digest"],
        "prisma": specs["prisma_digest"],
        "opencode": specs["opencode_digest"],
        "dcp": specs["dcp_digest"],
        "ollama": specs["ollama_digest"],
        "launchagents": specs["launchagents_digest"],
    }


def _new_record(runtime_fd, gateway):
    return {
        "version": 1,
        "runtime": list(_identity(os.fstat(runtime_fd))),
        "gateway": str(gateway),
        "phase": "in-progress",
        "components": {
            name: {"status": "pending", "directory": None, "digest": None}
            for name in COMPONENTS
        },
    }


def _valid_identity(value):
    return (isinstance(value, list) and len(value) == 2
            and all(type(part) is int for part in value))


def _read_state(runtime_fd, gateway):
    try:
        if file_at(runtime_fd, STATE_NAME, STATE_LIMIT, optional=True) is None:
            return None
        record = read_json(private_file(runtime_fd, STATE_NAME, STATE_LIMIT))
    except (OSError, ValueError, TypeError, RecursionError):
        raise _safe("Cannot verify the private runtime ownership record.") from None
    if (not isinstance(record, dict)
            or set(record) != {"version", "runtime", "gateway", "phase", "components"}
            or type(record.get("version")) is not int or record["version"] != 1
            or record.get("gateway") != str(gateway)
            or record.get("phase") not in {"in-progress", "applied"}
            or not _valid_identity(record.get("runtime"))
            or tuple(record["runtime"]) != _identity(os.fstat(runtime_fd))
            or not isinstance(record.get("components"), dict)
            or set(record["components"]) != set(COMPONENTS)):
        raise _safe("Private runtime ownership record is invalid or belongs elsewhere.")
    for name, entry in record["components"].items():
        if (not isinstance(entry, dict)
                or set(entry) != {"status", "directory", "digest"}
                or entry.get("status") not in STATUSES
                or not (entry.get("directory") is None
                        or _valid_identity(entry["directory"]))
                or not (entry.get("digest") is None
                        or (isinstance(entry["digest"], str)
                            and DIGEST_RE.fullmatch(entry["digest"])))):
            raise _safe("Private runtime ownership record has an invalid component entry.")
        if entry["status"] == "unavailable" and name != "engram":
            raise _safe("Private runtime ownership record has an invalid component status.")
        if entry["status"] in {"pending", "in-progress", "interrupted"} and (
                entry["directory"] is not None or entry["digest"] is not None):
            raise _safe("Private runtime ownership record has an invalid component entry.")
        if entry["status"] == "unavailable" and entry["digest"] is not None:
            raise _safe("Private runtime ownership record has an invalid component entry.")
        if entry["status"] == "applied":
            if entry["digest"] is None:
                raise _safe("Private runtime ownership record lacks a component digest.")
            if name in MANAGED_DIRS and entry["directory"] is None:
                raise _safe("Private runtime ownership record lacks a managed directory identity.")
        if entry["directory"] is not None and name not in MANAGED_DIRS:
            raise _safe("Private runtime ownership record has an unexpected directory identity.")
    if record["phase"] == "applied":
        if any(entry["status"] not in {"applied", "unavailable"}
               for entry in record["components"].values()):
            raise _safe("Applied runtime ownership record is incomplete.")
    return record


def _save_state(runtime_fd, record):
    payload = (json.dumps(record, indent=2, sort_keys=True, allow_nan=False)
               + "\n").encode("utf-8")
    scratch = ".opencode-stack-runtime." + token_hex(8) + ".tmp"
    fd = None
    try:
        fd = os.open(scratch, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=runtime_fd)
        os.fchmod(fd, 0o600)
        stream = os.fdopen(fd, "wb")
        fd = None
        with stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(scratch, STATE_NAME, src_dir_fd=runtime_fd, dst_dir_fd=runtime_fd)
        os.fsync(runtime_fd)
    except BaseException:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(scratch, dir_fd=runtime_fd)
        except OSError:
            pass
        raise


def _mark(record, runtime_fd, name, status, directory_id=None, digest=None):
    record["components"][name] = {
        "status": status,
        "directory": list(directory_id) if directory_id is not None else None,
        "digest": digest,
    }
    if status != "applied" and status != "unavailable":
        record["phase"] = "in-progress"
    _save_state(runtime_fd, record)


def _verify_stage(runtime_fd, expected_identity=None):
    """Verify the rendered LaunchAgent stage and its private sibling manifest."""
    parent = runtime_fd
    with ExitStack() as stack:
        try:
            stage_fd = directory(stack, parent, STAGE_NAME, private=True)
        except (OSError, ValueError, RecursionError):
            raise _safe("LaunchAgent stage is missing or unsafe.") from None
        info = os.fstat(stage_fd)
        if expected_identity is not None and _identity(info) != tuple(expected_identity):
            raise _safe("LaunchAgent stage directory was replaced.")
        try:
            manifest = read_json(private_file(parent, STAGE_MANIFEST, STATE_LIMIT))
        except (OSError, ValueError, TypeError, RecursionError):
            raise _safe("LaunchAgent stage ownership manifest is missing or invalid.") from None
        if not isinstance(manifest, dict) or set(manifest) != {"jobs"}:
            raise _safe("LaunchAgent stage ownership manifest is invalid.")
        jobs = manifest["jobs"]
        if (not isinstance(jobs, dict) or not jobs
                or not all(isinstance(name, str) and name.startswith("local.opencodestack.")
                           and name.endswith(".plist") and "/" not in name
                           and name not in (".", "..") for name in jobs)):
            raise _safe("LaunchAgent stage ownership manifest is invalid.")
        try:
            names = set(os.listdir(stage_fd))
        except OSError:
            raise _safe("Cannot list the LaunchAgent stage.") from None
        if names != set(jobs):
            raise _safe("LaunchAgent stage files differ from their ownership manifest.")
        for name, expected in sorted(jobs.items()):
            if not isinstance(expected, str) or not DIGEST_RE.fullmatch(expected):
                raise _safe("LaunchAgent stage ownership manifest is invalid.")
            data = _read_managed_file(stage_fd, name, STAGE_LIMIT, "LaunchAgent plist")
            if _sha(data) != expected:
                raise _safe("LaunchAgent stage file differs from its ownership manifest.")
            try:
                validate_plist(name, data)
            except ValueError:
                raise _safe("LaunchAgent stage contains an invalid plist.") from None
        manifest_bytes = _read_managed_file(
            parent, STAGE_MANIFEST, STATE_LIMIT, "LaunchAgent stage manifest", private=True)
        return _identity(info), _sha(manifest_bytes)


def _validate_applied_live(name, entry, runtime_fd, specs, gateway):
    """Read-only verification of one previously applied component."""
    directory_id = entry["directory"]
    if name == "litellm":
        with ExitStack() as stack:
            root = _open_child_dir(stack, runtime_fd, MANAGED_DIRS[name], name)
            if root is None or _identity(os.fstat(root)) != tuple(directory_id):
                raise _safe("Managed runtime drift detected: litellm.")
            bindir = _open_child_dir(stack, root, "bin", name)
            if bindir is None:
                raise _safe("Managed runtime drift detected: litellm.")
            _executable_at(bindir, "python", "litellm", follow=True)
    elif name == "opencode":
        with ExitStack() as stack:
            root = _open_child_dir(stack, runtime_fd, MANAGED_DIRS[name], name)
            if root is None:
                raise _safe("Managed runtime drift detected: opencode.")
            if _identity(os.fstat(root)) != tuple(directory_id):
                # update_opencode.py replaces this directory atomically.
                pass
            node_modules = _open_child_dir(stack, root, "node_modules", name)
            if node_modules is None:
                raise _safe("Managed runtime drift detected: opencode.")
            bindir = _open_child_dir(stack, node_modules, ".bin", name)
            if bindir is None:
                raise _safe("Managed runtime drift detected: opencode.")
            _executable_at(bindir, "opencode", "opencode", follow=True)
            root_path = str(gateway / RUNTIME_NAME / MANAGED_DIRS[name])
            target = os.path.realpath(os.path.join(str(root_path), "node_modules", ".bin", "opencode"))
            try:
                inside = os.path.commonpath([os.path.realpath(root_path), target]) == os.path.realpath(root_path)
            except ValueError:
                inside = False
            if not inside:
                raise _safe("Managed runtime OpenCode executable points outside its directory.")
    elif name == "postgres":
        with ExitStack() as stack:
            root = _open_child_dir(stack, runtime_fd, MANAGED_DIRS[name], name)
            if root is None or _identity(os.fstat(root)) != tuple(directory_id):
                raise _safe("Managed runtime drift detected: postgres.")
            version = _read_managed_file(root, "PG_VERSION", 64, "PostgreSQL version")
            if not version:
                # The existing preparation fixture records an empty marker.
                pass
            else:
                try:
                    major = version.decode("ascii").strip().split(".", 1)[0]
                except (UnicodeError, AttributeError):
                    raise _safe("PostgreSQL cluster version is invalid.") from None
                if major != specs["postgres_local"].split(".", 1)[0]:
                    raise _safe("PostgreSQL cluster version differs from the pin.")
    elif name == "dcp":
        with ExitStack() as stack:
            root = _open_child_dir(stack, runtime_fd, MANAGED_DIRS[name], name)
            if root is None or _identity(os.fstat(root)) != tuple(directory_id):
                raise _safe("Managed runtime drift detected: dcp.")
            _verify_dcp_package(stack, root, specs)
    elif name == "launchagents":
        _verify_stage(runtime_fd, directory_id)
    elif name == "prisma" or name == "plugins" or name == "python" or name == "engram":
        return
    elif name == "ollama":
        return
    else:
        raise _safe("Unknown runtime component in ownership record.")


def _validate_existing(record, runtime_fd, specs, gateway):
    fixed = _fixed_digest(specs)
    for name in COMPONENTS:
        entry = record["components"][name]
        status = entry["status"]
        if status == "applied":
            if name in fixed and entry["digest"] != fixed[name]:
                raise _safe("Runtime inputs changed for " + name
                            + "; move the runtime aside before provisioning again.")
            _validate_applied_live(name, entry, runtime_fd, specs, gateway)
        if name in MANAGED_DIRS and status == "pending":
            path = gateway / RUNTIME_NAME / MANAGED_DIRS[name]
            if _directory_identity(path) is not None:
                raise _safe("Refusing to adopt unmanaged runtime data: " + MANAGED_DIRS[name])


def _verify_dcp_package(stack, root, specs):
    if root is None:
        raise _safe("Managed DCP package is missing.")
    node_modules = _open_child_dir(stack, root, "node_modules", "dcp")
    if node_modules is None:
        raise _safe("Managed DCP node_modules is missing.")
    scoped = _open_child_dir(stack, node_modules, specs["dcp_name"].split("/")[0], "dcp")
    if scoped is None:
        raise _safe("Managed DCP package is missing.")
    package = _open_child_dir(stack, scoped, specs["dcp_name"].split("/")[1], "dcp")
    if package is None:
        raise _safe("Managed DCP package is missing.")
    try:
        item = file_at(package, "package.json", STATE_LIMIT, optional=True)
    except (OSError, ValueError, RecursionError):
        raise _safe("Managed DCP package metadata is unsafe.") from None
    if item is None:
        raise _safe("Managed DCP package metadata is missing.")
    info, raw = item
    if info.st_nlink != 1:
        raise _safe("Managed DCP package metadata is unsafe.")
    try:
        data = read_json(raw)
    except (ValueError, TypeError, RecursionError):
        raise _safe("Managed DCP package metadata is invalid.") from None
    if (not isinstance(data, dict) or data.get("name") != specs["dcp_name"]
            or data.get("version") != specs["dcp_version"]):
        raise _safe("Managed DCP package version differs from the pin.")


def _verify_repairable_tree(fd, label):
    """Refuse links and unsafe entries before repairing a partial install."""
    try:
        names = os.listdir(fd)
    except OSError:
        raise _safe("Cannot inspect partial runtime directory: " + label) from None
    for name in names:
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except OSError:
            raise _safe("Cannot inspect partial runtime directory: " + label) from None
        if (info.st_uid != os.geteuid() or info.st_mode & 0o022
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))):
            raise _safe("Refusing to repair an unsafe partial runtime directory: " + label)
        if stat.S_ISDIR(info.st_mode):
            try:
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                raise _safe("Cannot inspect partial runtime directory: " + label) from None
            try:
                _verify_repairable_tree(child, label)
            finally:
                os.close(child)
        elif info.st_nlink != 1:
            raise _safe("Refusing to repair a linked partial runtime file: " + label)


def _base_env():
    source = os.environ
    path = source.get("PATH") or DEFAULT_PATH
    env = {
        "PATH": path,
        "HOME": source.get("HOME") or str(Path.home()),
        "LANG": source.get("LANG", "C.UTF-8"),
    }
    for name in ("TMPDIR", "LC_ALL", "LC_CTYPE", "OPENCODE_STACK_PYTHON",
                 "OPENCODE_STACK_POSTGRES_BIN"):
        value = source.get(name)
        if isinstance(value, str) and value and "\x00" not in value:
            env[name] = value
    # Local fixture controls are non-secret test hooks; provider credentials
    # and other arbitrary caller variables are deliberately not forwarded.
    for name, value in source.items():
        if (re.fullmatch(r"(?:TEST|FAIL|FAKE)_[A-Z0-9_]+", name)
                and isinstance(value, str) and len(value) <= 4096 and "\x00" not in value):
            env[name] = value
    return env


def _run(argv, *, env, timeout, cwd=None, check=True):
    try:
        result = subprocess.run(
            argv, cwd=str(cwd) if cwd is not None else None, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        raise _safe("A required provisioning command could not be completed.") from None
    if check and result.returncode != 0:
        raise _safe("A required provisioning command failed.")
    return result


def _single_path(result, label):
    try:
        text = result.stdout.decode("utf-8").strip()
    except UnicodeError:
        raise _safe("The " + label + " resolver returned invalid output.") from None
    if not text or "\n" in text or "\r" in text or "\x00" in text:
        raise _safe("The " + label + " resolver returned invalid output.")
    path = Path(text)
    if not path.is_absolute() or ".." in path.parts:
        raise _safe("The " + label + " resolver returned an unsafe path.")
    return path


def _resolve_python(gateway, env):
    result = _run(["/bin/sh", str(gateway / "resolve-python.sh")], env=env, timeout=60)
    path = _single_path(result, "Python")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise _safe("Resolved Python interpreter is unavailable.")
    return path


def _resolve_postgres(gateway, env, version):
    result = _run(["/bin/sh", str(gateway / "resolve-postgres.sh"), version],
                  env=env, timeout=60)
    path = _single_path(result, "PostgreSQL")
    if not path.is_dir():
        raise _safe("Resolved PostgreSQL directory is unavailable.")
    for name in ("postgres", "psql", "initdb"):
        binary = path / name
        if not binary.is_file() or not os.access(binary, os.X_OK):
            raise _safe("Resolved PostgreSQL executables are incomplete.")
    return path


def _require_tool(env, name):
    found = shutil.which(name, path=env.get("PATH"))
    if not found or not os.path.isfile(found) or not os.access(found, os.X_OK):
        raise _safe("Required host tool is unavailable: " + name)
    return found


def _check_loopback():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
    except OSError:
        raise _safe("IPv4 loopback binding is unavailable.") from None


@contextmanager
def _isolated_work(runtime_fd, runtime_path):
    name = ".provision-" + token_hex(8)
    try:
        os.mkdir(name, 0o700, dir_fd=runtime_fd)
    except OSError:
        raise _safe("Cannot create an isolated provisioning workspace.") from None
    root = runtime_path / name
    try:
        for part in ("tmp", "cache", "config", "data", "state", "npm-cache", "uv-cache"):
            (root / part).mkdir(mode=0o700)
        empty_config = root / "empty-npmrc"
        fd = os.open(str(empty_config), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600)
        os.close(fd)
    except OSError:
        shutil.rmtree(root, ignore_errors=True)
        raise _safe("Cannot prepare an isolated provisioning workspace.") from None
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _work_env(root):
    env = _base_env()
    env.update({
        "TMPDIR": str(root / "tmp"),
        "XDG_CACHE_HOME": str(root / "cache"),
        "XDG_CONFIG_HOME": str(root / "config"),
        "XDG_DATA_HOME": str(root / "data"),
        "XDG_STATE_HOME": str(root / "state"),
        "UV_CACHE_DIR": str(root / "uv-cache"),
        "UV_NO_CONFIG": "1",
        "UV_PYTHON_DOWNLOADS": "never",
        "npm_config_cache": str(root / "npm-cache"),
        "npm_config_userconfig": str(root / "empty-npmrc"),
        "npm_config_update_notifier": "false",
        "CHECKPOINT_DISABLE": "1",
        "PYTHONNOUSERSITE": "1",
    })
    return env


def _engram_digest():
    """Return the verified Engram digest, or None when it is not installed."""
    home = Path(_base_env()["HOME"])
    if not home.is_absolute() or not home.is_dir():
        raise _safe("Cannot locate the home directory for Engram verification.")
    try:
        with ExitStack() as stack:
            home_fd = absolute_directory(stack, home)
            try:
                local = directory(stack, home_fd, ".local")
            except FileNotFoundError:
                return None
            except (OSError, ValueError, RecursionError):
                raise _safe("Unsafe Engram installation directory.") from None
            try:
                bindir = directory(stack, local, "bin")
            except FileNotFoundError:
                return None
            except (OSError, ValueError, RecursionError):
                raise _safe("Unsafe Engram installation directory.") from None
            try:
                info = os.stat("engram", dir_fd=bindir, follow_symlinks=False)
            except FileNotFoundError:
                return None
            except OSError:
                raise _safe("Cannot inspect the Engram executable.") from None
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_nlink != 1 or info.st_mode & 0o022
                    or not info.st_mode & stat.S_IXUSR):
                raise _safe("Engram must be a private executable regular file without links.")
            try:
                fd = os.open("engram", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=bindir)
            except OSError:
                raise _safe("Cannot read the Engram executable safely.") from None
            try:
                opened = os.fstat(fd)
                if ((opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                        or not stat.S_ISREG(opened.st_mode)
                        or opened.st_nlink != 1
                        or opened.st_uid != os.geteuid()
                        or opened.st_mode & 0o022
                        or not opened.st_mode & stat.S_IXUSR):
                    raise _safe("Engram executable changed during verification.")
                digest = sha256()
                total = 0
                while True:
                    chunk = os.read(fd, 1 << 20)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > ENGRAM_LIMIT:
                        raise _safe("Engram executable exceeds the verification limit.")
                    digest.update(chunk)
                after = os.stat("engram", dir_fd=bindir, follow_symlinks=False)
                if (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino):
                    raise _safe("Engram executable changed during verification.")
                return digest.hexdigest()
            except OSError:
                raise _safe("Cannot read the Engram executable safely.") from None
            finally:
                os.close(fd)
    except ProvisionError:
        raise
    except (OSError, ValueError, RecursionError):
        raise _safe("Cannot verify the Engram executable safely.") from None


def _check_ollama(ollama):
    env = _base_env()
    env["OLLAMA_HOST"] = OLLAMA_ENDPOINT

    def listed():
        result = _run([ollama, "list"], env=env, timeout=90, check=False)
        if result.returncode:
            raise _safe("Ollama is unavailable for model verification.")
        try:
            text = result.stdout.decode("utf-8", errors="strict")
        except UnicodeError:
            raise _safe("Ollama model inventory is unreadable.") from None
        for line in text.splitlines():
            fields = line.split()
            if fields and fields[0] == STRANDS_MODEL:
                return True
        return False

    if listed():
        return
    result = _run([ollama, "pull", STRANDS_MODEL], env=env, timeout=1800, check=False)
    if result.returncode:
        raise _safe("The pinned Ollama Strands model could not be pulled.")
    if not listed():
        raise _safe("The pinned Ollama Strands model is still unavailable after pulling.")


def _venv_python_ready(runtime_fd):
    with ExitStack() as stack:
        root = _open_child_dir(stack, runtime_fd, "litellm-venv", "litellm")
        if root is None:
            return False
        bindir = _open_child_dir(stack, root, "bin", "litellm")
        if bindir is None:
            return False
        try:
            info = os.stat("python", dir_fd=bindir, follow_symlinks=True)
        except OSError:
            return False
        return stat.S_ISREG(info.st_mode) and bool(info.st_mode & stat.S_IXUSR)


def _make_litellm(gateway, runtime_fd, runtime_path, work, python, uv, specs):
    venv = runtime_path / "litellm-venv"
    if not _venv_python_ready(runtime_fd):
        _run([uv, "venv", "--python", str(python), str(venv)], env=work,
             timeout=180, cwd=gateway)
    venv_python = venv / "bin" / "python"
    _run([uv, "pip", "install", "--python", str(venv_python),
          specs["litellm_requirement"], specs["prisma_requirement"]],
         env=work, timeout=1800, cwd=gateway)
    identity = _directory_identity(venv)
    if identity is None:
        raise _safe("LiteLLM virtual environment was not created.")
    entry = {"directory": list(identity), "digest": specs["litellm_digest"]}
    _validate_applied_live("litellm", entry, runtime_fd, specs, gateway)
    return identity


def _make_prisma(gateway, runtime_path, work, specs):
    venv_bin = runtime_path / "litellm-venv" / "bin"
    venv_python = venv_bin / "python"
    env = dict(work)
    env["PATH"] = str(venv_bin) + os.pathsep + env.get("PATH", "")
    script = ("from importlib.metadata import distribution; "
              "print(distribution('litellm').locate_file('litellm/proxy/schema.prisma'))")
    result = _run([str(venv_python), "-c", script], env=env, timeout=90, cwd=gateway)
    try:
        schema = result.stdout.decode("utf-8").strip()
    except UnicodeError:
        raise _safe("LiteLLM Prisma schema path is unreadable.") from None
    if not schema or "\n" in schema or "\r" in schema or "\x00" in schema:
        raise _safe("LiteLLM Prisma schema path is invalid.")
    _run([str(venv_python), "-m", "prisma", "generate", "--schema", schema],
         env=env, timeout=300, cwd=gateway)
    return None


@contextmanager
def _opencode_tmpdir():
    """Use a short private TMPDIR so PostgreSQL socket paths stay under 103 bytes."""
    parent = "/private/tmp" if sys.platform == "darwin" else "/tmp"
    try:
        with tempfile.TemporaryDirectory(prefix=OPENCODE_TMP_PREFIX, dir=parent) as directory:
            try:
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError:
                raise _safe("Cannot prepare a private OpenCode temporary directory.") from None
            try:
                if os.fstat(fd).st_uid != os.geteuid():
                    raise _safe("Cannot prepare a private OpenCode temporary directory.")
                os.fchmod(fd, 0o700)
            except OSError:
                raise _safe("Cannot prepare a private OpenCode temporary directory.") from None
            finally:
                os.close(fd)
            yield Path(directory)
    except ProvisionError:
        raise
    except (OSError, ValueError, RecursionError):
        raise _safe("Cannot prepare a private OpenCode temporary directory.") from None


def _make_opencode(gateway, runtime_fd, runtime_path, work, pg_dir, specs):
    # Refuse a symlink or unsafe partial install; update_opencode.py handles
    # replacing a safe existing installation when resuming.
    _directory_identity(runtime_path / "opencode")
    python = runtime_path / "litellm-venv" / "bin" / "python"
    env = dict(work)
    env["OPENCODE_TEST_PG_BIN"] = str(pg_dir)
    with _opencode_tmpdir() as tmpdir:
        env["TMPDIR"] = str(tmpdir)
        _run([str(python), "-B", str(gateway / "update_opencode.py")],
             env=env, timeout=1800, cwd=gateway)
    identity = _directory_identity(runtime_path / "opencode")
    if identity is None:
        raise _safe("OpenCode runtime directory was not created.")
    entry = {"directory": list(identity), "digest": specs["opencode_digest"]}
    _validate_applied_live("opencode", entry, runtime_fd, specs, gateway)
    return identity


def _make_postgres(gateway, runtime_fd, runtime_path, work, pg_dir, specs):
    cluster = runtime_path / "postgres"
    if _directory_identity(cluster) is not None:
        version_path = cluster / "PG_VERSION"
        try:
            present = os.stat(version_path, follow_symlinks=False)
        except FileNotFoundError:
            present = None
        except OSError:
            raise _safe("PostgreSQL runtime directory is unsafe.") from None
        if present is not None:
            identity = _directory_identity(cluster)
            entry = {"directory": list(identity), "digest": specs["postgres_digest"]}
            _validate_applied_live("postgres", entry, runtime_fd, specs, gateway)
            return identity
        try:
            with ExitStack() as stack:
                root = _open_child_dir(stack, runtime_fd, "postgres", "postgres")
                if root is None or os.listdir(root):
                    raise _safe(
                        "Partial PostgreSQL initialization directory exists; inspect it manually."
                    )
            os.rmdir("postgres", dir_fd=runtime_fd)
        except ProvisionError:
            raise
        except OSError:
            raise _safe("Partial PostgreSQL initialization directory cannot be cleared.") from None
    _run([str(pg_dir / "initdb"), "-D", str(cluster),
          "--auth-local=peer", "--auth-host=scram-sha-256"],
         env=work, timeout=300, cwd=gateway)
    identity = _directory_identity(cluster)
    if identity is None:
        raise _safe("PostgreSQL cluster directory was not created.")
    entry = {"directory": list(identity), "digest": specs["postgres_digest"]}
    _validate_applied_live("postgres", entry, runtime_fd, specs, gateway)
    return identity


def _make_dcp(gateway, runtime_fd, runtime_path, work, npm, specs):
    target = runtime_path / "dcp"
    existing = _directory_identity(target)
    if existing is not None:
        with ExitStack() as stack:
            root = _open_child_dir(stack, runtime_fd, "dcp", "dcp")
            if root is None or _identity(os.fstat(root)) != existing:
                raise _safe("Managed DCP runtime directory changed or is unsafe.")
            try:
                _verify_dcp_package(stack, root, specs)
            except ProvisionError as exc:
                if str(exc) not in DCP_REPAIRABLE:
                    raise
                _verify_repairable_tree(root, "dcp")
            else:
                return existing
    _run([npm, "--registry=https://registry.npmjs.org", "--fetch-retries=1",
          "install", "--prefix", str(target), "--no-audit", "--no-fund",
          "--ignore-scripts", "--save-exact", specs["dcp_npm"]],
         env=work, timeout=600, cwd=gateway)
    identity = _directory_identity(target)
    if identity is None:
        raise _safe("DCP runtime package directory was not created.")
    with ExitStack() as stack:
        root = _open_child_dir(stack, runtime_fd, "dcp", "dcp")
        _verify_dcp_package(stack, root, specs)
    return identity


def _make_stage(gateway, runtime_fd, runtime_path, work, python, specs):
    stage_path = runtime_path / STAGE_NAME
    exists = _directory_identity(stage_path) is not None
    if exists:
        try:
            _run([str(python), "-B", str(gateway / "stage_launchagents.py"),
                  "--gateway", str(gateway), "--destination", str(stage_path),
                  "--reuse-matching"], env=work, timeout=90, cwd=gateway)
        except ProvisionError:
            raise _safe(
                "Existing LaunchAgent stage differs; inspect it before provisioning again."
            ) from None
    else:
        _run([str(python), "-B", str(gateway / "stage_launchagents.py"),
              "--gateway", str(gateway), "--destination", str(stage_path),
              "--record-ownership"], env=work, timeout=90, cwd=gateway)
    identity, _manifest_digest = _verify_stage(runtime_fd)
    return identity, specs["launchagents_digest"]


def _report(action, status, record, message, warnings=None):
    components = {}
    if record is not None:
        for name in COMPONENTS:
            components[name] = record["components"][name]["status"]
    else:
        for name in COMPONENTS:
            components[name] = "pending"
    result = {
        "mode": "provision-runtime",
        "action": action,
        "status": status,
        "components": components,
        "message": message,
    }
    if warnings:
        result["warnings"] = list(warnings)
    return result


def _run_component(record, runtime_fd, name, action, *, digest=None,
                   force=False, unavailable=False):
    entry = record["components"][name]
    if entry["status"] == "applied" and not force:
        return
    if force and entry["status"] in {"applied", "unavailable"}:
        try:
            result = action()
        except BaseException:
            _mark(record, runtime_fd, name, "interrupted")
            raise
        directory_id, actual_digest = result
        wanted = digest if digest is not None else actual_digest
        if unavailable and result == (None, None):
            if (entry["status"], entry["directory"], entry["digest"]) != (
                    "unavailable", None, None):
                _mark(record, runtime_fd, name, "unavailable")
            return
        if (entry["status"], entry["directory"], entry["digest"]) != (
                "applied", list(directory_id) if directory_id is not None else None, wanted):
            _mark(record, runtime_fd, name, "applied", directory_id, wanted)
        return
    _mark(record, runtime_fd, name, "in-progress")
    try:
        result = action()
    except BaseException:
        _mark(record, runtime_fd, name, "interrupted")
        raise
    if unavailable and result == (None, None):
        _mark(record, runtime_fd, name, "unavailable")
        return
    directory_id, actual_digest = result
    wanted = digest if digest is not None else actual_digest
    _mark(record, runtime_fd, name, "applied", directory_id, wanted)


def provision(gateway, apply=False):
    if not isinstance(gateway, Path):
        gateway = Path(gateway)
    if (not gateway.is_absolute() or ".." in gateway.parts or not gateway.name
            or not gateway.is_dir()):
        raise _safe("Gateway must be an existing absolute directory without parent traversal.")
    specs = _load_sources(gateway)
    action = "apply" if apply else "preview"
    with ExitStack() as stack:
        gateway_fd = _open_gateway(stack, gateway)
        lock_mode = (fcntl.LOCK_EX if apply else fcntl.LOCK_SH) | fcntl.LOCK_NB
        try:
            fcntl.flock(gateway_fd, lock_mode)
        except OSError:
            raise _safe("Runtime provisioning is already in progress.") from None
        runtime_fd = _open_runtime(stack, gateway_fd, create=False)
        record = None
        if runtime_fd is not None:
            record = _read_state(runtime_fd, gateway)
            if record is None:
                try:
                    entries = os.listdir(runtime_fd)
                except OSError:
                    raise _safe("Cannot inspect the runtime directory.") from None
                if entries:
                    raise _safe(
                        "Refusing to adopt an unmanaged runtime directory; inspect it first."
                    )
            else:
                _validate_existing(record, runtime_fd, specs, gateway)

        if not apply:
            if runtime_fd is None or record is None:
                return _report(action, "absent", None,
                               "Would provision the private runtime.")
            if record["phase"] == "applied":
                warnings = []
                if record["components"]["engram"]["status"] == "unavailable":
                    warnings.append("Engram executable is not installed at ~/.local/bin/engram.")
                return _report(action, "applied", record,
                               "Private runtime already provisioned; no changes needed.", warnings)
            return _report(action, "interrupted", record,
                           "Private runtime provisioning was interrupted; rerun with --apply.")

        runtime_path = gateway / RUNTIME_NAME
        base_env = _base_env()
        python = _resolve_python(gateway, base_env)
        pg_dir = _resolve_postgres(gateway, base_env, specs["postgres_local"])
        uv = _require_tool(base_env, "uv")
        npm = _require_tool(base_env, "npm")
        ollama = _require_tool(base_env, "ollama")
        _check_loopback()
        if runtime_fd is None:
            runtime_fd = _open_runtime(stack, gateway_fd, create=True)
        # The check destination lives inside the private runtime, so the
        # directory must exist before stage_launchagents.py --check opens it.
        _run([str(python), "-B", str(gateway / "stage_launchagents.py"),
              "--gateway", str(gateway), "--destination", str(runtime_path / STAGE_NAME),
              "--check"], env=base_env, timeout=90, cwd=gateway)
        if record is None:
            record = _new_record(runtime_fd, gateway)
            _save_state(runtime_fd, record)

        warnings = []
        try:
            with _isolated_work(runtime_fd, runtime_path) as work_root:
                work = _work_env(work_root)
                _run_component(
                    record, runtime_fd, "python",
                    lambda: (None, _digest_of("python", str(python))),
                )
                _run_component(
                    record, runtime_fd, "litellm",
                    lambda: (_make_litellm(gateway, runtime_fd, runtime_path, work,
                                           python, uv, specs), specs["litellm_digest"]),
                )
                _run_component(
                    record, runtime_fd, "prisma",
                    lambda: (_make_prisma(gateway, runtime_path, work, specs),
                             specs["prisma_digest"]),
                )
                _run_component(
                    record, runtime_fd, "opencode",
                    lambda: (_make_opencode(gateway, runtime_fd, runtime_path, work,
                                            pg_dir, specs), specs["opencode_digest"]),
                )
                _run_component(
                    record, runtime_fd, "postgres",
                    lambda: (_make_postgres(gateway, runtime_fd, runtime_path, work,
                                            pg_dir, specs), specs["postgres_digest"]),
                )
                _run_component(
                    record, runtime_fd, "dcp",
                    lambda: (_make_dcp(gateway, runtime_fd, runtime_path, work,
                                       npm, specs), specs["dcp_digest"]),
                )
                _run_component(
                    record, runtime_fd, "ollama",
                    lambda: (_check_ollama(ollama), specs["ollama_digest"]),
                    digest=specs["ollama_digest"], force=True,
                )
                _run_component(
                    record, runtime_fd, "engram",
                    lambda: (None, _engram_digest()),
                    force=True, unavailable=True,
                )
                if record["components"]["engram"]["status"] == "unavailable":
                    warnings.append(
                        "Engram executable is not installed at ~/.local/bin/engram."
                    )
                _run_component(
                    record, runtime_fd, "plugins",
                    lambda: (None, specs["plugins_digest"]),
                    force=True,
                )
                # Stage launch agents only after every dependency step succeeds.
                _run_component(
                    record, runtime_fd, "launchagents",
                    lambda: _make_stage(
                        gateway, runtime_fd, runtime_path, work, python, specs
                    ),
                )
        except BaseException as exc:
            if isinstance(exc, ProvisionError):
                safe = exc
            elif isinstance(exc, KeyboardInterrupt):
                safe = _safe(
                    "Runtime provisioning was interrupted; rerun with --apply after inspection."
                )
            else:
                safe = _safe("Runtime provisioning failed before completion; rerun with --apply.")
            statuses = {
                name: record["components"][name]["status"] for name in COMPONENTS
            }
            print(json.dumps({
                "mode": "provision-runtime",
                "action": action,
                "status": "failed",
                "error": str(safe),
                "components": statuses,
            }, sort_keys=True))
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise safe from None

        changed = record["phase"] != "applied"
        record["phase"] = "applied"
        if changed:
            _save_state(runtime_fd, record)
        else:
            # External components may have refreshed their digest; persist only on change.
            current = _read_state(runtime_fd, gateway)
            if current != record:
                _save_state(runtime_fd, record)
        message = ("Private runtime provisioned."
                   if changed else "Private runtime already provisioned; no changes needed.")
        return _report(action, "applied", record, message, warnings)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway", required=True, type=Path,
                        help="Absolute installed gateway directory")
    parser.add_argument("--apply", action="store_true",
                        help="Perform runtime writes and trusted dependency commands")
    args = parser.parse_args()
    try:
        report = provision(args.gateway, args.apply)
    except ProvisionError as exc:
        print("Cannot provision runtime: " + str(exc), file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        print("Cannot provision runtime: runtime state or files could not be verified safely.",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Cannot provision runtime: interrupted; rerun with --apply after inspection.",
              file=sys.stderr)
        return 130
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
