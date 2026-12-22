"""Plan or apply an opt-in migration of existing local gateway configurations."""
import copy
import hashlib
import json
import os
from pathlib import Path
import plistlib
import stat
import sys
import tempfile
from xml.parsers.expat import ExpatError

if __name__ == '__main__':
    sys.dont_write_bytecode = True

import yaml

try:
    from .provider_profiles import configure_auto
except ImportError:
    from provider_profiles import configure_auto


def plan(config, clients, allowed, tiers, classifier_row, default, replace_static=None,
         *, preserve_selection=False, consolidate_dynamic=False):
    if not isinstance(consolidate_dynamic, bool):
        raise ValueError('consolidate_dynamic must be a boolean')
    config, clients = copy.deepcopy(config), copy.deepcopy(clients)
    rows = config['model_list']
    allowed = set(allowed)
    targets = {target for values in tiers.values() for target in values} | {default}
    if not targets <= allowed or not targets or allowed & {'auto', 'work', '*'}:
        raise ValueError('routing targets must be explicitly authorized')
    names = {row['model_name'] for row in rows}
    if not allowed <= names:
        raise ValueError('authorized alias missing from configuration')
    if not targets <= names:
        raise ValueError('authorized target missing from configuration')
    # Every reachable fallback can incur a request, regardless of fallback type.
    settings = config.get('router_settings', {})
    graph = {}
    for key in ('fallbacks', 'context_window_fallbacks', 'content_policy_fallbacks'):
        for mapping in settings.get(key, []) or []:
            for source, destinations in mapping.items():
                if source in ('auto', 'work') and key != 'fallbacks':
                    raise ValueError('unexpected dynamic alias fallback collision')
                if source == '*':
                    raise ValueError('wildcard fallback cannot be authorized')
                graph.setdefault(source, []).extend(destinations)
    redirects = settings.get('model_group_alias', {})
    if {'work', 'auto'} & redirects.keys():
        raise ValueError('existing alias redirect collision')
    pending, visited = list(targets), set()
    while pending:
        source = pending.pop()
        if source in visited:
            continue
        if source in redirects:
            raise ValueError('routing or fallback target is redirected')
        visited.add(source)
        for destination in graph.get(source, []):
            if not isinstance(destination, str) or destination not in allowed:
                raise ValueError('fallback target is not authorized')
            pending.append(destination)
    if any(r.get('model_info', {}).get('blocked') for r in rows if r['model_name'] in visited):
        raise ValueError('blocked routing or fallback target')
    if replace_static in ('work', 'auto'):
        raise ValueError('replacement reference must be a concrete model')
    reference = [r for r in rows if r['model_name'] == replace_static] if replace_static else []
    collisions = [r for r in rows if r['model_name'] in ('auto', 'work')]
    classifier = classifier_row['model_name']
    if consolidate_dynamic:
        # Only collapse an exact pair produced by the previous generator. Never
        # discard custom policy, scoped access, or an unrelated user alias.
        if (replace_static is not None or len(collisions) != 2
                or {r['model_name'] for r in collisions} != {'work', 'auto'}
                or {'auto', 'work'} & graph.keys()):
            raise ValueError('expected two generated dynamic routes without alias fallbacks')
        existing = [r for r in rows if r['model_name'] == classifier]
        if len(existing) != 1:
            raise ValueError('missing or ambiguous existing classifier')
        original_classifier = existing[0]
        rows[rows.index(original_classifier)] = copy.deepcopy(classifier_row)
    elif collisions and (len(reference) != 1 or any(
            r['litellm_params'] != reference[0]['litellm_params'] for r in collisions)):
        raise ValueError('auto or work collision does not match replacement backend')
    rows[:] = [r for r in rows if r['model_name'] not in ('auto', 'work')]
    if classifier in ('auto', 'work') or classifier in allowed:
        raise ValueError('classifier alias collision')
    if not consolidate_dynamic:
        if classifier in names:
            raise ValueError('classifier alias collision')
        rows.append(copy.deepcopy(classifier_row))
    fallbacks = config.setdefault('router_settings', {}).setdefault('fallbacks', [])
    fallbacks[:] = [{name: values for name, values in entry.items() if name not in ('auto', 'work')}
                    for entry in fallbacks if set(entry) - {'auto', 'work'}]
    configure_auto(config, tiers, classifier, default)
    if consolidate_dynamic:
        auto = next(r for r in rows if r['model_name'] == 'auto')
        generated_classifier = next(r for r in rows if r['model_name'] == classifier)
        # Compare serialized values so booleans cannot pass as integer limits.
        def matches(left, right):
            return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)

        if (not matches(original_classifier, generated_classifier)
                or any(not matches(r, {**auto, 'model_name': r['model_name']}) for r in collisions)):
            raise ValueError('existing dynamic policy differs from the specified generated policy')
    for client in clients:
        provider = client['providers']['local-gateway']
        models = provider['models']
        source = models.get('work', models.get(default))
        if source is None:
            raise ValueError('client lacks work or authorized default model')
        for alias in ('auto', 'work'):
            if alias in models and not any(r['model_name'] == alias for r in collisions):
                raise ValueError('client alias collision without matching gateway route')
            if alias not in models:
                models[alias] = {**copy.deepcopy(source), 'name': alias.title()}
        if not preserve_selection and client.get('model') == 'local-gateway/work':
            client['model'] = 'local-gateway/auto'
    return config, clients


