"""Plan or apply an opt-in migration of existing local gateway configurations."""
import argparse
import copy
import json
import os
from pathlib import Path
import tempfile

import yaml

try:
    from .provider_profiles import configure_auto
except ImportError:
    from provider_profiles import configure_auto


def plan(config, clients, allowed, tiers, classifier_row, default, replace_static=None):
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
    pending, visited = list(targets), set()
    while pending:
        source = pending.pop()
        if source in visited:
            continue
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
    if collisions and (len(reference) != 1 or any(r['litellm_params'] != reference[0]['litellm_params'] for r in collisions)):
        raise ValueError('auto or work collision does not match replacement backend')
    rows[:] = [r for r in rows if r['model_name'] not in ('auto', 'work')]
    classifier = classifier_row['model_name']
    if classifier in {r['model_name'] for r in rows} or classifier in ('auto', 'work') or classifier in allowed:
        raise ValueError('classifier alias collision')
    rows.append(copy.deepcopy(classifier_row))
    fallbacks = config.setdefault('router_settings', {}).setdefault('fallbacks', [])
    fallbacks[:] = [f for f in fallbacks if not (set(f) & {'auto', 'work'})]
    configure_auto(config, tiers, classifier, default)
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
        if client.get('model') == 'local-gateway/work':
            client['model'] = 'local-gateway/auto'
    return config, clients


def apply_files(outputs):
    """Write all files with exclusive backups, restoring originals on failure."""
    backups = []
    writing = False
    try:
        for path, _ in outputs:
            backup = path.with_name(path.name + '.bak')
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, path.stat().st_mode & 0o600)
            with os.fdopen(fd, 'wb') as f:
                f.write(path.read_bytes())
            backups.append((path, backup))
        writing = True
        for path, content in outputs:
            fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '.')
            try:
                with os.fdopen(fd, 'w') as f:
                    f.write(content)
                os.chmod(temporary, path.stat().st_mode & 0o777)
                os.replace(temporary, path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
    except Exception:
        if writing:
            for path, backup in backups:
                path.write_bytes(backup.read_bytes())
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('config', type=Path)
    parser.add_argument('spec', type=Path, help='JSON containing allowed, tiers, classifier_row, default, and optional replace_static')
    parser.add_argument('clients', type=Path, nargs='+')
    parser.add_argument('--apply', action='store_true', help='write files after creating .bak backups')
    args = parser.parse_args()
    config = yaml.safe_load(args.config.read_text())
    clients = [json.loads(path.read_text()) for path in args.clients]
    result, updated = plan(config, clients, **json.loads(args.spec.read_text()))
    outputs = [(args.config, yaml.safe_dump(result, sort_keys=False))] + [
        (path, json.dumps(client, indent=2) + '\n') for path, client in zip(args.clients, updated)]
    if args.apply:
        apply_files(outputs)
        print('Applied migration; .bak files contain originals. Restart services separately.')
    else:
        print(f'Dry run: validated {len(updated)} client(s) and dynamic auto/work routes; no files written.')


if __name__ == '__main__':
    main()
