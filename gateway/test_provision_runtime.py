"""Offline regression tests for the private runtime provisioning CLI."""
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import provision_runtime

SOURCE = Path(__file__).resolve().parent
TEMPLATE_NAME = "local.opencodestack.litellm.plist"
DCP_NAME = "@tarquinen/opencode-dcp"
DCP_VERSION = "3.2.2"


class ProvisionRuntimeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir(mode=0o700)
        self.gateway = self.home / "gateway"
        self.gateway.mkdir(mode=0o700)
        self.bin = self.home / "bin"
        self.bin.mkdir(mode=0o700)
        self.log = self.home / "actions.log"
        self._build_gateway()
        self._build_fixture_tools()

    def _write(self, path, content, mode=0o600):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        path.chmod(mode)

    def _build_gateway(self):
        pins = {
            "opencode_npm": "@opencode/cli@latest",
            "dcp_npm": DCP_NAME + "@" + DCP_VERSION,
            "litellm_requirement": "litellm[proxy]==1.113.4",
            "prisma_requirement": "prisma==0.15.0",
            "postgres_local": "18.3",
        }
        self._write(self.gateway / "versions.json", json.dumps(pins))
        for name in ("stage_launchagents.py", "install_inventory.py"):
            shutil.copy(SOURCE / name, self.gateway / name)
        self._write(self.gateway / "resolve-python.sh",
                    '#!/bin/sh\nprintf "%s\\n" "$TEST_PYTHON"\n', 0o700)
        self._write(self.gateway / "resolve-postgres.sh",
                    '#!/bin/sh\nprintf "%s\\n" "$HOME/pg"\n', 0o700)
        self._write(self.gateway / "update_opencode.py", "# fixture\n")

        opencode = self.gateway / "opencode"
        packages = [pins["dcp_npm"]] + list(provision_runtime.LOCAL_PLUGINS)
        self._write(opencode / "opencode.json", json.dumps({
            "plugins": [{"package": package} for package in packages],
            "instructions": [
                "./sprint-instructions.md",
                "./plugins/engram-memory/instructions.md",
            ],
        }))
        self._write(opencode / "sprint-instructions.md", "# Fixture instructions\n")
        self._write(opencode / "dcp.jsonc", json.dumps({"enabled": True}))
        for plugin, files in provision_runtime.PLUGIN_FILES.items():
            for filename in files:
                self._write(opencode / "plugins" / plugin / filename, "# fixture\n")
        self._write(opencode / "upstream-skills" / "catalog.json",
                    json.dumps([{"id": "sample-skill"}]))
        self._write(opencode / "upstream-skills" / "sample-skill" / "SKILL.md",
                    "# Sample skill\n")

        self.template = self.gateway / TEMPLATE_NAME
        self.template.write_bytes(self._template_bytes())
        self.template.chmod(0o600)

        pg = self.home / "pg"
        pg.mkdir(mode=0o700)
        self._write(pg / "initdb", """#!/bin/sh
set -eu
mkdir "$2"
: > "$2/PG_VERSION"
""", 0o700)
        for name in ("postgres", "psql"):
            self._write(pg / name, "#!/bin/sh\nexit 0\n", 0o700)

    @staticmethod
    def _template_bytes(extra=None):
        arguments = ["/bin/sh", provision_runtime.GATEWAY_MARKER + "/run-service.sh",
                     "litellm"]
        if extra is not None:
            arguments.append(extra)
        return plistlib.dumps({
            "Label": TEMPLATE_NAME[:-6],
            "ProgramArguments": arguments,
        })

    def _build_fixture_tools(self):
        uv = """#!/bin/sh
set -eu
log() { printf '%s\\n' "$1" >> "$HOME/actions.log"; }
if [ "$1" = venv ]; then
  log "uv-venv"
  venv=$4
  mkdir -p "$venv/bin"
  cat > "$venv/bin/python" <<'EOF'
#!/bin/sh
set -eu
log() { printf '%s\\n' "$1" >> "$HOME/actions.log"; }
if [ "$1" = "-c" ]; then
  printf '%s\\n' "$HOME/schema.prisma"
  exit 0
fi
if [ "$1" = "-m" ]; then
  log "prisma"
  exit 0
fi
if [ "$1" = "-B" ]; then
  log "opencode"
  mkdir -p "$HOME/gateway/runtime/opencode/node_modules/.bin"
  printf '#!/bin/sh\\nexit 0\\n' > "$HOME/gateway/runtime/opencode/node_modules/.bin/opencode"
  chmod 700 "$HOME/gateway/runtime/opencode/node_modules/.bin/opencode"
  exit 0
fi
exit 1
EOF
  chmod 700 "$venv/bin/python"
  exit 0
fi
if [ "$1" = pip ] && [ "$2" = install ]; then
  log "uv-pip"
  test -x "$4"
  test -z "${FAIL_PIP:-}"
  exit 0
fi
exit 1
"""
        npm = """#!/bin/sh
set -eu
log() { printf '%s\\n' "$1" >> "$HOME/actions.log"; }
log "npm-install"
prefix=
prev=
for arg in "$@"; do
  if [ "$prev" = "--prefix" ]; then prefix=$arg; fi
  prev=$arg
done
test -n "$prefix"
pkg="$prefix/node_modules/@tarquinen/opencode-dcp"
mkdir -p "$pkg"
cat > "$pkg/package.json" <<'EOF'
{"name":"@tarquinen/opencode-dcp","version":"3.2.2"}
EOF
"""
        ollama = """#!/bin/sh
set -eu
log() { printf '%s\\n' "$1" >> "$HOME/actions.log"; }
if [ "$1" = list ]; then
  if [ -f "$HOME/ollama-model" ]; then
    printf 'NAME ID SIZE MODIFIED\\nstrands-decider:2b-nvfp4 abc 1GB now\\n'
  else
    printf 'NAME ID SIZE MODIFIED\\n'
  fi
  exit 0
fi
if [ "$1" = pull ]; then
  log "ollama-pull"
  : > "$HOME/ollama-model"
  exit 0
fi
exit 1
"""
        for name, body in (("uv", uv), ("npm", npm), ("ollama", ollama)):
            self._write(self.bin / name, body, 0o700)

    def _env(self, **extra):
        env = {
            "PATH": str(self.bin) + ":/usr/bin:/bin",
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "TMPDIR": str(self.root),
            "TEST_PYTHON": sys.executable,
        }
        env.update(extra)
        return env

    def cli(self, apply=False, **extra):
        argv = [sys.executable, "-B", str(SOURCE / "provision_runtime.py"),
                "--gateway", str(self.gateway)]
        if apply:
            argv.append("--apply")
        return subprocess.run(argv, cwd=self.root, env=self._env(**extra),
                              capture_output=True, text=True, timeout=60)

    def test_preview_is_read_only_and_requires_template_marker(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["mode"], report["action"], report["status"]),
                         ("provision-runtime", "preview", "absent"))
        self.assertEqual(set(report["components"].values()), {"pending"})
        self.assertFalse((self.gateway / "runtime").exists())
        self.assertNotIn(str(self.root), result.stdout + result.stderr)

        self.template.write_bytes(plistlib.dumps({
            "Label": TEMPLATE_NAME[:-6],
            "ProgramArguments": ["/bin/sh", "/without/gateway/marker"],
        }))
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("LaunchAgent templates are missing or invalid", result.stderr)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        self.assertFalse((self.gateway / "runtime").exists())

    def test_apply_repeat_template_drift_and_managed_package_drift(self):
        result = self.cli(apply=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["action"], report["status"]), ("apply", "applied"))
        for name in ("python", "postgres", "litellm", "prisma", "opencode",
                     "dcp", "plugins", "launchagents", "ollama"):
            self.assertEqual(report["components"][name], "applied", name)
        self.assertEqual(report["components"]["engram"], "unavailable")
        self.assertTrue(report["warnings"])
        runtime = self.gateway / "runtime"
        self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)
        state = runtime / ".opencode-stack-runtime.json"
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o600)
        self.assertTrue((runtime / "launchagents-stage.ownership.json").is_file())
        self.assertNotIn(str(self.root), result.stdout + result.stderr)

        preview = self.cli()
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(json.loads(preview.stdout)["status"], "applied")

        repeated = self.cli(apply=True)
        self.assertEqual(repeated.returncode, 0, repeated.stderr)
        self.assertEqual(json.loads(repeated.stdout)["status"], "applied")

        package = (runtime / "dcp" / "node_modules" / "@tarquinen" /
                   "opencode-dcp" / "package.json")
        original = package.read_text(encoding="utf-8")
        package.write_text(json.dumps({"name": DCP_NAME, "version": "0.0.1"}),
                           encoding="utf-8")
        drifted = self.cli()
        self.assertEqual(drifted.returncode, 1)
        self.assertIn("version differs from the pin", drifted.stderr)
        self.assertNotIn(str(self.root), drifted.stdout + drifted.stderr)
        package.write_text(original, encoding="utf-8")

        self.template.write_bytes(self._template_bytes("--changed"))
        for apply in (False, True):
            refused = self.cli(apply=apply)
            self.assertEqual(refused.returncode, 1)
            self.assertIn("Runtime inputs changed for launchagents", refused.stderr)
            self.assertNotIn(str(self.root), refused.stdout + refused.stderr)

    def test_stage_check_runs_after_private_runtime_exists(self):
        real = self.gateway / "stage_launchagents.py"
        saved = self.gateway / "stage_launchagents.original.py"
        real.rename(saved)
        self.addCleanup(lambda: saved.replace(real))
        marker = self.home / "check-parent"
        self._write(real, f"""import os, stat, sys
from pathlib import Path
args = sys.argv
if '--check' in args:
    destination = Path(args[args.index('--destination') + 1])
    parent = destination.parent
    info = parent.stat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700:
        raise SystemExit(7)
    Path({str(marker)!r}).write_text('checked')
os.execv(sys.executable, [sys.executable, '-B', {str(saved)!r}, *args[1:]])
""", 0o700)
        result = self.cli(apply=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(marker.read_text(encoding="utf-8"), "checked")
        runtime = self.gateway / "runtime"
        self.assertEqual(stat.S_IMODE(runtime.stat().st_mode), 0o700)
        self.assertTrue((runtime / "launchagents-stage.ownership.json").is_file())

    def test_missing_stage_inventory_dependency_is_refused_before_writes(self):
        (self.gateway / "install_inventory.py").unlink()
        result = self.cli(apply=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Cannot safely read required gateway input: install_inventory.py",
                      result.stderr)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        self.assertFalse((self.gateway / "runtime").exists())

    def test_opencode_tmpdir_is_short_private_and_cleaned_up(self):
        specs = provision_runtime._load_sources(self.gateway)
        runtime = self.gateway / "runtime"
        runtime.mkdir(mode=0o700)
        fd = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.addCleanup(os.close, fd)
        work = {
            "PATH": str(self.bin) + ":/usr/bin:/bin",
            "HOME": str(self.home),
            "LANG": "C.UTF-8",
            "TMPDIR": str(self.root / "work-tmp"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
        }
        pg_dir = self.home / "pg"
        parent = Path("/private/tmp" if sys.platform == "darwin" else "/tmp")
        seen = []

        def check_env(env):
            tmpdir = Path(env["TMPDIR"])
            info = os.lstat(tmpdir)
            self.assertTrue(stat.S_ISDIR(info.st_mode))
            self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
            self.assertEqual(info.st_uid, os.geteuid())
            self.assertEqual(tmpdir.parent, parent)
            socket_path = os.fsencode(str(tmpdir)) + b"/.s.PGSQL.65535"
            self.assertLessEqual(len(socket_path), 103)
            self.assertEqual(env["XDG_CACHE_HOME"], work["XDG_CACHE_HOME"])
            self.assertEqual(env["HOME"], work["HOME"])
            self.assertEqual(env["OPENCODE_TEST_PG_BIN"], str(pg_dir))
            seen.append(tmpdir)

        def failing_run(argv, *, env, timeout, cwd=None, check=True):
            check_env(env)
            raise provision_runtime._safe("A required provisioning command failed.")

        with mock.patch.object(provision_runtime, "_run", side_effect=failing_run):
            with self.assertRaisesRegex(provision_runtime.ProvisionError,
                                        "A required provisioning command failed"):
                provision_runtime._make_opencode(
                    self.gateway, fd, runtime, work, pg_dir, specs)
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0].exists())
        self.assertFalse((runtime / "opencode").exists())

        def succeeding_run(argv, *, env, timeout, cwd=None, check=True):
            check_env(env)
            binary = runtime / "opencode" / "node_modules" / ".bin" / "opencode"
            self._write(binary, "#!/bin/sh\nexit 0\n", 0o700)
            return subprocess.CompletedProcess(argv, 0, b"", b"")

        with mock.patch.object(provision_runtime, "_run", side_effect=succeeding_run):
            identity = provision_runtime._make_opencode(
                self.gateway, fd, runtime, work, pg_dir, specs)
        self.assertEqual(identity, provision_runtime._directory_identity(runtime / "opencode"))
        self.assertEqual(len(seen), 2)
        self.assertFalse(seen[1].exists())
        self.assertNotEqual(seen[0], seen[1])

    def test_interrupted_apply_resumes_without_recreating_venv(self):
        failed = self.cli(apply=True, FAIL_PIP="1")
        self.assertEqual(failed.returncode, 1)
        report = json.loads(failed.stdout)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["components"]["litellm"], "interrupted")
        self.assertEqual(report["components"]["postgres"], "pending")
        self.assertIn("A required provisioning command failed.", report["error"])
        self.assertNotIn(str(self.root), json.dumps(report) + failed.stderr)

        preview = self.cli()
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertEqual(json.loads(preview.stdout)["status"], "interrupted")

        resumed = self.cli(apply=True)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(json.loads(resumed.stdout)["status"], "applied")
        actions = self.log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(actions.count("uv-venv"), 1)
        self.assertEqual(actions.count("uv-pip"), 2)

    def test_dcp_repair_refuses_mismatch_and_links_but_repairs_partial(self):
        specs = provision_runtime._load_sources(self.gateway)
        runtime = self.gateway / "runtime"
        runtime.mkdir(mode=0o700)
        fd = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.addCleanup(os.close, fd)
        work = {"PATH": str(self.bin) + ":/usr/bin:/bin",
                "HOME": str(self.home), "LANG": "C.UTF-8"}
        npm = str(self.bin / "npm")

        package = runtime / "dcp" / "node_modules" / "@tarquinen" / "opencode-dcp"
        package.mkdir(parents=True)
        (package / "package.json").write_text(
            json.dumps({"name": DCP_NAME, "version": "0.0.1"}), encoding="utf-8")
        with self.assertRaisesRegex(provision_runtime.ProvisionError,
                                    "version differs from the pin"):
            provision_runtime._make_dcp(
                self.gateway, fd, runtime, work, npm, specs)
        self.assertFalse(self.log.exists())

        shutil.rmtree(runtime / "dcp")
        outside = self.root / "outside"
        outside.mkdir(mode=0o700)
        sentinel = outside / "keep"
        sentinel.write_text("keep", encoding="utf-8")
        scoped = runtime / "dcp" / "node_modules" / "@tarquinen"
        scoped.mkdir(parents=True)
        (scoped / "foreign").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(provision_runtime.ProvisionError,
                                    "unsafe partial runtime directory"):
            provision_runtime._make_dcp(
                self.gateway, fd, runtime, work, npm, specs)
        self.assertFalse(self.log.exists())
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "keep")

        shutil.rmtree(runtime / "dcp")
        (runtime / "dcp").mkdir()
        identity = provision_runtime._make_dcp(
            self.gateway, fd, runtime, work, npm, specs)
        self.assertEqual(identity, provision_runtime._directory_identity(runtime / "dcp"))
        self.assertEqual(self.log.read_text(encoding="utf-8").splitlines(),
                         ["npm-install"])
        self.assertEqual(provision_runtime._make_dcp(
            self.gateway, fd, runtime, work, npm, specs), identity)
        self.assertEqual(self.log.read_text(encoding="utf-8").splitlines(),
                         ["npm-install"])

    def test_launchd_path_postgres_uses_managed_python_without_shell_override(self):
        root = self.root / "launchd"
        home = root / "home"
        gateway = home / "gateway"
        gateway.mkdir(parents=True, mode=0o700)
        for name in ("run-service.sh", "resolve-python.sh", "resolve-postgres.sh"):
            data = (SOURCE / name).read_text(encoding="utf-8")
            if name == "resolve-python.sh":
                data = (data.replace(
                    "/Library/Frameworks/Python.framework/Versions/3.12/bin/python3",
                    '"$HOME/missing-framework"')
                    .replace("/opt/homebrew/bin /usr/local/bin",
                             '"$HOME/missing-brew" "$HOME/missing-intel"'))
            target = gateway / name
            target.write_text(data, encoding="utf-8")
            target.chmod(0o600)
        self._write(gateway / "versions.json", json.dumps({"postgres_local": "18.3"}))
        runtime = gateway / "runtime"
        (runtime / "postgres").mkdir(parents=True, mode=0o700)
        (runtime / "postgres" / "PG_VERSION").write_text("18\n", encoding="utf-8")
        python = home / "python" / "bin" / "python3.12"
        self._write(python, """#!/bin/sh
case "$*" in
  *sys.implementation*) printf 'cpython 3 12\\n' ;;
  *versions.json*) printf '18.3\\n' ;;
  *) exit 1 ;;
esac
""", 0o700)
        managed = runtime / "litellm-venv" / "bin"
        managed.mkdir(parents=True, mode=0o700)
        (managed / "python").symlink_to(python)
        pg = home / "pg"
        pg.mkdir(mode=0o700)
        for name in ("postgres", "psql", "initdb"):
            self._write(pg / name, f"""#!/bin/sh
if [ "$1" = --version ]; then
  printf '%s\\n' '{name} (PostgreSQL) 18.3'
else
  printf '%s\\n' 'launched-{name}'
  printf '%s\\n' "LC_ALL=${{LC_ALL-}}"
fi
""", 0o700)
        launchd = {
            "HOME": str(home),
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "OPENCODE_STACK_POSTGRES_BIN": str(pg),
        }
        resolver = subprocess.run(
            ["/bin/sh", str(gateway / "resolve-python.sh")],
            env=launchd, capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(resolver.returncode, 0)
        result = subprocess.run(
            ["/bin/sh", str(gateway / "run-service.sh"), "postgres"],
            env=launchd, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("launched-postgres", result.stdout)
        self.assertIn("LC_ALL=C\n", result.stdout)
        explicit = subprocess.run(
            ["/bin/sh", str(gateway / "run-service.sh"), "postgres"],
            env=dict(launchd, LC_ALL="en_US.UTF-8"),
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(explicit.returncode, 0, explicit.stderr)
        self.assertIn("LC_ALL=en_US.UTF-8\n", explicit.stdout)
        invalid = dict(launchd, OPENCODE_STACK_PYTHON=str(home / "missing-python"))
        refused = subprocess.run(
            ["/bin/sh", str(gateway / "run-service.sh"), "postgres"],
            env=invalid, capture_output=True, text=True, timeout=15,
        )
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("OPENCODE_STACK_PYTHON", refused.stderr)

    def test_unmanaged_runtime_and_linked_runtime_are_refused(self):
        runtime = self.gateway / "runtime"
        runtime.mkdir(mode=0o700)
        foreign = runtime / "foreign"
        foreign.write_text("keep", encoding="utf-8")
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Refusing to adopt an unmanaged runtime directory", result.stderr)
        self.assertEqual(foreign.read_text(encoding="utf-8"), "keep")

        foreign.unlink()
        runtime.rmdir()
        outside = self.root / "outside"
        outside.mkdir(mode=0o700)
        runtime.symlink_to(outside, target_is_directory=True)
        result = self.cli()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Existing runtime directory is unsafe", result.stderr)
        self.assertEqual(list(outside.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
