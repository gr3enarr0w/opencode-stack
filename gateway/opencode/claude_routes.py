"""User selection policy for scoped native Claude SDK planning stages."""

import json
import os
from pathlib import Path
import stat

try:
    import claude_sdk
except ImportError:
    from . import claude_sdk

STAGES = ("plan", "consult", "review", "verify")
ROUTES_NAME = "claude-routes.json"
MAX_CONFIG_BYTES = 65536


def _config_path():
    return Path.home() / ".config/rex/gateway-private" / ROUTES_NAME


def _invalid():
    return ValueError("Invalid Claude routes configuration")


def _unsafe():
    return ValueError("Unsafe Claude routes configuration file")


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise _invalid()
        result[key] = value
    return result


def _reject_constant(_value):
    raise _invalid()


def _route(value, approved):
    if not isinstance(value, list) or not value:
        raise _invalid()
    if any(not isinstance(item, str) or (item != "auto" and item not in approved)
           for item in value):
        raise _invalid()
    if len(value) == 1:
        return tuple(value)
    if len(value) == 2 and value[0] == "auto" and value[1] != "auto":
        return tuple(value)
    raise _invalid()


def _parse(data, approved):
    try:
        document = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except ValueError:
        raise _invalid() from None
    except Exception:
        raise _invalid() from None
    if not isinstance(document, dict):
        raise _invalid()
    if "stages" in document:
        if set(document) != {"stages"} or not isinstance(document["stages"], dict):
            raise _invalid()
        stages = document["stages"]
    else:
        stages = document
    if any(not isinstance(name, str) or name not in STAGES for name in stages):
        raise _invalid()
    return {name: _route(value, approved) for name, value in stages.items()}


def _load_routes(approved):
    path = _config_path()
    try:
        before = path.lstat()
    except FileNotFoundError:
        return {}
    except OSError:
        raise _unsafe() from None
    if (not stat.S_ISREG(before.st_mode) or before.st_mode & 0o077
            or before.st_uid != os.geteuid()):
        raise _unsafe()
    flags = (os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return {}
    except OSError:
        raise _unsafe() from None
    try:
        after = os.fstat(fd)
        if (not stat.S_ISREG(after.st_mode) or after.st_mode & 0o077
                or after.st_uid != os.geteuid()
                or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)):
            raise _unsafe()
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(MAX_CONFIG_BYTES + 1)
    except ValueError:
        raise
    except OSError:
        raise _unsafe() from None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(data) > MAX_CONFIG_BYTES:
        raise _invalid()
    return _parse(data, approved)


def _tier_model(tier):
    try:
        model = claude_sdk.MODELS.get(tier)
    except TypeError:
        return None
    return model if isinstance(model, str) else None


def _key_present():
    try:
        return bool(claude_sdk.key_present())
    except Exception:
        return False


def choose(alias, stage, tier=None, *, fallback=False):
    """Return the approved Claude model to use, or None to leave OpenCode alone."""
    if stage not in STAGES:
        raise ValueError("Unsupported Claude route stage")
    approved = tuple(claude_sdk.MODELS.values())
    if isinstance(alias, str):
        if alias in approved:
            return alias
        if alias.startswith("claude-"):
            raise ValueError("Unsupported Claude model alias")
        if alias != "auto":
            return None
    elif alias is not None:
        return None
    route = _load_routes(approved).get(stage)
    if route is not None:
        if len(route) == 1:
            return None if route[0] == "auto" else route[0]
        return route[1] if fallback else None
    if not fallback:
        return None
    if stage == "consult":
        return _tier_model(tier)
    if not _key_present():
        return None
    if stage == "plan":
        return claude_sdk.MODELS.get("COMPLEX")
    return claude_sdk.MODELS.get("REASONING")
