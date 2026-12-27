"""Opt-in LiteLLM deployment guard for explicitly bounded text attempts.

Construct AllowanceAdmission with a ledger and deployment-id keyed policy, then
register it as a LiteLLM callback. Nothing in this module enables a route. Each
policy is operator-verified: `units` bounds the *entire* charge for any request
within max_bytes and max_tokens, including all provider fees. Metered attempts
also require explicit opt-in and the guarded profile's deployment binding.
Metered accounts use integer currency subunits; included accounts use their own
provider units. An explicit additional_meters list adds overlapping balances to
the same attempt. Group entries list equivalent included deployment IDs. Every
meter naming one ledger account must declare the same terms. Holds
are never auto-released: reconcile actual charges after confirmation.
"""
import asyncio
from collections.abc import Mapping
from copy import deepcopy
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlparse
from uuid import uuid4

from litellm import BudgetExceededError, RateLimitError
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth

from account_allowance import NONPAID, TERMS, AllowanceDenied, AllowanceLedger


def _deny(reason=None):
    message = 'Account allowance admission denied'
    if reason:
        message += ': ' + reason
    raise BudgetExceededError(current_cost=0, max_budget=0, message=message)


def _internal(row):
    params = row.get('litellm_params') or {}
    model = str(params.get('model', ''))
    return (model == 'auto_router/complexity_router' or
            (model.startswith('strands_decider/') and
             urlparse(params.get('api_base', '')).hostname in {'localhost', '127.0.0.1', '::1'}))


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _meter_spec(entry):
    account, terms = entry.get('account'), entry.get('terms')
    units, age = entry.get('units'), entry.get('max_age_seconds')
    if (not _nonempty(account) or not isinstance(terms, str) or terms not in TERMS
            or type(units) is not int or not 0 < units <= 2**63 - 1
            or type(age) is not int or not 0 < age <= 2**63 - 1):
        raise ValueError('invalid allowance meter')
    return account, (units, terms, age)


def _validate_policies(policies, *, paid_guard=False):
    meters, multi, paid = {}, set(), set()
    account_terms = {}

    def bind_terms(account, terms):
        if account_terms.setdefault(account, terms) != terms:
            raise ValueError('conflicting terms for shared allowance account')

    for ident, policy in policies.items():
        if (not _nonempty(ident) or not isinstance(policy, Mapping)
                or not all(_nonempty(policy.get(k)) for k in ('alias', 'evidence'))
                or not all(type(policy.get(k)) is int and policy[k] > 0 for k in ('max_bytes', 'max_tokens'))):
            raise ValueError('invalid allowance policy')
        account, spec = _meter_spec(policy)
        bind_terms(account, spec[1])
        route = meters[ident] = {account: spec}
        extra = policy.get('additional_meters', [])
        if not isinstance(extra, list):
            raise ValueError('additional_meters must be a list')
        snapshot = policy.get('snapshot_managed', False)
        if type(snapshot) is not bool:
            raise ValueError('snapshot_managed must be a boolean')
        if paid_guard and extra and not snapshot:
            raise ValueError('the paid fallback guard does not support additional_meters without snapshot_managed')
        if extra or snapshot:
            multi.add(ident)
        for entry in extra:
            if (not isinstance(entry, Mapping)
                    or set(entry) - {'account', 'terms', 'units', 'max_age_seconds', 'evidence'}
                    or ('evidence' in entry and not _nonempty(entry['evidence']))):
                raise ValueError('invalid additional meter')
            account, spec = _meter_spec(entry)
            if account in route:
                raise ValueError('duplicate allowance meter account')
            bind_terms(account, spec[1])
            route[account] = spec
        if any(terms == 'metered' for _, terms, _ in route.values()):
            paid.add(ident)

    for ident, policy in policies.items():
        peers = policy.get('included', ())
        if not isinstance(peers, (list, tuple)):
            raise ValueError('included routes must be deployment IDs')
        for peer in peers:
            if (not isinstance(peer, str) or peer not in meters
                    or any(terms not in NONPAID for _, terms, _ in meters[peer].values())):
                raise ValueError('invalid included route')
            if ident in paid and (ident in multi) != (peer in multi):
                raise ValueError('paid fallback cannot mix legacy and multi-meter routes')
    return meters, multi, paid


