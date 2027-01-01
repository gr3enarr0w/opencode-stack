"""Use the managed OpenCode service and build bounded local launch profiles."""
import base64
from contextlib import ExitStack, contextmanager
import fcntl
from functools import partial
import hashlib
import hmac
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import stat
import threading
from urllib.parse import urlsplit


_PROVIDER_KEYS = {
    "local-gateway": "OPENCODE_GATEWAY_KEY",
    "local-orchestrator": "OPENCODE_ORCHESTRATOR_KEY",
}
_PROVIDER_FILES = {
    "local-gateway": "opencode-key",
    "local-orchestrator": "opencode-orchestrator-key",
}
_PROFILE_FIELDS = {"$schema", "model", "small_model", "default_agent", "agents",
                   "permissions", "policies", "providers", "enabled_providers", "disabled_providers",
                   "compaction", "instructions", "plugins"}
_LIMIT = 16 * 1024 * 1024
_CATALOG = "opencode-stack-skill-catalog.md"
_ROUTING = Path(__file__).resolve().parent / "plugins" / "local-routing"
_ROUTING_FILES = ("index.ts", "task-signals.ts", "scope-offer.ts", "adviser.ts",
                  "compaction-receipt.ts", "free-budget-fallback.ts", "orchestrator-turn.ts")
_REQUEST_HEADERS = ("X-OpenCode-Session-ID", "X-Local-Session", "X-Local-Task", "X-Local-Kind",
                    "X-Local-Dispatch", "X-Local-Assignment", "X-Local-Parent",
                    "X-Local-Responsibility", "X-Local-Outcome", "X-Local-Outcome-ID",
                    "X-Local-Tool-Failures", "X-Local-Fallback")
_RESPONSE_HEADERS = ("X-Local-Outcome-Ack", "Retry-After")
_APPROVAL_LISTS = {
    "permission": re.compile(r"per_[A-Za-z0-9_-]{1,128}"),
    "form": re.compile(r"(?:form|frm)_[A-Za-z0-9_-]{1,128}"),
}