class DriftError(ValueError):
    """Fixed diagnostics safe to print for an audited migration."""


def read_file(path, *, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (private and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise DriftError('Refusing a non-regular, linked, or non-private migration artifact.')
        return f.read()


def create_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except Exception:
        path.unlink()
        raise


def replace_file(path, data):
    mode = stat.S_IMODE(path.stat().st_mode) & 0o777
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '.')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def require_current(expected):
    if any(read_file(path) != data for path, data in expected.items()):
        raise DriftError('Migration files changed; refusing to overwrite drift.')


def replace_files(before, after):
    require_current(before)
    written = []
    try:
        for path, data in after.items():
            require_current({path: before[path]})
            replace_file(path, data)
            written.append(path)
        require_current(after)
    except Exception:
        for path in reversed(written):
            # Do not undo edits made by another process after our replacement.
            if read_file(path) == after[path]:
                replace_file(path, before[path])
        raise


def backup_path(path):
    return path.with_name(path.name + '.bak')


def apply_files(outputs, *, before=None):
    """Write all files with exclusive backups, restoring originals on failure."""
    after = {path: data.encode() if isinstance(data, str) else data for path, data in outputs}
    if before is None:
        before = {path: read_file(path) for path in after}
    created = []
    try:
        require_current(before)
        for path, data in before.items():
            backup = backup_path(path)
            create_private(backup, data)
            created.append(backup)
    except Exception:
        for backup in created:
            backup.unlink()
        raise
    replace_files(before, after)


def render(paths, config, clients):
    contents = [yaml.safe_dump(config, sort_keys=False).encode()]
    contents.extend((json.dumps(client, indent=2) + '\n').encode() for client in clients)
    return dict(zip(paths, contents))


def fingerprint(data):
    return hashlib.sha256(data).hexdigest()


def fingerprints(files):
    # Bind the reviewed bytes to their locations without recording paths or file contents.
    return [[fingerprint(os.fsencode(path.absolute())), fingerprint(data)]
            for path, data in files.items()]


def audited(args):
    from audit_auto import (ALIASES, UniquePlist, UniqueYAML, check_client, check_launchd,
                            check_routes, model_ids, same_policy, unique_object)

    paths = [args.config, *args.clients]
    active = args.clients[0]
    sources = [args.plist, args.spec, args.before_roster]
    if args.launcher is not None:
        sources.append(args.launcher)
    distinct = [*paths, *sources, args.evidence, *(backup_path(path) for path in paths)]
    if args.roster is not None:
        distinct.append(args.roster)
    if len(set(path.resolve() for path in distinct)) != len(distinct):
        raise DriftError('Migration artifacts must use distinct paths.')

    def parse_json(data):
        return json.loads(data, object_pairs_hook=unique_object)

    inputs = {path: read_file(path, private=path == args.launcher) for path in sources}
    using_backups = args.verify or args.rollback
    originals = {path: backup_path(path) if using_backups else path for path in paths}
    before = {path: read_file(original, private=using_backups) for path, original in originals.items()}
    record = {'version': 1, 'inputs': fingerprints(inputs), 'before': fingerprints(before)}
    reviewed = None
    if args.apply or using_backups:
        reviewed = parse_json(read_file(args.evidence, private=True))
        if not isinstance(reviewed, dict) or any(reviewed.get(k) != v for k, v in record.items()):
            raise DriftError('Migration inputs or backups changed since preview; refusing drift.')

    config = yaml.load(before[args.config], Loader=UniqueYAML)
    clients = [parse_json(before[path]) for path in args.clients]
    spec = parse_json(inputs[args.spec])
    planned, updated = plan(config, clients, **spec, preserve_selection=True)
    after = render(paths, planned, updated)
    port = check_launchd(plistlib.loads(inputs[args.plist], dict_type=UniquePlist), active, args.config)
    grants = model_ids(parse_json(inputs[args.before_roster]))
    check_routes(planned)
    for field in ('general_settings', 'litellm_settings'):
        existing = config.get(field, {})
        generated = planned.get(field, {})
        if any(key not in generated or not same_policy(value, generated[key])
               for key, value in existing.items()):
            raise DriftError('Migration would change existing gateway settings outside routing.')
    policy = {row['model_name']: row.get('model_info', {}).get('access_groups', [])
              for row in planned['model_list'] if row['model_name'] in ALIASES}
    for row in config['model_list']:
        if row['model_name'] in ALIASES:
            info = row.get('model_info', {})
            groups = info.get('access_groups', [])
            if (info.get('blocked') or not isinstance(groups, list)
                    or (groups and set(groups) != set(policy['auto']))):
                raise DriftError('Migration would change existing alias access restrictions.')
    for old, client in zip(clients, updated):
        selection = old.get('model')
        if isinstance(selection, str) and selection.startswith('local-gateway/'):
            model = selection.split('/', 1)[1]
            if model not in grants or model not in old['providers']['local-gateway']['models']:
                raise DriftError('Original gateway selection is missing from the profile or scoped roster.')
        check_client(client, port, grants | ALIASES)
    record['after'] = fingerprints(after)
    if reviewed is not None:
        if reviewed != record:
            raise DriftError('Migration output changed since preview; refusing drift.')
        require_current({**inputs, **{originals[path]: data for path, data in before.items()}})
    else:
        if any(os.path.lexists(backup_path(path)) for path in paths):
            raise DriftError('Migration backup already exists; refusing a new preview.')
        require_current({**inputs, **before})
        create_private(args.evidence, (json.dumps(record, indent=2) + '\n').encode())
        print('Preview passed: projected scoped routes and retained selections; evidence recorded, configs unchanged.')
        return

    if args.apply:
        apply_files(after.items(), before=before)
        print('Applied reviewed migration; private .bak files contain originals. Restart services separately.')
    elif args.rollback:
        replace_files(after, before)
        print('Rollback verified: original config and client bytes restored. Restart services separately.')
    else:
        require_current(after)
        observed = model_ids(parse_json(read_file(args.roster)))
        if not ALIASES <= observed or observed - ALIASES != grants - ALIASES:
            raise DriftError('Scoped roster is missing auto/work or concrete grants changed.')
        for client in updated:
            check_client(client, port, observed)
        print('Audit passed: reviewed files, retained selections, scoped grants, and shared auto/work routing.')
        print('Live session continuity, actual routing, and accounting are not verified by this audit.')


def main(argv=None):
    from audit_auto import AuditError, Parser, UniqueYAML, unique_object

    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument('config', type=Path)
    parser.add_argument('spec', type=Path, help='JSON routing specification')
    parser.add_argument('clients', type=Path, nargs='+', help='OpenCode profiles, active profile first')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--apply', action='store_true', help='apply a reviewed preview with private backups')
    action.add_argument('--verify', action='store_true', help='audit applied files and observed scoped roster')
    action.add_argument('--rollback', action='store_true', help='restore verified originals, refusing drift')
    parser.add_argument('--evidence', type=Path, help='private preview fingerprint record')
    parser.add_argument('--plist', type=Path, help='active launchd job plist')
    parser.add_argument('--before-roster', type=Path, help='saved original scoped /v1/models response')
    parser.add_argument('--roster', type=Path, help='saved post-migration scoped /v1/models response for verify')
    parser.add_argument('--launcher', type=Path, help='optional private launcher file to fingerprint, never execute')
    args = parser.parse_args(argv)
    if bool(args.roster) != args.verify or (
        any((args.apply, args.verify, args.rollback, args.plist, args.before_roster, args.launcher, args.evidence))
        and not all((args.evidence, args.plist, args.before_roster))
    ):
        parser.error('Incomplete audit arguments')
    try:
        if args.evidence:
            audited(args)
        else:
            config = yaml.load(read_file(args.config), Loader=UniqueYAML)
            clients = [json.loads(read_file(path), object_pairs_hook=unique_object) for path in args.clients]
            spec = json.loads(read_file(args.spec), object_pairs_hook=unique_object)
            plan(config, clients, **spec, preserve_selection=True)
            print(f'Dry run: validated {len(clients)} client(s); no files written. Use an audited preview before applying.')
    except (AuditError, DriftError) as exc:
        print(exc, file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, AttributeError, LookupError, OverflowError,
            RecursionError, ExpatError, plistlib.InvalidFileException, yaml.YAMLError):
        print('Migration failed; check supplied artifacts and any existing private backups.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
