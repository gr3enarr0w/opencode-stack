"""Generate the dedicated, allowance-guarded paid fallback configuration."""
import argparse
import asyncio
from contextlib import closing
from contextvars import ContextVar
from functools import lru_cache
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from urllib.parse import urlparse

if __package__:
    from .provider_profiles import generate
else:
    from provider_profiles import generate


NONPAID = {'free', 'included', 'unlimited'}
BOUNDS = ('units', 'max_bytes', 'max_tokens', 'max_age_seconds')
LOCAL = {'localhost', '127.0.0.1', '::1'}
UNRESTRICTED = {'*', 'all-proxy-models', 'all-team-models'}
TEXT_ONLY_AGENT = 'paid-text-only'


def _admission_module():
    # The callback and its sibling imports use script-mode names in LiteLLM.
    if __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import allowance_admission
        return allowance_admission
    finally:
        if __package__:
            sys.path.pop(0)


def _require_opt_in(env):
    if (env.get('OPENCODE_PAID_FALLBACK') != '1'
            or not all(env.get(k, '').strip() for k in
                       ('OPENCODE_STACK_PROFILE', 'OPENCODE_ALLOWANCE_POLICY'))):
        raise ValueError('paid fallback requires OPENCODE_PAID_FALLBACK=1, '
                         'OPENCODE_STACK_PROFILE and OPENCODE_ALLOWANCE_POLICY')


def _bind(mapping, key, value):
    if mapping.setdefault(key, value) != value:
        raise ValueError('ambiguous allowance account or credential binding')


