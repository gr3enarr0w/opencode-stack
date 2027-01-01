"""Regression tests for the macOS provisioning orchestrator using disposable homes."""

from contextlib import redirect_stderr, redirect_stdout
import io, json, os, plistlib, shutil, tempfile, types, unittest
from pathlib import Path
from unittest.mock import patch

import gsd_install, managed_jobs, migrate_profile, provision_mac, service_lifecycle, setup_mac, setup_service, update_journal
import installer_ssh, ssh_stage
from test_gsd_install import integrity_for, make_tar

SECRET = 'provision-mac-fixture-provider-secret-41'


class FakeLaunchctl:
    def __init__(self):
        self.domain = f'gui/{os.getuid()}'
        self.loaded_paths = set()

    def loaded(self, path):
        return str(path) in self.loaded_paths

    def change(self, path, active):
        (self.loaded_paths.add if active else self.loaded_paths.discard)(str(path))


class ProvisionMacTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home, self.source = self.root / 'home', self.root / 'source'
        for path in (self.home, self.source):
            path.mkdir(mode=0o700)
        for name in ('setup_mac.py', 'migrate_profile.py', 'provider_profiles.py',
                     'provision_runtime.py'):
            (self.source / name).write_text('# fixture\n', encoding='utf-8')
            (self.source / name).chmod(0o600)
        template = self.source / 'local.opencodestack.litellm.plist'
        template.write_bytes(plistlib.dumps({
            'Label': 'local.opencodestack.litellm',
            'ProgramArguments': ['/bin/sh', '__OPENCODE_STACK_GATEWAY__/run-service.sh', 'litellm'],
        }))
        template.chmod(0o600)
        opencode = self.source / 'opencode'
        plugins = opencode / 'plugins'
        plugins.mkdir(parents=True)
        (opencode / 'opencode.json').write_text(json.dumps({
            'plugins': [
                {'package': '@tarquinen/opencode-dcp@3.2.2'},
                {'package': './plugins/local-routing', 'options': {'routingSignals': True}},
                {'package': './plugins/engram-memory'},
                {'package': './plugins/engram-decision-review'},
                {'package': './plugins/local-skill-router'},
                {'package': './plugins/tracker-reconciliation'},
            ],
            'instructions': [
                './sprint-instructions.md',
                './plugins/engram-memory/instructions.md',
            ],
        }), encoding='utf-8')
        (opencode / 'sprint-instructions.md').write_text('# fixture instructions\n', encoding='utf-8')
        for name in ('local-routing', 'engram-memory', 'engram-decision-review',
                     'local-skill-router', 'tracker-reconciliation'):
            plugin = plugins / name
            plugin.mkdir()
            (plugin / 'index.ts').write_text('// fixture plugin\n', encoding='utf-8')
        (plugins / 'engram-memory' / 'instructions.md').write_text(
            '# fixture memory instructions\n', encoding='utf-8')
        self.profile = self.root / 'providers.json'
        self.profile.write_text(json.dumps({
            'profiles': [{'id': 'fixture', 'connected': True, 'operator': 'local operator',
                          'account': 'fixture account', 'endpoint': 'http://127.0.0.1:12345/v1',
                          'api_key_env': 'FIXTURE_PROVIDER_KEY'}],
            'routes': [{'alias': 'local-chat', 'profile': 'fixture',
                        'model': 'openai/local-chat'}],
        }), encoding='utf-8')
        self.profile.chmod(0o600)
        clean = {'OPENCODE_CONFIG', 'OPENCODE_CONFIG_DIR', 'OPENCODE_CONFIG_CONTENT',
                 'XDG_CONFIG_HOME', 'OPENCODE_GATEWAY_KEY', 'OPENCODE_ORCHESTRATOR_KEY',
                 'FIXTURE_PROVIDER_KEY', 'FIXTURE_LEAD_KEY', 'FIXTURE_ADVISER_KEY'}
        self.env = {k: v for k, v in os.environ.items() if k not in clean}
        self.env.update({'HOME': str(self.home), 'FIXTURE_PROVIDER_KEY': SECRET,
                         'OPENCODE_GATEWAY_KEY': 'gateway-fixture-key',
                         'OPENCODE_ORCHESTRATOR_KEY': 'orchestrator-fixture-key'})

    def generated(self, env):
        with patch.dict(os.environ, env, clear=False):
            outputs, _ = setup_mac.generate_configs(types.SimpleNamespace(
                profile=self.profile, no_paid=False, recovery=False))
        return outputs

    def local_tool(self):
        def run(gateway, script, args, home, env, label, timeout=120):
            argv = [str(arg) for arg in args]
            home, name = Path(home), Path(script).name
            arg = lambda flag: argv[argv.index(flag) + 1]
            if name == 'provision_runtime.py':
                package = Path(gateway)
                for part in provision_mac.DCP_REL.split('/'):
                    package = package / part
                    package.mkdir(mode=0o700, exist_ok=True)
                metadata = package / 'package.json'
                metadata.write_text(json.dumps({
                    'name': '@tarquinen/opencode-dcp', 'version': '3.2.2',
                }), encoding='utf-8')
                metadata.chmod(0o600)
                return
            if name == 'setup_mac.py':
                if '--prepare' in argv:
                    setup_mac.prepare(home, Path(gateway), Path(arg('--prepare')), self.generated(env))
                elif '--rollback-service' in argv:
                    setup_service.rollback_inputs(home, True)
                elif '--provision-service' in argv:
                    setup_service.provision_inputs(home, Path(gateway), Path(arg('--profile')), True)
                elif '--stage' in argv and '--apply' in argv:
                    managed_jobs.manage(home, Path(arg('--stage')) / 'LaunchAgents', 'apply')
                elif '--stage' in argv:
                    setup_mac.verify_stage_configs(Path(arg('--stage')))
                else:
                    raise AssertionError(f'unexpected setup_mac args: {argv}')
            elif name == 'migrate_profile.py':
                profile = Path(arg('--profile')) if '--profile' in argv else None
                with redirect_stdout(io.StringIO()):
                    migrate_profile.migrate(
                        types.SimpleNamespace(action=argv[0], profile=profile, home=home),
                        home / '.config/opencode')
            else:
                raise AssertionError(f'unexpected tool: {name}')
        return run

    def activate(self, launchctl):
        def run(home, launchctl_factory):
            home = Path(home)
            if service_lifecycle.inspect_lifecycle(home, launchctl.domain).get('status') == 'interrupted':
                service_lifecycle.manage(home, launchctl, 'recover', apply=True)
            return setup_service.activate(home, launchctl, apply=True), launchctl
        return run

    def apply_healthy(self, launchctl):
        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)), \
                patch.object(provision_mac, '_run_tool', new=self.local_tool()), \
                patch.object(provision_mac, '_activate', new=self.activate(launchctl)):
            applied = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=True,
                launchctl_factory=lambda: launchctl,
                health_check=lambda home, env: 'local roster verified without inference',
                sleep=lambda interval: None)
        self.assertEqual(applied['status'], 'applied', applied.get('error'))
        return applied

    def test_release_route_requires_bindings_and_calls_adapter(self):
        import upgrade_rollback
        plan = {"journal_plan": {"hosts": {"host": {"components": {
            "gateway": {"desired": "a" * 40}}}}}}
        deployment = self.root / "release"
        runtimes = self.root / "runtimes.json"
        hosts = {"host": {"home": str(self.home)}}
        with patch.object(upgrade_rollback, "read_plan", return_value=plan), \
             patch.object(update_journal, "load_installer_runtimes", return_value=hosts), \
             patch.object(upgrade_rollback, "installer_update", return_value={"status": "preview"}) as adapter:
            result = provision_mac.release_update_command(
                self.source, deployment, runtimes, "preview")
            self.assertEqual(result["status"], "preview")
            adapter.assert_called_once_with(deployment, hosts, action="preview",
                                            apply=False, health=None)
        with patch.object(upgrade_rollback, "read_plan", return_value=plan), \
             patch.object(update_journal, "load_installer_runtimes",
                          side_effect=update_journal.UpdateJournalError("missing binding")), \
             patch.object(upgrade_rollback, "installer_update") as adapter:
            with self.assertRaises(provision_mac.ProvisionError):
                provision_mac.release_update_command(self.source, deployment, runtimes, "preview")
            adapter.assert_not_called()

    def test_cli_preview_is_read_only_and_reports_plan(self):
        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = provision_mac.main(
                    ['--home', str(self.home), '--gateway', str(self.source)], env=self.env)
        self.assertEqual(code, 0, err.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual((report['mode'], report['status'], report['installation']),
                         ('preview', 'ready', 'fresh'))
        self.assertTrue(report['profile_required'])
        self.assertEqual(report['conflicts'], [])
        self.assertTrue({'activation', 'health'} <= set(report['steps']))
        self.assertEqual(list(self.home.iterdir()), [])
        transcript = out.getvalue() + err.getvalue()
        self.assertNotIn(str(self.root), transcript)
        self.assertNotIn(SECRET, transcript)

    def test_update_journal_requires_explicit_validated_deployment_and_runtime(self):
        (self.source / 'update_journal.py').write_text('# fixture\n', encoding='utf-8')
        (self.source / 'update_journal.py').chmod(0o600)
        deployment = self.root / 'deployment'
        deployment.mkdir(mode=0o700)
        plan = update_journal.build_plan('fixture-deployment', {
            'host-one': {
                'domain': f'gui/{os.getuid()}',
                'components': {'managed_jobs': {
                    'previous': 'v1', 'desired': 'v2', 'integrity': 'a' * 64,
                }},
            },
        })
        update_journal.write_plan(deployment, plan)
        runtimes = self.root / 'runtimes.json'
        runtimes.write_text(json.dumps({
            'host-one': {
                'home': str(self.home),
                'stage': str(self.root / 'stage'),
            },
        }), encoding='utf-8')
        response = provision_mac.subprocess.CompletedProcess(
            [], 0, stdout=json.dumps({'status': 'preview', 'hosts': {}}), stderr='')
        captured = []

        def run(argv, **kwargs):
            captured.append((argv, kwargs))
            return response

        with patch.object(provision_mac.subprocess, 'run', new=run):
            preview = provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'preview')
            resumed_preview = provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'resume')
            resumed = provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'resume', apply=True)
        self.assertEqual(preview['mode'], 'preview')
        self.assertEqual(resumed_preview['apply'], False)
        self.assertEqual(resumed['apply'], True)
        self.assertEqual(sorted(preview['hosts']), ['host-one'])
        self.assertEqual(len(captured), 3)
        for argv, kwargs in captured:
            self.assertEqual(argv[:3], [provision_mac.sys.executable, '-B',
                                        str(self.source / 'update_journal.py')])
            self.assertNotIn('shell', kwargs)
            self.assertFalse(kwargs.get('shell', False))
        self.assertEqual(captured[0][0][3:], [
            'preview', '--deployment', str(deployment), '--runtimes', str(runtimes)])
        self.assertEqual(captured[1][0][3:], [
            'resume', '--deployment', str(deployment), '--runtimes', str(runtimes)])
        self.assertEqual(captured[2][0][3:], [
            'resume', '--deployment', str(deployment), '--runtimes', str(runtimes), '--apply'])

        with self.assertRaises(provision_mac.ProvisionError):
            provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'preview', apply=True)
        bad_runtimes = self.root / 'bad-runtimes.json'
        bad_runtimes.write_text(json.dumps({'host-one': {
            'home': str(self.home), 'stage': str(self.root / 'stage'), 'manager': 'evil',
        }}), encoding='utf-8')
        with self.assertRaises(provision_mac.ProvisionError):
            provision_mac.update_journal_command(
                self.source, deployment, bad_runtimes, 'preview')
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = provision_mac.main(
                ['--update-deployment', str(deployment), '--update-runtimes',
                 str(runtimes), '--apply'], env=self.env)
        self.assertEqual(code, 1)
        self.assertIn('preview cannot apply changes', err.getvalue())
        self.assertEqual(captured[0][0][3:], [
            'preview', '--deployment', str(deployment), '--runtimes', str(runtimes)])

    def test_update_revision_activation_validates_plan_checkout_and_linux_binding(self):
        (self.source / 'update_journal.py').write_text('# fixture\n', encoding='utf-8')
        (self.source / 'update_journal.py').chmod(0o600)
        deployment = self.root / 'update-deployment'
        deployment.mkdir(mode=0o700)
        revision = 'a' * 40
        plan = update_journal.build_plan('update-deployment', {
            'host-one': {
                'domain': f'gui/{os.getuid()}',
                'components': {'managed_jobs': {
                    'previous': 'v1', 'desired': revision, 'integrity': 'a' * 64,
                }},
            },
        })
        update_journal.write_plan(deployment, plan)
        runtimes = self.root / 'update-runtimes.json'
        runtimes.write_text(json.dumps({
            'host-one': {'home': str(self.home), 'stage': str(self.root / 'stage')},
        }), encoding='utf-8')

        def manage_result(directory, hosts, action='update', apply=False):
            return {'status': 'applied' if apply else 'preview', 'hosts': {}}

        with patch.object(provision_mac, '_git_revision', return_value=revision), \
                patch.object(update_journal, 'manage',
                             side_effect=manage_result) as manage:
            preview = provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'update', revision=revision)
            applied = provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'update', apply=True, revision=revision)
        self.assertEqual(preview, {'status': 'preview', 'hosts': {}})
        self.assertEqual(applied, {'status': 'applied', 'hosts': {}})
        self.assertEqual(manage.call_count, 2)
        for call, expected_apply in zip(manage.call_args_list, (False, True)):
            self.assertEqual(call.args[0], deployment)
            self.assertEqual(list(call.args[1]), ['host-one'])
            self.assertEqual(call.kwargs, {'action': 'update', 'apply': expected_apply})

        with patch.object(provision_mac, '_git_revision', return_value=revision), \
                patch.object(update_journal, 'manage',
                             return_value={'status': 'updated', 'hosts': {}}):
            with self.assertRaisesRegex(provision_mac.ProvisionError,
                                        'Update preview must not apply changes'):
                provision_mac.update_journal_command(
                    self.source, deployment, runtimes, 'update', revision=revision)

        for bad in (revision.upper(), revision[:-1], 'g' * 40):
            with self.assertRaisesRegex(provision_mac.ProvisionError,
                                        'full 40-character lowercase Git SHA'):
                provision_mac.update_journal_command(
                    self.source, deployment, runtimes, 'update', revision=bad)
        with patch.object(provision_mac, '_git_revision', return_value='b' * 40):
            with self.assertRaisesRegex(provision_mac.ProvisionError,
                                        'does not match the supplied update revision'):
                provision_mac.update_journal_command(
                    self.source, deployment, runtimes, 'update', revision=revision)

        mismatched = update_journal.build_plan('update-deployment', {
            'host-one': {
                'domain': f'gui/{os.getuid()}',
                'components': {'managed_jobs': {
                    'previous': 'v1', 'desired': 'b' * 40, 'integrity': 'a' * 64,
                }},
            },
        })
        deployment = self.root / 'mismatched-deployment'
        deployment.mkdir(mode=0o700)
        update_journal.write_plan(deployment, mismatched)
        with patch.object(provision_mac, '_git_revision', return_value=revision):
            with self.assertRaisesRegex(provision_mac.ProvisionError,
                                        'must target the supplied update revision'):
                provision_mac.update_journal_command(
                    self.source, deployment, runtimes, 'update', revision=revision)

        linux_plan = update_journal.build_plan('update-deployment', {
            'linux': {
                'domain': 'linux/1',
                'components': {'linux_services': {
                    'previous': 'absent', 'desired': revision, 'integrity': 'b' * 64,
                }},
            },
        })
        deployment = self.root / 'linux_plan-deployment'
        deployment.mkdir(mode=0o700)
        update_journal.write_plan(deployment, linux_plan)
        linux_runtimes = self.root / 'linux-update-runtimes.json'
        linux_runtimes.write_text(json.dumps({
            'linux': {'kind': 'linux_services', 'home': str(self.root / 'linux-home'),
                      'stage': str(self.root / 'linux-stage'), 'placement': {}},
        }), encoding='utf-8')
        with patch.object(provision_mac, '_git_revision', return_value=revision), \
                patch.object(update_journal, 'manage') as manage:
            with self.assertRaisesRegex(
                    provision_mac.ProvisionError,
                    'installer requires an explicitly bound manager factory'):
                provision_mac.update_journal_command(
                    self.source, deployment, linux_runtimes, 'update', revision=revision)
        manage.assert_not_called()

        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = provision_mac.main(
                ['--update-deployment', str(deployment), '--update-runtimes',
                 str(linux_runtimes), '--update-resume', '--update-revision', revision],
                env=self.env)
        self.assertEqual(code, 1)
        self.assertIn('cannot combine --update-resume and --update-revision', err.getvalue())

    def test_release_route_retains_verified_ssh_lifecycle_and_refuses_conflicts(self):
        import installer_ssh
        import upgrade_rollback
        plan = {"journal_plan": {"hosts": {"forge": {"domain": "linux/123",
                                                        "components": {}}}}}
        runner = object()
        lifecycle = object()
        hosts = {"forge": {"kind": "linux_services", "home": str(self.home),
                            "placement": {}, "manager": object()}}
        def attach(values, host, config, bound_runner, *, allow_system_service=False):
            self.assertIs(bound_runner, runner)
            values[host]["ssh"] = {"fixture": True}
            values[host]["remote_lifecycle"] = lifecycle
        with patch.object(upgrade_rollback, "read_plan", return_value=plan), \
             patch.object(installer_ssh, "bind", return_value=("forge", {}, runner)) as bind, \
             patch.object(installer_ssh, "attach", side_effect=attach), \
             patch.object(update_journal, "bind_manager_factory", return_value=object()), \
             patch.object(update_journal, "load_installer_runtimes", return_value=hosts), \
             patch.object(update_journal, "_validate_runtimes", side_effect=lambda plan, values, **kw: values), \
             patch.object(upgrade_rollback, "installer_update", return_value={"status": "preview"}) as adapter:
            result = provision_mac.release_update_command(
                self.source, self.root / "release", self.root / "runtime.json",
                "preview", ssh_binding=self.root / "ssh.json")
            self.assertEqual(result["status"], "preview")
            self.assertIs(adapter.call_args.args[1]["forge"]["remote_lifecycle"], lifecycle)
            adapter.reset_mock()
            with self.assertRaises(provision_mac.ProvisionError):
                provision_mac.release_update_command(
                    self.source, self.root / "release", self.root / "runtime.json",
                    "preview", ssh_binding=self.root / "ssh.json", local_linux_host="forge")
            adapter.assert_not_called()
            self.assertEqual(bind.call_count, 1)

    def test_release_cli_binds_only_explicit_local_linux_user(self):
        import upgrade_rollback
        host = "local"
        plan = {"journal_plan": {"hosts": {host: {
            "domain": f"linux/{os.getuid()}", "components": {}}}}}
        runtimes = self.root / "local-linux.json"
        runtimes.write_text(json.dumps({host: {
            "kind": "linux_services", "home": str(self.home),
            "stage": str(self.root / "stage"), "placement": {}}}))
        manager = object()
        args = ["--update-release", "--update-local-linux-host", host,
                "--update-deployment", str(self.root / "release"),
                "--update-runtimes", str(runtimes)]
        with patch.object(provision_mac.sys, "platform", "linux"), \
             patch.object(Path, "home", return_value=self.home), \
             patch.object(upgrade_rollback, "read_plan", return_value=plan), \
             patch.object(update_journal, "_systemd_manager", return_value=manager), \
             patch.object(upgrade_rollback, "installer_update",
                          return_value={"status": "preview"}) as adapter, \
             redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(provision_mac.main(args), 0)
            self.assertIs(adapter.call_args.args[1][host]["manager"], manager)
            adapter.reset_mock()
            runtimes.write_text(json.dumps({host: {
                "kind": "linux_services", "home": str(self.root / "other"),
                "stage": str(self.root / "stage"), "placement": {}}}))
            self.assertEqual(provision_mac.main(args), 1)
            adapter.assert_not_called()
            self.assertEqual(provision_mac.main([a for a in args if a not in
                ("--update-local-linux-host", host)]), 1)
            adapter.assert_not_called()

    def test_release_cli_binds_scoped_verification_for_mutation(self):
        import upgrade_rollback
        host = "local"
        plan = {"journal_plan": {"hosts": {host: {
            "domain": f"linux/{os.getuid()}", "components": {}}}}}
        key = self.home / "discovery-key"
        key.write_text("fixture-discovery-token\n")
        key.chmod(0o600)
        install_dir = self.root / "installed"
        install_dir.mkdir(mode=0o700)
        binary = install_dir / "client"
        binary.write_text("#!/bin/sh\nprintf 'opencode v2.7.0\\n'\n")
        binary.chmod(0o700)
        bindir = self.root / "bin"
        bindir.mkdir(mode=0o700)
        (bindir / "managed").symlink_to("../installed/client")
        alias = bindir / "opencode"
        alias.symlink_to("managed")
        verification = {
            "discovery_url": "http://127.0.0.1:16412/v1/models",
            "discovery_token_file": str(key),
            "client_binaries": {"desktop": str(binary), "terminal": str(alias)},
        }
        runtime = {"kind": "linux_services", "home": str(self.home),
                   "stage": str(self.root / "stage"), "placement": {},
                   "verification": verification}
        runtimes = self.root / "local-release.json"
        runtimes.write_text(json.dumps({host: runtime}))
        args = ["--update-release", "--update-local-linux-host", host,
                "--update-deployment", str(self.root / "release"),
                "--update-runtimes", str(runtimes), "--update-resume", "--apply"]
        with patch.object(provision_mac.sys, "platform", "linux"), \
             patch.object(Path, "home", return_value=self.home), \
             patch.object(upgrade_rollback, "read_plan", return_value=plan), \
             patch.object(update_journal, "_systemd_manager", return_value=object()), \
             patch.object(upgrade_rollback, "installer_update",
                          return_value={"status": "applied"}) as adapter, \
             redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as err:
            self.assertEqual(provision_mac.main(args), 0)
            verified = adapter.call_args.args[1][host]
            self.assertEqual(verified["discovery_token"], "fixture-discovery-token")
            self.assertEqual(verified["discovery_url"], verification["discovery_url"])
            self.assertEqual(verified["client_binaries"],
                             {"desktop": str(binary), "terminal": str(binary)})
            self.assertNotIn("fixture-discovery-token", output.getvalue())
            adapter.reset_mock()
            key.chmod(0o644)
            self.assertEqual(provision_mac.main(args), 1)
            self.assertNotIn("fixture-discovery-token", err.getvalue())
            adapter.assert_not_called()
            key.chmod(0o600)
            with patch.object(provision_mac, "private_file") as read_key:
                runtimes.chmod(0o666)
                self.assertEqual(provision_mac.main(args), 1)
                runtimes.chmod(0o644)
                hardlink = runtimes.with_name("runtime-hardlink.json")
                hardlink.hardlink_to(runtimes)
                self.assertEqual(provision_mac.main(args), 1)
                hardlink.unlink()
                binary.chmod(0o722)
                self.assertEqual(provision_mac.main(args), 1)
                binary.chmod(0o700)
                bindir.chmod(0o777)
                self.assertEqual(provision_mac.main(args), 1)
                bindir.chmod(0o700)
                install_dir.chmod(0o777)
                self.assertEqual(provision_mac.main(args), 1)
                read_key.assert_not_called()
                adapter.assert_not_called()
            self.assertNotIn("fixture-discovery-token", err.getvalue())

    def test_mixed_installer_route_requires_bound_factory_and_invokes_preview(self):
        (self.source / 'update_journal.py').write_text('# fixture\n', encoding='utf-8')
        (self.source / 'update_journal.py').chmod(0o600)
        deployment = self.root / 'mixed-deployment'
        deployment.mkdir(mode=0o700)
        plan = update_journal.build_plan('mixed-installer', {
            'mac': {
                'domain': f'gui/{os.getuid()}',
                'components': {'managed_jobs': {
                    'previous': 'v1', 'desired': 'v2', 'integrity': 'a' * 64,
                }},
            },
            'linux': {
                'domain': 'linux/1',
                'components': {'linux_services': {
                    'previous': 'absent', 'desired': 'v1', 'integrity': 'b' * 64,
                }},
            },
        })
        update_journal.write_plan(deployment, plan)
        runtimes = self.root / 'mixed-runtimes.json'
        runtimes.write_text(json.dumps({
            'mac': {'home': str(self.home), 'stage': str(self.root / 'mac-stage')},
            'linux': {'kind': 'linux_services', 'home': str(self.root / 'linux-home'),
                      'stage': str(self.root / 'linux-stage'), 'placement': {}},
        }), encoding='utf-8')

        with self.assertRaisesRegex(
                provision_mac.ProvisionError,
                'installer requires an explicitly bound manager factory'):
            provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'preview')

        wrong = {'linux': update_journal.bind_manager_factory(
            plan, 'mac', lambda host: object())}
        with self.assertRaisesRegex(
                provision_mac.ProvisionError,
                'manager factory is bound to another host'):
            provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'preview',
                manager_factories=wrong)

        manager = object()
        seen = []
        factories = {'linux': lambda host: (seen.append(host), manager)[1]}
        with patch.object(update_journal, 'preview',
                          return_value={'status': 'preview', 'hosts': {}}) as preview:
            result = provision_mac.update_journal_command(
                self.source, deployment, runtimes, 'preview',
                manager_factories=factories)
        self.assertEqual(result['status'], 'preview')
        self.assertEqual(seen, ['linux'])
        call_deployment, call_hosts = preview.call_args.args
        self.assertEqual(call_deployment, deployment)
        self.assertIs(call_hosts['linux']['manager'], manager)
        self.assertNotIn('manager', call_hosts['mac'])

    def test_cli_ssh_binding_parsing_and_wrong_host_refusal(self):
        (self.source / 'update_journal.py').write_text('# fixture\n', encoding='utf-8')
        deployment = self.root / 'ssh-deployment'
        deployment.mkdir(mode=0o700)
        plan = update_journal.build_plan('ssh-installer', {'linux': {
            'domain': 'linux/1', 'components': {'linux_services': {
                'previous': 'absent', 'desired': 'v1', 'integrity': 'b' * 64}}}})
        update_journal.write_plan(deployment, plan)
        runtimes = self.root / 'ssh-runtimes.json'
        runtimes.write_text(json.dumps({'linux': {
            'kind': 'linux_services', 'home': str(self.home),
            'stage': str(self.root / 'stage'), 'placement': {'hosts': [
                {'id': 'forge', 'kind': 'remote', 'address': 'forge.example'}]}}}))
        known = self.root / 'known_hosts'
        known.write_text('fixture\n')
        binding = self.root / 'binding.json'
        spec = {'host': 'linux', 'placement_host': 'forge',
                'destination': 'deploy@forge.example', 'known_hosts': str(known),
                'remote_root': '/srv/stage', 'expected_hostname': 'forge'}
        binding.write_text(json.dumps(spec))
        calls = []

        class FakeRunner:
            def __init__(self, destination, *, port, known_hosts):
                self.destination, self.port, self.known_hosts = destination, port, known_hosts
            def call(self, operation, arguments, input_bytes=b''):
                calls.append(operation)
                return {'hostname': 'wrong-host'}

        def lifecycle(runtime):
            def observe(operation, **kwargs):
                ssh = runtime['ssh']
                return ssh_stage.observe_release(
                    runner=ssh['runner'], destination=ssh['destination'], port=22,
                    remote_root=ssh['remote_root'], expected_hostname=ssh['expected_hostname'],
                    files={}, release_revision='a' * 40)
            observe.ssh_runner = runtime['ssh']['runner']
            observe.ssh_destination = runtime['ssh']['destination']
            observe.effective_port = 22
            observe.expected_hostname = runtime['ssh']['expected_hostname']
            return observe

        fake_module = types.SimpleNamespace(make_lifecycle=lifecycle)
        def fake_bind(path, plan, journal):
            return original_bind(path, plan, journal, runner_factory=FakeRunner)
        original_bind = installer_ssh.bind
        args = ['--update-deployment', str(deployment), '--update-runtimes', str(runtimes),
                '--update-ssh-binding', str(binding)]
        def remote_preview(deployment, hosts):
            hosts['linux']['remote_lifecycle']('observe')
        with patch.dict('sys.modules', {'remote_linux_runtime': fake_module}), \
                patch.object(installer_ssh, 'bind', side_effect=fake_bind), \
                patch.object(update_journal, 'preview', return_value={'status': 'preview'}) as preview, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(provision_mac.main(args), 0)
            self.assertEqual(json.loads(output.getvalue())['status'], 'preview')
            remote = preview.call_args.args[1]['linux']
            self.assertEqual(remote['ssh']['destination'], spec['destination'])
            self.assertEqual(remote['ssh']['known_hosts'], str(known))
            self.assertIs(remote['remote_lifecycle'].ssh_runner, remote['ssh']['runner'])
        with patch.dict('sys.modules', {'remote_linux_runtime': fake_module}), \
                patch.object(installer_ssh, 'bind', side_effect=fake_bind), \
                patch.object(update_journal, 'preview', side_effect=remote_preview), \
                redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(provision_mac.main(args), 1)
            self.assertIn('refused or failed', errors.getvalue())
            self.assertEqual(calls, ['observe_release'])
            calls.clear()
            spec['destination'] = 'deploy@other.example'
            binding.write_text(json.dumps(spec))
            self.assertEqual(provision_mac.main(args), 1)
            self.assertEqual(calls, [])
            spec['destination'] = 'deploy@forge.example'
            spec['executable'] = '/tmp/evil'
            binding.write_text(json.dumps(spec))
            self.assertEqual(provision_mac.main(args), 1)
            self.assertEqual(calls, [])

    def test_release_cli_binds_distinct_transport_and_linux_placements(self):
        import socket
        import linux_services
        import upgrade_rollback
        from test_update_journal import (
            LocalHelperRunner, linux_placement, make_git_bundle_source, split_placement,
        )

        lifecycle = linux_placement()
        for name in ('storage', 'classification'):
            lifecycle['services'][name].update(ownership='unmanaged', adopt=True)
        for name in ('client', 'litellm'):
            lifecycle['services'][name]['endpoint'] = 'http://127.0.0.1:24412/v1'

        gateway, revision = make_git_bundle_source(self.root)
        stage_root = self.root / 'stage-root'
        stage_root.mkdir(mode=0o700)
        stage = stage_root / 'forge-stage'
        staged = linux_services.stage(
            lifecycle, self.home, stage, gateway=gateway,
            credential_check=lambda _: True, check_local=False)
        self.assertEqual(staged['status'], 'staged', staged['conflicts'])
        self.assertEqual(set(staged['staged_units']), {'opencode-stack-litellm.service'})
        update_journal.prepare_ssh_lifecycle(stage, gateway, revision)
        deployment = self.root / 'release'
        deployment.mkdir(mode=0o700)
        previous = 'a' * 40
        components = {'client': '1', 'gateway': '1', 'plugin': '1',
                      'configuration': '1', 'data': '1'}
        plan = upgrade_rollback.build_plan('ssh-split-placement', {'forge': {
            'domain': 'linux/1001',
            'components': {'linux_services': {
                'previous': 'absent', 'desired': revision, 'integrity':
                    update_journal.stage_integrity(stage, revision, ssh_lifecycle=True),
            }},
        }}, [{'revision': version, 'components': components} for version in (previous, revision)])
        upgrade_rollback.write_plan(deployment, plan)
        remote_home = '/home/disposable-forge'
        runtime_path = self.root / 'runtimes.json'
        runtime_path.write_text(json.dumps({'forge': {
            'kind': 'linux_services', 'home': remote_home, 'stage': str(stage),
            'placement': lifecycle, 'check_local': False,
        }}))
        runtime_path.chmod(0o600)
        known = self.root / 'known_hosts'
        known.write_text('unused in fixture')
        remote_stage = self.root / 'remote-stage'
        binding_path = self.root / 'binding.json'
        binding = {
            'host': 'forge', 'destination': 'deploy@forge.internal',
            'expected_hostname': socket.gethostname(), 'remote_root': str(remote_stage),
            'known_hosts': str(known), 'transport_placement': split_placement(),
            'transport_home': str(self.home),
        }

        helper = LocalHelperRunner()
        lifecycle_operations = []
        def call(runner, operation, arguments, input_bytes=b''):
            self.assertEqual(runner.destination, 'deploy@forge.internal')
            if operation != 'observe_installed':
                return helper.call(operation, arguments, input_bytes)
            self.assertEqual(arguments['home'], remote_home)
            self.assertEqual(arguments['plan'], lifecycle)
            if arguments.get('read_only_operation') == 'check_ports':
                lifecycle_operations.append('check_ports')
                return {'status': 'available', 'ports': [24412]}
            lifecycle_operations.append('observe')
            return {'linux': {
                'status': 'absent', 'blocked': False, 'conflict_codes': [],
                'active': False, 'healthy': False, 'managed': None, 'units': {},
            }, 'files': dict.fromkeys(arguments['file_paths'])}

        def invoke():
            binding_path.write_text(json.dumps(binding))
            binding_path.chmod(0o600)
            args = ['--update-release', '--update-deployment', str(deployment),
                    '--update-runtimes', str(runtime_path),
                    '--update-ssh-binding', str(binding_path)]
            out, err = io.StringIO(), io.StringIO()
            with patch.object(ssh_stage.SSHRunner, 'call', new=call), \
                    redirect_stdout(out), redirect_stderr(err):
                code = provision_mac.main(args)
            return code, out.getvalue(), err.getvalue()

        code, out, err = invoke()
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['status'], 'preview')
        self.assertEqual(helper.operations(), ['inspect'])
        self.assertEqual(lifecycle_operations, ['observe', 'observe', 'check_ports'])
        self.assertFalse(remote_stage.exists())
        self.assertFalse((deployment / update_journal.JOURNAL_NAME).exists())

        for invalid in (
                {'transport_home': remote_home},
                {'transport_home': str(self.root / '..')},
                {'transport_placement': lifecycle},
                {'destination': 'deploy@other.example'}):
            with self.subTest(invalid=invalid):
                previous_binding = binding.copy()
                binding.update(invalid)
                helper.calls.clear()
                lifecycle_operations.clear()
                self.assertEqual(invoke()[0], 1)
                self.assertEqual(helper.operations(), [])
                self.assertEqual(lifecycle_operations, [])
                binding = previous_binding

    def test_journal_runtime_retains_lifecycle(self):
        lifecycle = lambda *a, **k: None
        checked = update_journal._validate_runtimes(
            {'hosts': {'linux': {}}}, {'linux': {
                'kind': 'linux_services', 'home': str(self.home), 'stage': str(self.root / 'stage'),
                'placement': {}, 'manager': object(), 'remote_lifecycle': lifecycle}},
            require_stage=True)
        self.assertIs(checked['linux']['remote_lifecycle'], lifecycle)

    def test_missing_prerequisites_block_apply_without_activation(self):
        findings = ['ERROR: macOS is required by the documented installation.',
                    'ERROR: Missing git; install it before setup.']
        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=(findings, 1)):
            preview = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=False)
            applied = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=True,
                launchctl_factory=lambda: self.fail('must not activate'))
        self.assertEqual((preview['status'], preview['prerequisites']), ('ready', findings))
        self.assertEqual((applied['status'], applied['conflicts'], applied['steps']),
                         ('blocked', ['host prerequisites are incomplete'], {}))
        self.assertEqual(list(self.home.iterdir()), [])

    def test_credential_errors_block_apply_and_apply_requires_profile(self):
        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)):
            good = provision_mac.inspect_profile(self.profile, self.env)
            self.assertEqual((good['missing_credentials'], good['routing'],
                              good['credentials']),
                             ([], 'fixed', ['FIXTURE_PROVIDER_KEY', 'OPENCODE_GATEWAY_KEY']))
            bad_env = dict(self.env, OPENCODE_GATEWAY_KEY='change_me')
            bad_env.pop('FIXTURE_PROVIDER_KEY')
            bad = provision_mac.inspect_profile(self.profile, bad_env)
            self.assertEqual(bad['missing_credentials'],
                             ['FIXTURE_PROVIDER_KEY', 'OPENCODE_GATEWAY_KEY'])
            blocked = provision_mac.provision(
                self.home, self.source, self.profile, bad_env, apply=True,
                launchctl_factory=lambda: self.fail('must not activate'))
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                no_profile = provision_mac.main(
                    ['--home', str(self.home), '--gateway', str(self.source), '--apply'],
                    env=self.env)
        self.assertEqual((blocked['status'], blocked['missing_credentials']),
                         ('blocked', bad['missing_credentials']))
        self.assertEqual(list(self.home.iterdir()), [])
        self.assertEqual(no_profile, 1)
        self.assertIn('Apply requires --profile', err.getvalue())
        self.assertNotIn(str(self.root), out.getvalue() + err.getvalue())

    def test_apply_health_retry_drift_block_and_full_rollback(self):
        launchctl, sleeps = FakeLaunchctl(), []
        unrelated = self.home / '.zshrc'
        unrelated.write_text('export KEEP=1\n', encoding='utf-8')
        healthy = {'ok': False}

        def health(home, env):
            if not healthy['ok']:
                raise provision_mac.ProvisionError('Cannot verify the local gateway roster.')
            return 'local roster exposes auto and work; no inference was sent'

        owned_ports = [
            'WARN: Port 4412 (LiteLLM) cannot be bound; identify its owner before proceeding.',
            'WARN: Port 4414 (PostgreSQL) cannot be bound; identify its owner before proceeding.',
        ]
        with patch.object(provision_mac.setup_preflight, 'inspect',
                          side_effect=[([], 0), (owned_ports, 0)]), \
                patch.object(provision_mac, '_run_tool', new=self.local_tool()), \
                patch.object(provision_mac, '_activate', new=self.activate(launchctl)):
            failed = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=True,
                launchctl_factory=lambda: launchctl, health_check=health, sleep=sleeps.append)
            self.assertEqual((failed['status'], failed['steps']['activation'],
                              failed['steps']['service_inputs']),
                             ('failed', 'applied', 'applied'))
            self.assertIn('rerun apply', failed['error'])
            self.assertNotIn('health', failed['steps'])
            self.assertEqual(sum(sleeps), provision_mac.HEALTH_WAIT_LIMIT)
            self.assertLessEqual(max(sleeps), provision_mac.HEALTH_MAX_INTERVAL)
            self.assertTrue(launchctl.loaded_paths)

            healthy['ok'] = True
            provider = setup_service.profile_path(self.home)
            inode = provider.stat().st_ino
            retried = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=True,
                launchctl_factory=lambda: launchctl, health_check=health, sleep=sleeps.append)
            self.assertEqual((retried['status'], retried['steps']['stage'],
                              retried['steps']['launchagents'], retried['steps']['service_inputs'],
                              retried['steps']['migration']),
                             ('applied', 'verified existing', 'already managed',
                              'already applied', 'already applied'))
            self.assertEqual((retried['lifecycle'], provider.stat().st_ino),
                             ({'status': 'valid', 'active': True}, inode))
            self.assertEqual(retried['conflicts'], [])
            self.assertNotIn(SECRET, json.dumps(retried))
            self.assertNotIn(str(self.root), json.dumps(retried))

            installed = self.home / provision_mac.GATEWAY_REL
            installed_file = installed / 'setup_mac.py'
            installed_file.write_bytes(installed_file.read_bytes() + b'# drift\n')
            drifted = provision_mac.rollback(
                self.home, self.source, self.env, apply=False,
                launchctl_factory=lambda: launchctl)
            self.assertEqual((drifted['status'], drifted['source']),
                             ('blocked', 'preserved untracked gateway directory'))
            self.assertIn('installed gateway source ownership cannot be verified',
                          drifted['conflicts'])
            self.assertTrue(installed_file.exists())
            drifted_bytes = installed_file.read_bytes()
            self.assertEqual(drifted_bytes,
                             (self.source / 'setup_mac.py').read_bytes() + b'# drift\n')
            blocked_apply = provision_mac.rollback(
                self.home, self.source, self.env, apply=True,
                launchctl_factory=lambda: launchctl)
            self.assertEqual((blocked_apply['status'], blocked_apply['source']),
                             ('blocked', 'preserved untracked gateway directory'))
            self.assertEqual(installed_file.read_bytes(), drifted_bytes)
            self.assertTrue(launchctl.loaded_paths)
            installed_file.write_bytes((self.source / 'setup_mac.py').read_bytes())

            plan = provision_mac.rollback(
                self.home, self.source, self.env, apply=False,
                launchctl_factory=lambda: launchctl)
            self.assertEqual((plan['status'], plan['lifecycle'], plan['service_inputs'],
                              plan['migration'], plan['source'], plan['stage']),
                             ('planned', 'uninstall', 'rollback', 'rollback',
                              'remove copied source', 'remove'))
            self.assertTrue(provider.exists())
            rolled = provision_mac.rollback(
                self.home, self.source, self.env, apply=True,
                launchctl_factory=lambda: launchctl)
            self.assertEqual(rolled['status'], 'rolled-back')
            self.assertEqual(rolled['steps'], {
                'launchagents': 'uninstalled', 'service_inputs': 'rolled-back',
                'migration': 'rolled-back',
                'source': 'removed copied source; retained runtime',
                'stage': 'removed', 'ownership': 'removed'})
        self.assertEqual(launchctl.loaded_paths, set())
        for path in (self.home / provision_mac.STAGE_REL,
                     self.home / provision_mac.RECORD_REL, provider,
                     self.home / '.config/opencode/opencode.json'):
            self.assertFalse(path.exists())
        self.assertFalse((installed / 'setup_mac.py').exists())
        self.assertFalse((installed / provision_mac.SOURCE_MANIFEST).exists())
        self.assertEqual([path.name for path in installed.iterdir()], ['runtime'])
        self.assertTrue((installed / provision_mac.DCP_REL / 'package.json').is_file())
        self.assertEqual(unrelated.read_text(encoding='utf-8'), 'export KEEP=1\n')

    def test_apply_derives_runtime_plugins_and_instructions_without_touching_stage(self):
        limit = {'context': 256000, 'input': 256000, 'output': 32000}
        profile = self.root / 'lead-providers.json'
        profile.write_text(json.dumps({
            'profiles': [
                {'id': 'lead', 'connected': True, 'operator': 'local operator',
                 'account': 'fixture lead', 'endpoint': 'http://127.0.0.1:12345/v1',
                 'api_key_env': 'FIXTURE_LEAD_KEY', 'paid': False},
                {'id': 'adviser', 'connected': True, 'operator': 'local operator',
                 'account': 'fixture adviser', 'endpoint': 'http://127.0.0.1:12346/v1',
                 'api_key_env': 'FIXTURE_ADVISER_KEY', 'paid': False},
            ],
            'routes': [
                {'alias': 'sol', 'profile': 'lead', 'model': 'openai/gpt-6.2-sol',
                 'effort': 'medium', 'capabilities': {
                     'image': False, 'tools': True, 'reasoning': 'effort',
                     'efforts': ['low', 'medium', 'high'], 'limit': dict(limit)}},
                {'alias': 'astra', 'profile': 'adviser', 'model': 'openai/gpt-6.3-astra',
                 'effort': 'high', 'capabilities': {
                     'image': False, 'tools': True, 'reasoning': 'effort',
                     'efforts': ['low', 'high'], 'limit': dict(limit)}},
            ],
            'lead_policy': {'scoped_models': ['auto', 'work', 'sol', 'astra'],
                            'lead': 'sol', 'adviser': 'astra'},
        }), encoding='utf-8')
        profile.chmod(0o600)
        self.profile = profile
        self.env.update({'FIXTURE_LEAD_KEY': 'lead-fixture-key',
                         'FIXTURE_ADVISER_KEY': 'adviser-fixture-key'})
        launchctl = FakeLaunchctl()
        local = self.local_tool()
        seen_profiles = []

        def recording(gateway, script, args, home, env, label, timeout=120):
            argv = [str(arg) for arg in args]
            if Path(script).name == 'migrate_profile.py' and '--profile' in argv:
                temporary = Path(argv[argv.index('--profile') + 1])
                seen_profiles.append((
                    temporary,
                    temporary.stat().st_mode & 0o777,
                    temporary.parent.stat().st_mode & 0o777,
                ))
            return local(gateway, script, args, home, env, label, timeout)

        def apply():
            return provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=True,
                launchctl_factory=lambda: launchctl,
                health_check=lambda home, env: 'local roster verified without inference',
                sleep=lambda interval: None)

        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)), \
                patch.object(provision_mac, '_run_tool', new=recording), \
                patch.object(provision_mac, '_activate', new=self.activate(launchctl)):
            applied = apply()
            self.assertEqual(applied['status'], 'applied', applied.get('error'))
            installed = self.home / provision_mac.GATEWAY_REL
            stage = self.home / provision_mac.STAGE_REL
            stage_bytes = (stage / 'opencode.json').read_bytes()
            staged = json.loads(stage_bytes)
            client_path = self.home / provision_mac.CLIENT_REL
            client = json.loads(client_path.read_text(encoding='utf-8'))
            self.assertEqual([entry['package'] for entry in client['plugins']], [
                str(installed / provision_mac.DCP_REL),
                str(installed / 'opencode/plugins/local-routing'),
                str(installed / 'opencode/plugins/engram-memory'),
                str(installed / 'opencode/plugins/engram-decision-review'),
                str(installed / 'opencode/plugins/local-skill-router'),
                str(installed / 'opencode/plugins/tracker-reconciliation'),
            ])
            self.assertEqual(client['plugins'][1]['options'], {
                'routingSignals': True,
                'leadModel': 'local-gateway/sol',
                'adviserModel': 'local-gateway/astra',
            })
            self.assertEqual(client['instructions'], [
                str(installed / 'opencode/sprint-instructions.md'),
                str(installed / 'opencode/plugins/engram-memory/instructions.md'),
            ])
            self.assertEqual(client.get('permissions'), staged.get('permissions'))
            self.assertEqual(client.get('mcp'), staged.get('mcp'))
            self.assertEqual(staged['plugins'][0]['package'], './plugins/local-routing')
            self.assertEqual((stage / 'opencode.json').read_bytes(), stage_bytes)
            first_bytes = client_path.read_bytes()

            resumed = apply()
            self.assertEqual(resumed['status'], 'applied', resumed.get('error'))
            self.assertEqual(resumed['steps']['migration'], 'already applied')
            self.assertEqual(client_path.read_bytes(), first_bytes)
            self.assertEqual((stage / 'opencode.json').read_bytes(), stage_bytes)
            self.assertEqual(len(seen_profiles), 2)
            for temporary, file_mode, directory_mode in seen_profiles:
                self.assertEqual((file_mode, directory_mode), (0o600, 0o700))
                self.assertNotIn(stage, temporary.parents)
                self.assertFalse(temporary.exists())
                self.assertFalse(temporary.parent.exists())

    def test_managed_profile_legacy_jobs_stay_idle_and_roll_back(self):
        labels = (
            'local.opencodestack.litellm',
            'local.opencodestack.broker',
            'local.opencodestack.laya',
        )
        for label in labels:
            template = self.source / (label + '.plist')
            template.write_bytes(plistlib.dumps({
                'Label': label,
                'ProgramArguments': [
                    '/bin/sh', '__OPENCODE_STACK_GATEWAY__/run-service.sh',
                    label.rsplit('.', 1)[1],
                ],
                'KeepAlive': True,
                'RunAtLoad': True,
            }))
            template.chmod(0o600)
        launchctl = FakeLaunchctl()
        self.apply_healthy(launchctl)
        agents = self.home / 'Library/LaunchAgents'
        stage_agents = self.home / provision_mac.STAGE_REL / 'LaunchAgents'
        expected = {label + '.plist' for label in labels}
        self.assertEqual({path.name for path in stage_agents.iterdir()}, expected)
        self.assertEqual(
            {path.name for path in agents.iterdir() if path.name.endswith('.plist')},
            expected,
        )
        self.assertTrue((agents / service_lifecycle.STATE).is_file())
        for label in labels:
            staged = plistlib.loads((stage_agents / (label + '.plist')).read_bytes())
            live = plistlib.loads((agents / (label + '.plist')).read_bytes())
            self.assertEqual(staged, live)
            if label == 'local.opencodestack.litellm':
                self.assertEqual(
                    staged['ProgramArguments'],
                    [str(setup_service.wrapper_path(self.home))],
                )
                self.assertIs(staged['KeepAlive'], True)
                self.assertIs(staged['RunAtLoad'], True)
            else:
                self.assertEqual(staged['ProgramArguments'][2], label.rsplit('.', 1)[1])
                self.assertIs(staged['KeepAlive'], False)
                self.assertIs(staged['RunAtLoad'], False)
        with patch.object(provision_mac, '_run_tool', new=self.local_tool()):
            rolled = provision_mac.rollback(
                self.home, self.source, self.env, apply=True,
                launchctl_factory=lambda: launchctl)
        self.assertEqual(rolled['status'], 'rolled-back', rolled.get('error'))
        self.assertEqual(launchctl.loaded_paths, set())
        self.assertFalse(any((agents / (label + '.plist')).exists() for label in labels))

    def test_health_retry_covers_cold_start_and_exhausts_without_unbounded_wait(self):
        sleeps, attempts = [], []

        def cold(home, env):
            attempts.append(1)
            if len(attempts) <= 12:
                raise provision_mac.ProvisionError(
                    'Cannot verify the local gateway roster.')
            return 'local roster verified without inference'

        result = provision_mac._health_with_retry(
            self.home, self.env, cold, sleeps.append)
        self.assertEqual(result, 'local roster verified without inference')
        self.assertEqual((len(attempts), len(sleeps)), (13, 12))
        self.assertGreater(sum(sleeps), 4.5)
        self.assertLess(sum(sleeps), provision_mac.HEALTH_WAIT_LIMIT)
        self.assertLessEqual(max(sleeps), provision_mac.HEALTH_MAX_INTERVAL)

        sleeps, attempts = [], []

        def never(home, env):
            attempts.append(1)
            raise OSError('private detail that must not leak')

        with self.assertRaises(provision_mac.ProvisionError) as raised:
            provision_mac._health_with_retry(
                self.home, self.env, never, sleeps.append)
        self.assertEqual(
            str(raised.exception),
            'Cannot verify the local gateway roster. Check the activated service and scoped keys.')
        self.assertEqual(sum(sleeps), provision_mac.HEALTH_WAIT_LIMIT)
        self.assertEqual(len(attempts), len(sleeps) + 1)
        self.assertLessEqual(max(sleeps), provision_mac.HEALTH_MAX_INTERVAL)

    def test_rollback_retains_runtime_and_unrelated_entries(self):
        launchctl = FakeLaunchctl()
        self.apply_healthy(launchctl)
        installed = self.home / provision_mac.GATEWAY_REL
        runtime_file = installed / 'runtime' / 'state' / 'checkpoint.bin'
        runtime_file.parent.mkdir(parents=True, mode=0o700)
        runtime_file.write_bytes(b'retained-runtime-state')
        unrelated_dir = installed / 'custom-notes'
        unrelated_dir.mkdir(mode=0o700)
        unrelated_file = unrelated_dir / 'keep.txt'
        unrelated_file.write_text('keep unrelated entry\n', encoding='utf-8')
        empty_unrelated = installed / 'empty-unrelated'
        empty_unrelated.mkdir(mode=0o700)
        home_file = self.home / '.zshrc'
        home_file.write_text('export KEEP=1\n', encoding='utf-8')

        plan = provision_mac.rollback(
            self.home, self.source, self.env, apply=False,
            launchctl_factory=lambda: launchctl)
        self.assertEqual((plan['status'], plan['source']),
                         ('planned', 'remove copied source'))
        with patch.object(provision_mac, '_run_tool', new=self.local_tool()):
            rolled = provision_mac.rollback(
                self.home, self.source, self.env, apply=True,
                launchctl_factory=lambda: launchctl)
        self.assertEqual(rolled['status'], 'rolled-back', rolled.get('error'))
        self.assertEqual(rolled['steps']['source'],
                         'removed copied source; retained other files')
        self.assertFalse((installed / 'setup_mac.py').exists())
        self.assertFalse((installed / provision_mac.SOURCE_MANIFEST).exists())
        self.assertEqual(runtime_file.read_bytes(), b'retained-runtime-state')
        self.assertEqual(unrelated_file.read_text(encoding='utf-8'),
                         'keep unrelated entry\n')
        self.assertTrue(empty_unrelated.is_dir())
        self.assertEqual(home_file.read_text(encoding='utf-8'), 'export KEEP=1\n')
        self.assertFalse((self.home / provision_mac.STAGE_REL).exists())
        self.assertFalse((self.home / provision_mac.RECORD_REL).exists())
        self.assertEqual(launchctl.loaded_paths, set())

    def enable_gsd_source(self):
        path = self.source / 'gsd_install.py'
        path.write_text('# fixture GSD Core installer\n', encoding='utf-8')
        path.chmod(0o600)
        return path

    def gsd_apply(self, launchctl, applied_env=None, *, gsd_core=True):
        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)), \
                patch.object(provision_mac, '_run_tool', new=self.local_tool()), \
                patch.object(provision_mac, '_activate', new=self.activate(launchctl)):
            return provision_mac.provision(
                self.home, self.source, self.profile, applied_env or self.env, apply=True,
                launchctl_factory=lambda: launchctl,
                health_check=lambda home, env: 'local roster verified without inference',
                sleep=lambda interval: None, gsd_core=gsd_core)

    def test_gsd_core_opt_in_preview_apply_repair_and_repeat(self):
        third_party = self.home / '.config/opencode/skills/third-party/SKILL.md'
        third_party.parent.mkdir(parents=True, mode=0o700)
        (self.home / '.config').chmod(0o700)
        (self.home / '.config/opencode').chmod(0o700)
        third_party.write_text('# third party skill\n', encoding='utf-8')
        third_party.chmod(0o600)
        data = make_tar()
        integrity = integrity_for(data)
        target = self.home / provision_mac.GSD_CORE_REL
        gsd_source = self.enable_gsd_source()
        source_before = gsd_source.read_bytes()

        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)), \
                patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity), \
                patch.object(provision_mac.gsd_install, 'fetch_tarball',
                             return_value=data) as fetch:
            default_preview = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=False)
            self.assertEqual(default_preview['status'], 'ready')
            self.assertNotIn('gsd_core', default_preview)
            self.assertNotIn('gsd_core', default_preview['steps'])
            self.assertFalse(target.exists())
            fetch.assert_not_called()

            preview = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=False, gsd_core=True)
            self.assertEqual(preview['status'], 'ready')
            self.assertEqual(preview['gsd_core']['status'], 'absent')
            self.assertTrue(preview['gsd_core']['repair_needed'])
            self.assertTrue(preview['gsd_core']['repairable'])
            self.assertIn('gsd_core', preview['steps'])
            self.assertFalse(target.exists())
            self.assertFalse(gsd_install.state_path(target).exists())
            self.assertFalse((self.home / '.config/rex').exists())
            fetch.assert_not_called()

        launchctl = FakeLaunchctl()
        with patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity), \
                patch.object(provision_mac.gsd_install, 'fetch_tarball',
                             return_value=data) as fetch:
            applied = self.gsd_apply(launchctl)
        self.assertEqual(applied['status'], 'applied', applied.get('error'))
        self.assertEqual(applied['steps']['gsd_core'], 'installed')
        self.assertEqual(applied['gsd_core']['status'], 'current')
        self.assertTrue(applied['gsd_core']['changed'])
        self.assertTrue((target / 'package.json').is_file())
        self.assertTrue(gsd_install.state_path(target).is_file())
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(third_party.read_text(encoding='utf-8'), '# third party skill\n')
        self.assertEqual(gsd_source.read_bytes(), source_before)
        client = json.loads(
            (self.home / provision_mac.CLIENT_REL).read_text(encoding='utf-8'))
        self.assertNotIn(str(target), json.dumps(client))

        with patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity), \
                patch.object(provision_mac.gsd_install, 'fetch_tarball',
                             return_value=data) as fetch:
            repeated = self.gsd_apply(launchctl)
        self.assertEqual(repeated['status'], 'applied', repeated.get('error'))
        self.assertEqual(repeated['steps']['gsd_core'], 'already installed')
        self.assertEqual(repeated['gsd_core']['status'], 'current')
        self.assertFalse(repeated['gsd_core']['changed'])
        fetch.assert_not_called()
        self.assertEqual(third_party.read_text(encoding='utf-8'), '# third party skill\n')

        newer = make_tar(version='1.26.1')
        gsd_install.install(
            target, newer, version='1.26.1', integrity=integrity_for(newer))
        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)), \
                patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity):
            incompatible = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=False, gsd_core=True)
        self.assertEqual(incompatible['gsd_core']['status'], 'incompatible')
        self.assertTrue(incompatible['gsd_core']['repair_needed'])
        self.assertTrue(incompatible['gsd_core']['repairable'])
        self.assertEqual(incompatible['gsd_core']['version'], '1.26.1')
        with patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity), \
                patch.object(provision_mac.gsd_install, 'fetch_tarball',
                             return_value=data):
            repaired = self.gsd_apply(launchctl)
        self.assertEqual(repaired['status'], 'applied', repaired.get('error'))
        self.assertEqual(repaired['steps']['gsd_core'], 'repaired')
        self.assertEqual(repaired['gsd_core']['status'], 'current')
        self.assertEqual(repaired['gsd_core']['version'], '1.26.0')

        shutil.rmtree(target)
        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)), \
                patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity):
            missing = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=False, gsd_core=True)
        self.assertEqual(missing['gsd_core']['status'], 'missing')
        self.assertTrue(missing['gsd_core']['repair_needed'])
        self.assertTrue(missing['gsd_core']['repairable'])
        self.assertFalse(target.exists())
        with patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity), \
                patch.object(provision_mac.gsd_install, 'fetch_tarball',
                             return_value=data):
            restored = self.gsd_apply(launchctl)
        self.assertEqual(restored['status'], 'applied', restored.get('error'))
        self.assertEqual(restored['steps']['gsd_core'], 'repaired')
        self.assertEqual(restored['gsd_core']['status'], 'current')
        self.assertTrue((target / 'commands/plan.md').is_file())
        self.assertEqual(third_party.read_text(encoding='utf-8'), '# third party skill\n')

    def test_gsd_core_opt_in_rollback_blocks_drift_and_uninstalls_verified_payload(self):
        data = make_tar()
        integrity = integrity_for(data)
        target = self.home / provision_mac.GSD_CORE_REL
        self.enable_gsd_source()
        third_party = self.home / '.config/opencode/skills/third-party/SKILL.md'
        third_party.parent.mkdir(parents=True, mode=0o700)
        (self.home / '.config').chmod(0o700)
        (self.home / '.config/opencode').chmod(0o700)
        third_party.write_text('# third party skill\n', encoding='utf-8')
        third_party.chmod(0o600)
        launchctl = FakeLaunchctl()
        with patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity), \
                patch.object(provision_mac.gsd_install, 'fetch_tarball', return_value=data):
            applied = self.gsd_apply(launchctl)
        self.assertEqual(applied['status'], 'applied', applied.get('error'))
        self.assertTrue((target / 'commands/plan.md').is_file())

        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)), \
                patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity):
            default_plan = provision_mac.rollback(
                self.home, self.source, self.env, apply=False,
                launchctl_factory=lambda: launchctl)
            self.assertNotIn('gsd_core', default_plan)
            planned_path = target / 'commands/plan.md'
            original = planned_path.read_bytes()
            planned_path.write_text('# local drift\n', encoding='utf-8')
            blocked = provision_mac.rollback(
                self.home, self.source, self.env, apply=False,
                launchctl_factory=lambda: launchctl, gsd_core=True)
        self.assertEqual(blocked['status'], 'blocked')
        self.assertEqual(blocked['gsd_core'], 'inspect')
        self.assertTrue(any('GSD Core' in item for item in blocked['conflicts']))
        self.assertEqual(planned_path.read_text(encoding='utf-8'), '# local drift\n')
        planned_path.write_bytes(original)

        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)), \
                patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity):
            plan = provision_mac.rollback(
                self.home, self.source, self.env, apply=False,
                launchctl_factory=lambda: launchctl, gsd_core=True)
        self.assertEqual(plan['status'], 'planned')
        self.assertEqual(plan['gsd_core'], 'uninstall')
        self.assertTrue(target.is_dir())
        with patch.object(provision_mac, '_run_tool', new=self.local_tool()), \
                patch.object(provision_mac.gsd_install, 'INTEGRITY', integrity):
            rolled = provision_mac.rollback(
                self.home, self.source, self.env, apply=True,
                launchctl_factory=lambda: launchctl, gsd_core=True)
        self.assertEqual(rolled['status'], 'rolled-back', rolled.get('error'))
        self.assertEqual(rolled['steps']['gsd_core'], 'uninstalled')
        self.assertFalse(target.exists())
        self.assertFalse(gsd_install.state_path(target).exists())
        self.assertFalse(gsd_install.backup_path(target).exists())
        self.assertTrue(third_party.is_file())
        self.assertEqual(third_party.read_text(encoding='utf-8'), '# third party skill\n')

    def test_gsd_core_opt_in_missing_source_blocks_only_when_requested(self):
        with patch.object(provision_mac.setup_preflight, 'inspect', return_value=([], 0)):
            default_preview = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=False)
            self.assertEqual(default_preview['status'], 'ready')
            self.assertNotIn('gsd_core', default_preview)
            blocked = provision_mac.provision(
                self.home, self.source, self.profile, self.env, apply=False, gsd_core=True)
            self.assertEqual(blocked['status'], 'blocked')
            self.assertIn('GSD Core installer is missing from the gateway source',
                          blocked['conflicts'])
            self.assertEqual(list(self.home.iterdir()), [])
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                code = provision_mac.main(
                    ['--home', str(self.home), '--gateway', str(self.source),
                     '--profile', str(self.profile), '--gsd-core'],
                    env=self.env)
        self.assertEqual(code, 1)
        self.assertIn('GSD Core installer is missing', out.getvalue() + err.getvalue())
        self.assertEqual(list(self.home.iterdir()), [])

    def test_rollback_preserves_untracked_gateway_without_executing_it(self):
        launchctl = FakeLaunchctl()
        self.apply_healthy(launchctl)
        installed = self.home / provision_mac.GATEWAY_REL
        (installed / provision_mac.SOURCE_MANIFEST).unlink()
        sentinel = installed / 'untracked-marker.txt'
        sentinel.write_text('preserve untracked directory\n', encoding='utf-8')
        local = self.local_tool()
        calls = []

        def recording(gateway, script, args, home, env, label, timeout=120):
            calls.append((Path(gateway), Path(script).name))
            return local(gateway, script, args, home, env, label, timeout)

        plan = provision_mac.rollback(
            self.home, self.source, self.env, apply=False,
            launchctl_factory=lambda: launchctl)
        self.assertEqual((plan['status'], plan['source']),
                         ('planned', 'preserved untracked gateway directory'))
        with patch.object(provision_mac, '_run_tool', new=recording):
            rolled = provision_mac.rollback(
                self.home, self.source, self.env, apply=True,
                launchctl_factory=lambda: launchctl)
        self.assertEqual(rolled['status'], 'rolled-back', rolled.get('error'))
        self.assertEqual(rolled['steps']['source'],
                         'preserved untracked gateway directory')
        self.assertTrue(calls)
        self.assertTrue(all(gateway == self.source for gateway, _ in calls))
        self.assertEqual(sentinel.read_text(encoding='utf-8'),
                         'preserve untracked directory\n')
        self.assertFalse((self.home / provision_mac.STAGE_REL).exists())
        self.assertFalse((self.home / provision_mac.RECORD_REL).exists())
        self.assertEqual(launchctl.loaded_paths, set())


if __name__ == '__main__':
    unittest.main()
