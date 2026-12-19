"""Opt-in LiteLLM deployment guard for explicitly bounded text attempts.

Construct AllowanceAdmission with a ledger and deployment-id keyed policy, then
register it as a LiteLLM callback. Nothing in this module enables a route. Each
policy is operator-verified: `units` bounds the *entire* charge for any request
within max_bytes and max_tokens, including all provider fees. For metered
accounts units are integer currency subunits; included accounts use their own
provider units. Group entries list equivalent included deployment IDs. Holds are
deliberately never auto-released: reconcile actual charges after confirmation.
"""
import asyncio
from collections.abc import Mapping
import json
import os
from pathlib import Path
from urllib.parse import urlparse

from litellm import BudgetExceededError
from litellm.integrations.custom_logger import CustomLogger
from litellm.proxy._types import UserAPIKeyAuth

from account_allowance import AllowanceDenied, AllowanceLedger


def _deny():
    raise BudgetExceededError(current_cost=0, max_budget=0,
                              message='Account allowance admission denied')


def _internal(row):
    params = row.get('litellm_params') or {}
    model = str(params.get('model', ''))
    return (model == 'auto_router/complexity_router' or
            (model.startswith('strands_decider/') and
             urlparse(params.get('api_base', '')).hostname in {'localhost', '127.0.0.1', '::1'}))


class AllowanceAdmission(CustomLogger):
    def __init__(self, ledger, policies, deployment_lookup):
        super().__init__()
        self.ledger, self.policies, self.lookup = ledger, dict(policies), deployment_lookup
        for ident, policy in self.policies.items():
            if (not isinstance(ident, str) or policy['terms'] not in {'free', 'included', 'unlimited', 'metered'}
                    or not all(type(policy[k]) is int and policy[k] > 0 for k in ('units', 'max_bytes', 'max_tokens', 'max_age_seconds'))
                    or not isinstance(policy.get('evidence'), str) or not policy['evidence']
                    or not isinstance(policy.get('account'), str) or not policy['account']
                    or not isinstance(policy.get('alias'), str) or not policy['alias']):
                raise ValueError('invalid allowance policy')
            for peer in policy.get('included', ()):
                if peer not in self.policies or self.policies[peer]['terms'] not in {'free', 'included', 'unlimited'}:
                    raise ValueError('invalid included route')

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        ident = (kwargs.get('model_info') or {}).get('id')
        deployment = self.lookup(ident) if isinstance(ident, str) else None
        alias = deployment.get('model_name') if isinstance(deployment, Mapping) else None
        if isinstance(deployment, Mapping) and _internal(deployment):
            return None
        p = self.policies.get(ident)
        if p is None or alias != p['alias'] or getattr(call_type, 'value', None) != 'acompletion':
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
        try:
            if p['terms'] == 'metered':
                peers = [(q['account'], q['units'], q['max_age_seconds']) for peer in p.get('included', ())
                         if (q := self.policies[peer])['alias'] in (auth.models or ())
                         and size <= q['max_bytes'] and tokens <= q['max_tokens']]
                await asyncio.to_thread(self.ledger.reserve_after_included, p['account'], p['units'], peers, max_age=p['max_age_seconds'])
            else:
                await asyncio.to_thread(self.ledger.reserve, p['account'], p['units'], expected_terms=p['terms'], max_age=p['max_age_seconds'])
        except (AllowanceDenied, OSError, ValueError):
            _deny()
        # Provider SDK retries occur inside a single deployment hook invocation.
        # A retry must instead return to LiteLLM routing for a fresh reservation.
        kwargs['max_retries'] = 0
        return kwargs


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