def generate_guarded(profile, policies, environ=None):
    """Build configs from an explicit profile and deployment-ID keyed policy.

    The launcher must give LiteLLM the same policy file and a virtual key scoped
    to the concrete fallback and its nonpaid peers, not the master key. Policy
    units are the operator-verified all-in attempt ceiling. The CLI also checks
    that the policy's ledger contains fresh observations.
    """
    env = os.environ if environ is None else environ
    _require_opt_in(env)
    gateway_key = env.get('OPENCODE_GATEWAY_KEY', '').strip()
    if gateway_key and gateway_key == env.get('LITELLM_MASTER_KEY', '').strip():
        raise ValueError('paid fallback requires a scoped gateway key, not the master key')
    profiles = profile['profiles']
    routes = profile['routes']
    helpers = profile.get('helpers') or {}
    routing = profile.get('routing')
    connected = {p['id']: p for p in profiles if p.get('connected') is True}
    if any(type(p.get('paid')) is not bool for p in connected.values()):
        raise ValueError('every connected profile must explicitly declare paid status')
    gateway, client = generate(profiles, routes, helpers, environ=env, allow_paid=True,
                               routing=routing, connectors=profile.get('connectors'))
    active = {r['alias']: r for r in routes if r.get('enabled', True)}
    paid = {a for a, r in active.items() if connected[r['profile']]['paid']}
    if UNRESTRICTED.intersection(active):
        raise ValueError('reserved LiteLLM model scope cannot be a route alias')

    origins = {a: a for a in active}
    origins.update({kind + '-helper': targets[0] for kind, targets in helpers.items()})
    internal = set()
    if routing is None:
        origins.setdefault('work', next(iter(active)))
        origins['auto'] = origins['work']
        primary = {origins['work']}
    else:
        internal = {'auto', 'work', routing['classifier']}
        primary = {routing['classifier'], routing['default']}
        primary.update(a for tier in routing['tiers'].values() for a in tier)
    primary.update(a for targets in helpers.values() for a in targets)
    if paid & primary:
        raise ValueError('metered aliases cannot be primary, helper or routing tier targets')
    if routing is not None and connected[active[routing['classifier']]['profile']].get('api_key_env'):
        raise ValueError('the unmetered local classifier must not use a provider credential')

    used = set()
    for entry in gateway['router_settings']['fallbacks']:
        (source, targets), = entry.items()
        targets_paid = paid.intersection(targets)
        if source in paid or (targets_paid and targets_paid != {targets[-1]}):
            raise ValueError('metered aliases must be terminal fallbacks of nonpaid routes')
        used.update(targets_paid)
    if paid != used:
        raise ValueError('every metered alias must be an explicit fallback target')

    rows = {r['model_name']: r for r in gateway['model_list'] if r['model_name'] not in internal}
    if not isinstance(policies, dict) or not policies:
        raise ValueError('deployment policies are required')
    by_alias = {}
    accounts, identities, credentials, account_terms = {}, {}, {}, {}
    for ident, policy in policies.items():
        if (not isinstance(ident, str) or not ident.strip() or not isinstance(policy, dict)
                or any(not isinstance(policy.get(k), str) or not policy[k].strip()
                       for k in ('alias', 'account', 'terms', 'evidence'))
                or any(type(policy.get(k)) is not int or policy[k] <= 0 for k in BOUNDS)):
            raise ValueError('invalid allowance policy or attempt ceiling')
        alias, account, terms = (policy[k] for k in ('alias', 'account', 'terms'))
        if alias not in rows or alias in by_alias:
            raise ValueError('allowance policy does not match the concrete deployments')
        origin = origins[alias]
        if terms not in ({'metered'} if origin in paid else NONPAID):
            raise ValueError('allowance terms do not match the profile paid status')
        p = connected[active[origin]['profile']]
        params = rows[alias]['litellm_params']
        adapter, _, model = params['model'].partition('/')
        if (adapter != 'openai' or not model.strip() or params.get('reasoning_effort')
                or any(active[origin].get('capabilities', {}).get(k) for k in ('image', 'tools'))):
            raise ValueError('paid fallback requires bounded OpenAI-compatible text deployments')
        identity = (p['operator'].strip(), p['account'].strip())
        _bind(accounts, identity, account)
        _bind(identities, account, identity)
        _bind(account_terms, account, terms)
        endpoint = urlparse(params['api_base'])
        key = p.get('api_key_env')
        if key:
            if endpoint.scheme != 'https' and endpoint.hostname not in LOCAL:
                raise ValueError('remote provider credentials require HTTPS')
            secret = env[key].strip()
            if any(secret == env.get(k, '').strip() for k in ('LITELLM_MASTER_KEY', 'OPENCODE_GATEWAY_KEY')):
                raise ValueError('provider credentials must be separate from gateway keys')
            _bind(credentials, secret, (identity, params['api_base'].rstrip('/')))
        elif endpoint.hostname not in LOCAL or origin in paid:
            raise ValueError('guarded provider endpoint requires an explicit credential')
        by_alias[alias] = (ident, policy)
    if by_alias.keys() != rows.keys():
        raise ValueError('every concrete deployment needs exactly one policy')

    admission = _admission_module()
    _, _, paid_ids = admission._validate_policies(policies, paid_guard=True)
    if paid_ids != {by_alias[alias][0] for alias in paid}:
        raise ValueError('allowance meters do not match the profile paid status')
    # Preserve the existing primary account/credential binding. Additional
    # meter IDs describe shared balances and need not map to one credential.
    peers = {ident for alias, (ident, _) in by_alias.items() if alias not in paid}
    for alias, (_, policy) in by_alias.items():
        original = by_alias[origins[alias]][1]
        if any(policy.get(k, default) != original.get(k, default) for k, default in
               [(k, None) for k in ('account', 'terms', *BOUNDS)] +
               [('snapshot_managed', False), ('additional_meters', [])]):
            raise ValueError('deployment copies must share their account and bounds')
        included = policy.get('included', [])
        expected = peers if alias in paid else set()
        if (not isinstance(included, list) or any(not isinstance(i, str) for i in included)
                or len(included) != len(expected) or set(included) != expected):
            raise ValueError('metered policy must list all nonpaid concrete deployment IDs')

    admission.profile_config(gateway, policies)
    for alias, (_, policy) in by_alias.items():
        rows[alias]['model_info']['stack_allowance'] = admission.policy_binding(policy)
    gateway['litellm_settings']['callbacks'].insert(0, 'paid_fallback.fallback_only')
    gateway['router_settings']['num_retries'] = 0
    for alias in paid:
        del client['providers']['local-gateway']['models'][alias]
    # Keep the guarded profile free of a global default; select the text-only agent explicitly.
    client.pop('default_agent', None)
    client.setdefault('agents', {})[TEXT_ONLY_AGENT] = {
        'mode': 'primary',
        'model': client['model'],
        'description': 'Bounded text chat for the allowance-guarded paid fallback; no tools.',
        'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'}],
    }
    return gateway, client