def policy_binding(policy):
    return {**{k: policy[k] for k in ('alias', 'account', 'terms', 'units', 'max_bytes',
                                     'max_tokens', 'max_age_seconds')},
            'included': sorted(policy.get('included', [])),
            **({'snapshot_managed': True, 'additional_meters': policy.get('additional_meters', [])}
               if policy.get('snapshot_managed') else {})}


def _paid_guard_enabled():
    return os.environ.get('OPENCODE_PAID_FALLBACK') == '1'


class AllowanceAdmission(CustomLogger):
    def __init__(self, ledger, policies, deployment_lookup):
        super().__init__()
        self.ledger, self.policies, self.lookup = ledger, deepcopy(dict(policies)), deployment_lookup
        self._meters, self._multi, self._paid = _validate_policies(
            self.policies, paid_guard=_paid_guard_enabled())

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        ident = (kwargs.get('model_info') or {}).get('id')
        deployment = self.lookup(ident) if isinstance(ident, str) else None
        alias = deployment.get('model_name') if isinstance(deployment, Mapping) else None
        if isinstance(deployment, Mapping) and _internal(deployment):
            return None
        p = self.policies.get(ident) if isinstance(ident, str) else None
        if p is None or alias != p['alias'] or getattr(call_type, 'value', None) != 'acompletion':
            _deny()
        binding = (deployment.get('model_info') or {}).get('stack_allowance')
        if ident in self._paid and (not _paid_guard_enabled() or binding != policy_binding(p)):
            _deny('metered attempts require the opted-in fallback profile and deployment binding')
        if (ident in self._multi and binding is not None
                and (not p.get('snapshot_managed') or binding != policy_binding(p))):
            _deny()
        params = deployment.get('litellm_params') or {}
        model = params.get('model')
        base = params.get('api_base')
        if (not isinstance(model, str) or kwargs.get('model') not in (model, model.partition('/')[2])
                or not isinstance(base, str) or not isinstance(kwargs.get('api_base'), str)
                or base.rstrip('/') != kwargs['api_base'].rstrip('/')):
            _deny()
        metadata = next((kwargs.get(k) for k in ('metadata', 'litellm_metadata')
                         if isinstance(kwargs.get(k), dict) and isinstance(kwargs[k].get('user_api_key_auth'), UserAPIKeyAuth)), None)
        auth = metadata.get('user_api_key_auth') if metadata else None
        if auth is None or not auth.token or auth.authenticated_by_custom_auth or alias not in (auth.models or ()):
            _deny()
        messages = kwargs.get('messages')
        tokens = kwargs.get('max_completion_tokens') or kwargs.get('max_tokens')
        if (not isinstance(messages, list) or not messages or type(tokens) is not int or not 0 < tokens <= p['max_tokens']
                or (kwargs.get('max_completion_tokens') is not None and kwargs.get('max_tokens') is not None
                    and kwargs['max_completion_tokens'] != kwargs['max_tokens'])
                or any(not isinstance(m, Mapping) or m.get('role') not in {'system', 'user', 'assistant'}
                       or not isinstance(m.get('content'), str) or set(m) - {'role', 'content'} for m in messages)
                or any(kwargs.get(k) for k in ('tools', 'functions', 'extra_body', 'web_search_options', 'audio', 'drop_params'))
                or kwargs.get('service_tier') not in (None, 'default')
                or kwargs.get('modalities') not in (None, ['text'])
                or any(kwargs.get(k) not in (None, 1) for k in ('n', 'best_of'))):
            _deny()
        size = len(json.dumps(messages, ensure_ascii=False).encode())
        if size > p['max_bytes']:
            _deny()
        candidates = p.get('included', ()) if ident in self._paid else ()
        # A narrow key must not hide a funded peer in either admission mode.
        if any(self.policies[peer]['alias'] not in auth.models for peer in candidates):
            _deny()
        try:
            if ident in self._multi:
                peers = None
                if ident in self._paid:
                    peers = []
                    for peer in candidates:
                        q = self.policies[peer]
                        if size > q['max_bytes'] or tokens > q['max_tokens']:
                            continue
                        row = self.lookup(peer)
                        if not isinstance(row, Mapping) or row.get('model_name') != q['alias']:
                            _deny()
                        peers.append(self._meters[peer])
                await asyncio.to_thread(self.ledger.reserve_many, self._meters[ident],
                                        attempt_id=uuid4().hex, included=peers)
            elif p['terms'] == 'metered':
                peers = []
                for peer in candidates:
                    q = self.policies[peer]
                    if size > q['max_bytes'] or tokens > q['max_tokens']:
                        continue
                    row = self.lookup(peer)
                    if not isinstance(row, Mapping) or row.get('model_name') != q['alias']:
                        _deny()
                    peers.append((q['account'], q['units'], q['max_age_seconds']))
                await asyncio.to_thread(self.ledger.reserve_after_included, p['account'], p['units'], peers, max_age=p['max_age_seconds'])
            else:
                await asyncio.to_thread(self.ledger.reserve, p['account'], p['units'], expected_terms=p['terms'], max_age=p['max_age_seconds'])
        except AllowanceDenied as exc:
            _deny(str(exc))
        except (OSError, ValueError, sqlite3.Error):
            _deny('allowance evidence could not be checked')
        # Provider SDK retries occur inside a single deployment hook invocation.
        # A retry must instead return to LiteLLM routing for a fresh reservation.
        kwargs['max_retries'] = 0
        return kwargs

    async def async_post_call_failure_deployment_hook(self, request_data, exception, call_type, fallback_depth=None):
        # A provider 429 may be transient throttling or exhausted quota. Neither
        # justifies using the old balance to unlock paid fallback. Local budget
        # denials are BudgetExceededError, not provider rate-limit errors.
        if not isinstance(exception, RateLimitError) or exception.status_code != 429:
            return
        info = request_data.get('model_info') or {}
        ident = info.get('id')
        if not isinstance(ident, str) or ident not in self._meters:
            return
        await asyncio.to_thread(self.ledger.invalidate, self._meters[ident], at=time.time())