def _profile_file(path, *, limit, private=False):
    if path.resolve() != path:
        raise ValueError("protected profile input must use a canonical path")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        mode = stat.S_IMODE(info.st_mode)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_nlink != 1 or mode & (0o077 if private else 0o022)):
            raise ValueError("protected profile input must be a user-owned regular file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("protected profile input is too large")
    return data, mode


def managed_pending_approvals(session, environment=None):
    """Read one session's pending native approvals without starting the service."""
    if not re.fullmatch(r"ses_[A-Za-z0-9_-]{1,128}", session):
        raise ValueError("invalid OpenCode session ID")
    env = os.environ if environment is None else environment
    default_state = Path(env.get("HOME") or str(Path.home())) / ".local/state"
    state = Path(env.get("XDG_STATE_HOME") or default_state)
    if not state.is_absolute():
        return None
    path = state / "opencode/service.json"
    connection = None
    try:
        snapshot, _ = _profile_file(path, limit=16_384, private=True)
        service = json.loads(snapshot)
        if not isinstance(service, dict):
            return None
        url = service.get("url")
        password = service.get("password")
        if (not isinstance(url, str) or not isinstance(password, str)
                or not 0 < len(password) <= 2048):
            return None
        endpoint = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", url)
        if not endpoint or not 0 < int(endpoint[1]) <= 65535:
            return None
        token = base64.b64encode(("opencode:" + password).encode()).decode("ascii")
        headers = {"Authorization": f"Basic {token}", "Accept": "application/json"}
        connection = HTTPConnection("127.0.0.1", int(endpoint[1]), timeout=3)
        rows = []
        seen = set()
        for kind, pattern in _APPROVAL_LISTS.items():
            connection.request("GET", f"/api/session/{session}/{kind}", headers=headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    return None
                data = response.read(_LIMIT + 1)
            if len(data) > _LIMIT:
                return None
            result = json.loads(data)
            if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                return None
            for row in result["data"]:
                if not isinstance(row, dict):
                    return None
                identifier = row.get("id")
                if (not isinstance(identifier, str) or not pattern.fullmatch(identifier)
                        or identifier in seen or row.get("sessionID", session) != session):
                    return None
                status = row.get("state")
                if isinstance(status, dict):
                    status = status.get("status")
                if status not in (None, "pending"):
                    return None
                if kind == "permission" and (
                    row.get("sessionID") != session or not isinstance(row.get("action"), str)
                    or not isinstance(row.get("resources"), list)
                    or not all(isinstance(resource, str) for resource in row["resources"])
                ):
                    return None
                seen.add(identifier)
                rows.append(row)
        # If the process changed while reading, neither a positive match nor
        # an empty listing can establish what the current service holds.
        return rows if _profile_file(path, limit=16_384, private=True)[0] == snapshot else None
    except (HTTPException, OSError, ValueError):
        return None
    finally:
        if connection is not None:
            connection.close()


def _selected_assets(profile, path, home):
    assets = {}
    policy = profile.get("compaction")
    if policy is not None and (
        not isinstance(policy, dict) or set(policy) - {"auto", "buffer"}
        or ("auto" in policy and type(policy["auto"]) is not bool)
        or ("buffer" in policy and not re.fullmatch(r"(?:[0-9]+[kKmM]?|(?:100|[0-9]{1,2})%)", str(policy["buffer"])))
    ):
        raise ValueError("unsupported protected compaction policy")
    instructions = profile.get("instructions")
    if instructions:
        catalog = path.parent / _CATALOG
        if instructions not in ([str(catalog)], ["./" + _CATALOG], [_CATALOG]):
            raise ValueError("protected launch only supports the managed skill catalog")
        assets[_CATALOG], _ = _profile_file(catalog, limit=1_048_576, private=True)
        profile["instructions"] = ["./" + _CATALOG]
    plugins = profile.get("plugins")
    if not plugins:
        return assets
    known = {"./plugins/local-routing", str(_ROUTING)}
    if home and Path(home).is_absolute():
        known.add(str(Path(home) / ".config/rex/gateway/opencode/plugins/local-routing"))
    if (not isinstance(plugins, list) or len(plugins) != 1
            or not isinstance(plugins[0], dict) or set(plugins[0]) != {"package", "options"}
            or not isinstance(plugins[0]["package"], str) or plugins[0]["package"] not in known):
        raise ValueError("protected launch only supports bundled local routing")
    options = plugins[0]["options"]
    if (not isinstance(options, dict)
            or set(options) - {"routingSignals", "leadModel", "adviserModel", "forgeStreaming"}
            or any(type(options[name]) is not bool for name in ("routingSignals", "forgeStreaming")
                   if name in options)):
        raise ValueError("unsupported protected local routing options")
    for name in ("leadModel", "adviserModel"):
        if name not in options:
            continue
        route = options[name]
        provider, _, model = route.partition("/") if isinstance(route, str) else ("", "", "")
        if model not in profile["providers"].get(provider, {}).get("models", {}):
            raise ValueError("protected routing refers to an unconfigured model")
    for name in _ROUTING_FILES:
        assets["plugins/local-routing/" + name], _ = _profile_file(_ROUTING / name, limit=262_144)
    profile["plugins"] = [{"package": "./plugins/local-routing", "options": options}]
    return assets


def _exclude_project_input(path, project):
    if project is None:
        return
    if any(parent.samefile(project) for parent in path.resolve().parents if parent.exists()):
        raise ValueError("protected profile or credentials overlap the selected worktree")


def read_profile(environment, *, project=None):
    home = environment.get("HOME")
    config_home = environment.get("XDG_CONFIG_HOME") or (
        str(Path(home) / ".config") if home else None)
    if not config_home or not Path(config_home).is_absolute():
        raise ValueError("an absolute user OpenCode configuration directory is required")
    path = Path(config_home) / "opencode" / "opencode.json"
    alternate = environment.get("OPENCODE_CONFIG")
    if (environment.get("OPENCODE_CONFIG_DIR") or environment.get("OPENCODE_CONFIG_CONTENT")
            or (alternate and Path(alternate) != path)):
        raise ValueError("project or alternate configuration is unavailable in protected launch")
    _exclude_project_input(path, project)
    data, mode = _profile_file(path, limit=1_048_576)
    profile = json.loads(data)
    if not isinstance(profile, dict):
        raise ValueError("protected profile must be a JSON object")
    unsupported = set(profile) - _PROFILE_FIELDS
    if any(profile[name] for name in unsupported):
        raise ValueError("protected profile contains unsupported extensions or settings")
    profile = {name: val for name, val in profile.items() if name in _PROFILE_FIELDS}
    providers = profile.get("providers")
    if not isinstance(providers, dict) or not providers or set(providers) - set(_PROVIDER_KEYS):
        raise ValueError("protected launch requires explicitly configured local gateway providers")
    routes = {}
    for name, provider in providers.items():
        if not isinstance(provider, dict) or provider.get("package") != "@opencode/ai/providers/openai-compatible":
            raise ValueError("unsupported protected gateway provider")
        settings = provider.get("settings")
        models = provider.get("models")
        if (not isinstance(settings, dict) or set(settings) - {"baseURL", "apiKey"}
                or not isinstance(models, dict) or not models
                or not all(re.fullmatch(r"[A-Za-z0-9_.:-]+", model) for model in models)):
            raise ValueError("unsupported protected gateway settings")
        base_url = settings.get("baseURL")
        if not isinstance(base_url, str):
            raise ValueError("protected gateway must have a text endpoint")
        endpoint = urlsplit(base_url)
        if (endpoint.scheme != "http" or endpoint.hostname != "127.0.0.1"
                or endpoint.username or endpoint.password or not endpoint.port
                or endpoint.path.rstrip("/") != "/v1" or endpoint.query or endpoint.fragment):
            raise ValueError("protected gateway must be an explicit IPv4 loopback /v1 endpoint")
        key_name = _PROVIDER_KEYS[name]
        reference = settings.get("apiKey")
        if reference == "{env:" + key_name + "}":
            key = environment.get(key_name)
        elif home and Path(home).is_absolute() and isinstance(reference, str) and reference.startswith("{file:"):
            key_file = Path(home) / ".config/rex/gateway-private" / _PROVIDER_FILES[name]
            if reference != "{file:" + str(key_file) + "}":
                raise ValueError("protected gateway credential file is outside managed storage")
            _exclude_project_input(key_file, project)
            encoded, _ = _profile_file(key_file, limit=2048, private=True)
            try:
                key = encoded.decode("ascii").strip()
            except UnicodeError as exc:
                raise ValueError("protected gateway credential file is invalid") from exc
        else:
            key = reference if not mode & 0o077 else None
        if not isinstance(key, str) or not 0 < len(key) <= 2048 or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", key):
            raise ValueError("protected gateway requires its scoped credential in the launcher environment")
        token = secrets.token_urlsafe(32)
        routes[token] = (endpoint.port, key, frozenset(models))
        provider.pop("env", None)
        provider["settings"] = {"apiKey": token}
    return profile, routes, _selected_assets(profile, path, home)


class _Relay(BaseHTTPRequestHandler):
    def __init__(self, *args, routes, **kwargs):
        self.routes = routes
        super().__init__(*args, **kwargs)

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return
        authorization = self.headers.get("Authorization", "")
        route = next((route for token, route in self.routes.items()
                      if authorization.isascii() and hmac.compare_digest(authorization, "Bearer " + token)), None)
        if route is None:
            self.send_error(401)
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
                raise ValueError
            length = int(lengths[0])
            if not 0 < length <= _LIMIT:
                raise ValueError
            body = self.rfile.read(length)
            request = json.loads(body)
            if not isinstance(request, dict) or not isinstance(request.get("model"), str):
                raise ValueError
        except (ValueError, OSError):
            self.send_error(400)
            return
        port, key, models = route
        if request["model"] not in models:
            self.send_error(403)
            return
        upstream = HTTPConnection("127.0.0.1", port, timeout=120)
        responded = False
        try:
            headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
            for header in _REQUEST_HEADERS:
                value = self.headers.get(header)
                if value and len(value) <= 256 and re.fullmatch(r"[A-Za-z0-9._:-]+", value):
                    headers[header] = value
            upstream.request("POST", self.path, body, headers)
            with upstream.getresponse() as response:
                if not (200 <= response.status < 300 or 400 <= response.status <= 599):
                    self.send_error(502)
                    return
                content_type = response.getheader("Content-Type", "application/json")
                if not re.fullmatch(r"[A-Za-z0-9/;=._+ -]{1,100}", content_type):
                    self.send_error(502)
                    return
                error = None
                if response.status >= 400:
                    error = response.read(262_145)
                    if len(error) > 262_144 or not content_type.startswith("application/json"):
                        self.send_error(response.status)
                        return
                    error = error.replace(key.encode("ascii"), b"[redacted]")
                self.send_response(response.status)
                self.send_header("Content-Type", content_type)
                for header in _RESPONSE_HEADERS:
                    value = response.getheader(header)
                    if value and re.fullmatch(r"[A-Za-z0-9,._:+ -]{1,256}", value) and key not in value:
                        self.send_header(header, value)
                self.send_header("Connection", "close")
                self.end_headers()
                responded = True
                if error is not None:
                    self.wfile.write(error)
                    return
                while block := response.read1(65536):
                    self.wfile.write(block)
                    self.wfile.flush()
        except (HTTPException, OSError):
            if not responded:
                self.send_error(502)
        finally:
            upstream.close()


@contextmanager
def protected_session_data(environment, project):
    """Persist only data created by this protected launcher for this worktree."""
    home = Path(environment.get("HOME", ""))
    if not home.is_absolute() or home.resolve() != home or home == Path("/"):
        raise ValueError("protected sessions require a canonical user home")
    identity = project.stat()
    key = hashlib.sha256(json.dumps(
        [str(project), identity.st_dev, identity.st_ino], separators=(",", ":"),
    ).encode()).hexdigest()
    private_components = ("opencode-stack", "protected-worktrees", key, "data")
    store = home / ".local" / "state" / Path(*private_components[:2])
    namespace = store / key / "data"
    if store.is_relative_to(project) or project.is_relative_to(store):
        raise ValueError("protected session storage overlaps the selected worktree")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        fd = os.open(home, flags)
        stack.callback(os.close, fd)
        for name in (None, ".local", "state", *private_components):
            if name is not None:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                fd = os.open(name, flags, dir_fd=fd)
                stack.callback(os.close, fd)
            info = os.fstat(fd)
            mode = stat.S_IMODE(info.st_mode)
            private = name in private_components
            if (info.st_uid != os.getuid() or mode & 0o022 or (private and mode != 0o700)):
                raise ValueError("protected session storage is not private and user-owned")
            if name == key:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise ValueError("another protected session is using this worktree") from exc
        if not os.path.samestat(os.fstat(fd), namespace.lstat()):
            raise ValueError("protected session storage changed during launch")
        yield namespace


@contextmanager
def protected_gateway(environment, *, project=None):
    profile, routes, assets = read_profile(environment, project=project)
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(_Relay, routes=routes)) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        for provider in profile["providers"].values():
            provider["settings"]["baseURL"] = origin + "/v1"
        task_signals = "plugins/local-routing/task-signals.ts"
        if task_signals in assets:
            original = b'export const LOCAL_LITELLM_ORIGIN = "http://127.0.0.1:4412"'
            if assets[task_signals].count(original) != 1:
                raise ValueError("bundled local routing has an unsupported relay setting")
            replacement = b'export const LOCAL_LITELLM_ORIGIN = "' + origin.encode("ascii") + b'"'
            assets[task_signals] = assets[task_signals].replace(original, replacement)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield profile, server.server_port, assets
        finally:
            server.shutdown()
            thread.join()