def _check_observations(ledger, policies):
    """Preflight the shared ledger without consuming any allowance."""
    admission = _admission_module()
    meters, multi, _ = admission._validate_policies(policies, paid_guard=True)
    with closing(sqlite3.connect(Path(ledger).as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute('BEGIN')
        now = time.time()
        for ident, route in meters.items():
            for account, (_, terms, age) in route.items():
                if not db.execute('SELECT 1 FROM accounts WHERE account=?', (account,)).fetchone():
                    raise ValueError('allowance account has no observed balance')
                try:
                    admission.AllowanceLedger._meter(db, account, now, {terms}, age,
                                                     observed=True, multi=ident in multi)
                except admission.AllowanceDenied as exc:
                    raise ValueError(f'allowance account requires a fresh observed balance: {exc}') from exc


@lru_cache(maxsize=1)
def _fallback_guard():
    _require_opt_in(os.environ)
    admission = _admission_module()
    ledger, policies = admission.load_policy(os.environ['OPENCODE_ALLOWANCE_POLICY'])
    if (admission.admission is None or admission.admission.policies != policies
            or admission.admission.ledger.path != ledger):
        raise ValueError('allowance policy changed during startup')
    _check_observations(ledger, policies)
    nonpaid = {p['alias'] for p in policies.values() if p['terms'] in NONPAID}
    metered = {p['alias'] for p in policies.values() if p['terms'] == 'metered'}
    allowed = nonpaid | {'auto', 'work'}
    roster = allowed | metered
    request_token = ContextVar('guarded_fallback_token', default=None)
    bindings = {ident: admission.policy_binding(p) for ident, p in policies.items()}

    def check_binding(ident):
        row = admission._lookup(ident)
        if not row or (row.get('model_info') or {}).get('stack_allowance') != bindings[ident]:
            admission._deny()

    def scope(auth):
        if (auth is None or not auth.token or auth.authenticated_by_custom_auth
                or getattr(auth, 'user_role', None) == 'proxy_admin'):
            admission._deny()
        models = set(auth.models or ())
        if not models or not models <= roster or models & UNRESTRICTED:
            admission._deny()
        return models

    class FallbackOnly(admission.CustomLogger):
        async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
            request_token.set(None)
            model = data.get('model')
            if model is None:
                return None
            # Request-supplied routing or provider credentials must never replace
            # the generated fallback graph or configured upstream key.
            overrides = {'api_key', 'api_base', 'base_url', 'api_version', 'custom_llm_provider',
                         'fallbacks', 'context_window_fallbacks', 'content_policy_fallbacks',
                         'model_list', 'router_settings', 'model_info', 'litellm_params',
                         'extra_headers', 'headers', 'default_headers', 'extra_query'}
            if (not isinstance(model, str) or model not in allowed
                    or overrides.intersection(data)
                    or model not in scope(user_api_key_dict)):
                admission._deny()
            request_token.set(user_api_key_dict.token)
            return None

        async def async_pre_call_deployment_hook(self, kwargs, call_type):
            ident = (kwargs.get('model_info') or {}).get('id')
            policy = policies.get(ident) if isinstance(ident, str) else None
            if policy is None:
                return None  # The allowance callback denies unregistered concrete deployments.
            check_binding(ident)
            if policy['terms'] != 'metered':
                return None
            # A narrow scope cannot turn a funded nonpaid peer into an unavailable one.
            auth = next((m['user_api_key_auth'] for k in ('metadata', 'litellm_metadata')
                         if isinstance(m := kwargs.get(k), dict)
                         and isinstance(m.get('user_api_key_auth'), admission.UserAPIKeyAuth)), None)
            if (not (nonpaid | {policy['alias']}) <= scope(auth)
                    or request_token.get() != auth.token):
                admission._deny()
            for deployment_id in policies:
                check_binding(deployment_id)
            if not policy.get('snapshot_managed'):
                # Check the selected paid target and its nonpaid peers, not
                # balances belonging to other paid fallback paths.
                relevant = {peer: policies[peer] for peer in policy.get('included', ())}
                relevant[ident] = policy
                try:
                    await asyncio.to_thread(_check_observations, ledger, relevant)
                except (OSError, ValueError, TypeError, sqlite3.Error):
                    admission._deny()
            return None

    return FallbackOnly()


# LiteLLM imports the callback by name; importing the generator alone does not
# read a policy or touch the ledger.
def __getattr__(name):
    if name == 'fallback_only':
        return _fallback_guard()
    raise AttributeError(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('stage', type=Path)
    args = parser.parse_args()
    created = []
    try:
        _require_opt_in(os.environ)
        if not args.stage.is_dir() or any(args.stage.iterdir()):
            raise ValueError('stage must be an existing empty directory')
        if not args.input.samefile(os.environ['OPENCODE_STACK_PROFILE']):
            raise ValueError('INPUT must be the selected OPENCODE_STACK_PROFILE')
        ledger, policies = _admission_module().load_policy(os.environ['OPENCODE_ALLOWANCE_POLICY'])
        profile = json.loads(args.input.read_text(encoding='utf-8'))
        configs = generate_guarded(profile, policies)
        _check_observations(ledger, policies)
        contents = [json.dumps(config, indent=2, allow_nan=False) + '\n' for config in configs]
        for name, content in zip(('litellm.json', 'opencode.json'), contents):
            path = args.stage / name
            with path.open('x', encoding='utf-8') as output:
                created.append(path)
                output.write(content)
    except (ImportError, KeyError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
        for path in created:
            path.unlink()
        parser.error(str(exc))


if __name__ == '__main__':
    main()