def load_policy(path):
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict) or not isinstance(data.get('ledger'), str) or not Path(data['ledger']).is_absolute():
        raise ValueError('policy requires an absolute ledger path')
    policies = data.get('deployments')
    if not isinstance(policies, dict) or not policies:
        raise ValueError('policy requires populated deployments')
    return data['ledger'], policies


def profile_config(config, policies):
    """Fail startup if policy IDs or aliases do not describe the exact roster."""
    rows = config['model_list']
    callbacks = config.get('litellm_settings', {}).get('callbacks') or ()
    _validate_policies(policies, paid_guard=(
        _paid_guard_enabled() or 'paid_fallback.fallback_only' in callbacks
        or any('stack_allowance' in (row.get('model_info') or {}) for row in rows)))
    for row in rows:
        # Fixed profiles produce shallow copies for work and auto.
        row['model_info'] = dict(row.get('model_info') or {})
    for ident, policy in policies.items():
        matches = [row for row in rows if row.get('model_info', {}).get('id') == ident]
        if not matches:
            matches = [row for row in rows if row.get('model_name') == policy['alias']
                       and not row.get('model_info', {}).get('id')]
            if len(matches) == 1:
                matches[0].setdefault('model_info', {})['id'] = ident
        if len(matches) != 1 or matches[0].get('model_name') != policy['alias']:
            raise ValueError('allowance policy does not match profile deployment')
        params = matches[0]['litellm_params']
        if not str(params.get('model', '')).startswith('openai/') or not params.get('api_base'):
            raise ValueError('allowance guard requires an explicit OpenAI-compatible endpoint')
        params['max_retries'] = 0
    for row in rows:
        if not _internal(row) and row['model_info'].get('id') not in policies:
            raise ValueError('every concrete deployment needs a policy')
    settings = config.setdefault('litellm_settings', {})
    settings['num_retries'] = 0
    callbacks = settings.setdefault('callbacks', [])
    callbacks.append('allowance_admission.admission')
    return config


def _lookup(ident):
    from litellm.proxy.proxy_server import llm_router
    return llm_router.registry().deployment_dict(ident) if llm_router else None


def from_environment():
    path = os.environ.get('OPENCODE_ALLOWANCE_POLICY')
    if not path:
        raise ValueError('OPENCODE_ALLOWANCE_POLICY is required')
    ledger, policies = load_policy(path)
    return AllowanceAdmission(AllowanceLedger(ledger), policies, _lookup)


# LiteLLM imports this object only after the profile launcher appends its callback.
admission = from_environment() if os.environ.get('OPENCODE_ALLOWANCE_POLICY') else None
