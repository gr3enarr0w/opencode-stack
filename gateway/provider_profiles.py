"""Preflight and generate isolated LiteLLM and OpenCode provider configurations."""
import argparse
import hashlib
if __package__:
    from .mcp_profile import configure as configure_mcp
else:
    from mcp_profile import configure as configure_mcp
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

IDENTIFIER = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9._-]*$')
PLACEHOLDER = re.compile(r'placeholder|change[_-]?me|your[_-]?(?:api[_-]?)?key|[<>{}]|\$[A-Za-z_]', re.I)
CLAUDE_SUBSCRIPTION_PREFIX = 'anthropic/claude-'
OPENCODE_GO_PREFIX = 'opencode_go/'


def is_subscription_model(model):
    return isinstance(model, str) and model.startswith(CLAUDE_SUBSCRIPTION_PREFIX)


DEFAULT_AGENT = 'orchestrator'
ORCHESTRATOR_DECISION_GUIDANCE = (
    'Before asking, check the request, prior answers and session, and authorized relevant files for the needed facts. '
    'Distinguish vague wording from a genuinely missing fact or unresolved choice; do not ask merely because wording '
    'is imprecise when context resolves the intent. Ask one focused question only for an unresolved material choice, '
    'with short distinct options plus free entry. A preparation suggestion is not by itself a reason to ask. Skip '
    'questions already answered or answerable from context, continue routine choices without asking, and never silently '
    'choose a default. Wait for the answer before dependent actions, then reuse it across resume without duplicate '
    'questions or edits. Keep privileged operations under native authorization; if the client cannot render forms, ask '
    'briefly in plain text, and leave dependent actions pending after dismissal or denial. Do not convert arbitrary text '
    'into choice cards.'
)
LEAD_POLICY_FIELDS = frozenset({'scoped_models', 'lead', 'adviser', 'separate_provider'})
LEAD_MODEL = 'gpt-6.2-sol'
ADVISER_MODEL = 'gpt-6.3-astra'
ORCHESTRATOR_PROVIDER = 'local-orchestrator'
ORCHESTRATOR_KEY_ENV = 'OPENCODE_ORCHESTRATOR_KEY'
PROVIDER_PACKAGE = '@opencode/ai/providers/openai-compatible'
MANAGED_AUTO_AGENTS = ('general', 'explore')
ORCHESTRATOR_AGENT = {
    'mode': 'primary',
    'description': (
        'Single concise conversational entry point for planning, execution, and review; delegates '
        'implementation and testing by default.'
    ),
    'system': (
        'Answer questions directly and briefly; for planning-only requests, deliver the plan and stop; '
        'for clear build requests, proceed without a separate planning step. Scope work, define acceptance criteria, '
        'and delegate implementation and tests to general, using explore for read-only investigation. For every '
        'implementation request, even tiny edits, make the first implementation action one general subagent call; '
        'only perform implementation directly when the user explicitly requests direct work, or intervene yourself '
        'after a verified blocker and only with permission. Run independent tasks in parallel and respect dependencies. '
        'Use tools directly for research, coordination, verification, and permitted intervention when needed. Keep one '
        'concise final answer, avoid duplicate assignments, do not duplicate or bypass a denial, and track pending work, '
        'decisions, and blockers; on resume, reconcile finished and pending work before dispatching more. When a subagent '
        'starts in the background, if a response is required while waiting for the worker, give one brief visible progress update rather than an empty reply; never poll, repeat assignments, or report completion until the worker returns. Review worker '
        'results, request scoped corrections, and coordinate unit, regression, and applicable live checks; verify failures '
        'are corrected and report what passed, what remains unverified, and blockers before sign-off. Follow existing '
        'permission and approval rules for direct and delegated work; ask only about material ambiguities or missing '
        'approvals, include explicit approvals for destructive actions, publication, or spending, and never bypass a denial '
        'through another worker, retry, fallback, or direct action. Never reveal secrets. Preserve explicit project choices, '
        'honor Auto routing and configured models without pinning models, and never add grants. '
        + ORCHESTRATOR_DECISION_GUIDANCE
    ),
}

EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent')
REASONING_MODES = ('fixed', 'unknown', 'toggle', 'effort')
DEEPSEEK_PREFIXES = ('opencode_go/deepseek-v4.1-', 'deepseek/deepseek-v4.1-')
VARIANT_ORDER = ('off', 'on') + EFFORTS


def effort_options(route):
    """Emit only explicitly advertised options. Some providers use a separate toggle."""
    alias = route['alias']
    caps = route.get('capabilities', {})
    if not isinstance(caps, dict):
        raise ValueError(f'invalid capabilities for {alias}')
    if 'reasoning' in caps and caps['reasoning'] not in REASONING_MODES:
        raise ValueError(f'invalid reasoning capability for {alias}')
    mode = caps.get('reasoning')
    levels = caps.get('efforts', [])
    default = route.get('effort')
    if (not isinstance(levels, list) or any(not isinstance(level, str) or level not in EFFORTS for level in levels)
            or len(set(levels)) != len(levels)
            or ('effort' in route and default not in EFFORTS)
            or ('efforts' in caps and default is not None and default not in levels)):
        raise ValueError(f"invalid effort for {alias}")
    model = route['model']
    deepseek = model.startswith(DEEPSEEK_PREFIXES)
    go_effort = model.startswith(OPENCODE_GO_PREFIX)
    if model.startswith('strands_decider/') and (levels or default or mode in ('toggle', 'effort')):
        raise ValueError('classifier does not accept reasoning levels')
    controls_declared = 'efforts' in caps or 'effort' in route
    if mode in ('fixed', 'unknown', 'toggle') and controls_declared:
        raise ValueError(f'contradictory reasoning controls for {alias}')
    if mode == 'toggle':
        if not deepseek:
            raise ValueError(f'unsupported reasoning toggle for {alias}')
        def toggle(enabled):
            return {'thinking': {'type': 'enabled' if enabled else 'disabled'},
                    'allowed_openai_params': ['thinking']}
        return {}, {'off': toggle(False), 'on': toggle(True)}
    def body(level):
        if deepseek and level == 'none':
            return {'thinking': {'type': 'disabled'}, 'allowed_openai_params': ['thinking']}
        request = {'reasoning_effort': level}
        if go_effort:
            request['allowed_openai_params'] = ['reasoning_effort']
        return request
    if deepseek and any(level not in ('none', 'low', 'high', 'max') for level in [*levels, *([default] if default else [])]):
        raise ValueError('unsupported DeepSeek effort')
    if deepseek and default and 'none' in levels and len(levels) > 1:
        raise ValueError('mixed DeepSeek toggle and effort require a provider default')
    return (body(default) if default else {}), {level: body(level) for level in levels}


EFFORT_CALLBACK = 'effort_decision.selector'


def stamp_effort_decision(entry, route, default_body, variants):
    """Record normalized deployment capabilities without changing request defaults."""
    try:
        from .effort_decision import Deployment
    except ImportError:
        from effort_decision import Deployment
    deployment = Deployment.from_route(route)
    entry['model_info']['effort_decision'] = {
        'mode': deployment.mode,
        'levels': list(deployment.levels),
        'controls': list(deployment.controls),
        'default': deployment.default,
        'default_body': dict(default_body),
        'bodies': {level: dict(body) for level, body in variants.items()},
    }


def configure_variants(client_models, options, fallbacks, targets, clones=None):
    """Resolve a safe intersection across every reachable deployment."""
    clones = clones or {}
    graph = {}
    for group in fallbacks:
        for name, values in group.items():
            graph.setdefault(name, []).extend(values)
    destinations = {}
    for alias, client in client_models.items():
        reachable = set()
        expanded = set()
        if alias in clones:
            # A cloned alias inherits its primary deployment directly, not the
            # primary alias's fallback chain. Only this alias's own configured
            # fallback edges are traversable.
            reachable.add(clones[alias])
            pending = list(graph.get(alias, []))
        else:
            pending = list(targets.get(alias, [alias]))
        while pending:
            name = pending.pop()
            reachable.add(name)
            if name in expanded:
                continue
            expanded.add(name)
            pending.extend(graph.get(name, []))
        destinations[alias] = sorted(reachable)
        common = []
        for level in VARIANT_ORDER:
            bodies = [options.get(name, {}).get(level) for name in sorted(reachable)]
            if bodies and bodies[0] and all(body == bodies[0] for body in bodies):
                common.append({'id': level, 'body': bodies[0]})
        if common:
            client['variants'] = common
    return destinations


def register_callbacks(config, names):
    """Keep existing callbacks, adding each required callback exactly once."""
    settings = config.setdefault('litellm_settings', {})
    if not isinstance(settings, dict):
        raise ValueError('invalid LiteLLM settings')
    callbacks = settings.setdefault('callbacks', [])
    if not isinstance(callbacks, list):
        raise ValueError('invalid callback list')
    for name in names:
        kept = []
        found = False
        for callback in callbacks:
            if callback == name:
                if found:
                    continue
                found = True
            kept.append(callback)
        if not found:
            kept.append(name)
        callbacks[:] = kept


def configure_auto(config, tiers, classifier, default, *, assignment_routing=False, effort_routing=False):
    """Install one dynamic Auto route and a compatibility alias."""
    models = config['model_list']
    names = {row['model_name'] for row in models}
    if len(names) != len(models):
        raise ValueError('ambiguous deployment names for dynamic routing')
    if names & {'auto', 'work'}:
        raise ValueError('auto or work route collision')
    if not isinstance(tiers, dict) or set(tiers) != {'SIMPLE', 'MEDIUM', 'COMPLEX', 'REASONING'}:
        raise ValueError('all routing tiers are required')
    for targets in tiers.values():
        if not isinstance(targets, list) or not targets or any(t not in names for t in targets):
            raise ValueError('routing tier references missing routes')
    if classifier not in names or default not in names:
        raise ValueError('classifier and default must be existing routes')
    classifier_entry = next(row for row in models if row['model_name'] == classifier)
    host = urlparse(classifier_entry.get('litellm_params', {}).get('api_base', '')).hostname
    if host not in ('localhost', '127.0.0.1', '::1'):
        raise ValueError('classifier must use a local endpoint')
    if not classifier_entry.get('litellm_params', {}).get('model', '').startswith('strands_decider/'):
        raise ValueError('classifier must use a Strands deployment')
    if len({target for targets in tiers.values() for target in targets}) < 2:
        raise ValueError('dynamic routing requires distinct tier targets')
    if classifier == default or any(classifier in targets for targets in tiers.values()):
        raise ValueError('classifier cannot be a chat target')
    selected = {t for values in tiers.values() for t in values} | {default, classifier}
    if any(row.get('model_info', {}).get('blocked') for row in models if row['model_name'] in selected):
        raise ValueError('blocked deployment in routing policy')
    classifier_entry['model_info'] = {'mode': 'decisions', 'input_cost_per_token': 0, 'output_cost_per_token': 0}
    params = {'model': 'auto_router/complexity_router',
              'complexity_router_default_model': default,
              'complexity_router_config': {'classifier_type': 'oss_classifier',
                  'opensource_classifier_config': {'deployment_name': classifier, 'timeout_ms': 10000},
                  'classifier_fallback': 'default_model', 'tiers': tiers,
                  'classification_mode': 'every_request', 'session_affinity': False,
                  'deployment_affinity': True, 'stall_escalation_enabled': False,
                  'max_tokens_from_tier_model': 'clamp'}}
    if type(assignment_routing) is not bool:
        raise ValueError('assignment_routing must be a boolean')
    if type(effort_routing) is not bool:
        raise ValueError('effort_routing must be a boolean')
    auto = {'model_name': 'auto', 'litellm_params': params}
    if assignment_routing:
        policy = params['complexity_router_config']
        del policy['opensource_classifier_config']
        policy.update(classifier_type='custom', classifier_plugin='assignment_classifier.classifier',
                      classifier_plugin_timeout_ms=10000, classification_mode='user_turn',
                      conversation_header='x-stack-assignment')
        auto['model_info'] = {'assignment_classifier': classifier}
    callbacks = []
    if assignment_routing:
        callbacks += ['assignment_classifier.stamp', 'work_routing.task_meter']
    if effort_routing:
        callbacks.append(EFFORT_CALLBACK)
        # The ordinary Auto usage ledger records the redacted selection projection.
        callbacks.append('work_routing.task_meter')
    if callbacks:
        register_callbacks(config, callbacks)
    models.append(auto)
    config.setdefault('router_settings', {}).setdefault('model_group_alias', {})['work'] = 'auto'


def generate(profiles, routes, helpers=None, environ=None, *, allow_paid=True, routing=None, connectors=None, recovery=False, subscription_only=False, effort_routing=False, lead_policy=None):
    """Generate configs only after validating every enabled route and helper."""
    if type(subscription_only) is not bool:
        raise ValueError('subscription_only must be a boolean')
    if type(effort_routing) is not bool:
        raise ValueError('effort_routing must be a boolean')
    if routing is not None:
        if not isinstance(routing, dict):
            raise ValueError('routing must be an object')
        routing = dict(routing)
        if 'effort_routing' in routing:
            nested = routing.pop('effort_routing')
            if type(nested) is not bool:
                raise ValueError('effort_routing must be a boolean')
            effort_routing = effort_routing or nested
    environ = os.environ if environ is None else environ
    helpers = helpers or {}
    if recovery and allow_paid:
        raise ValueError('recovery requires a no-paid profile')
    accounts = {}
    owners = {}
    connected = {}
    seen = set()
    for profile in profiles:
        pid = profile['id']
        if not IDENTIFIER.fullmatch(pid) or pid in seen:
            raise ValueError(f'invalid or duplicate profile: {pid}')
        seen.add(pid)
        if profile.get('connected') is True:
            if 'paid' in profile and type(profile['paid']) is not bool:
                raise ValueError(f'profile {pid} requires a boolean paid status')
            if any(not isinstance(profile.get(field), str) or not profile[field].strip()
                   or PLACEHOLDER.search(profile[field]) for field in ('operator', 'account')):
                raise ValueError(f'profile {pid} requires operator and account')
            connected[pid] = profile
    models, client_models, active = [], {}, {}
    options = {}
    variant_targets = {}
    variant_clones = {}
    for route in routes:
        if type(route.get('enabled', True)) is not bool:
            raise ValueError('enabled must be a boolean')
        if not route.get('enabled', True):
            continue
        alias = route['alias']
        if not IDENTIFIER.fullmatch(alias) or alias in active or alias in ('text-helper', 'image-helper'):
            raise ValueError(f'invalid or duplicate alias: {alias}')
        profile = connected.get(route['profile'])
        if not profile:
            raise ValueError(f'route {alias} references an unconnected profile')
        endpoint = profile['endpoint']
        url = urlparse(endpoint)
        host = (url.hostname or '').rstrip('.')
        if (url.scheme not in ('http', 'https') or not host or '@' in url.netloc
                or url.query or url.fragment or host.endswith(('.invalid', '.example', '.test'))
                or any(host == base or host.endswith('.' + base)
                       for base in ('example.com', 'example.org', 'example.net'))
                or any(ch.isspace() for ch in endpoint) or '\\' in endpoint
                or PLACEHOLDER.search(endpoint)):
            raise ValueError(f'invalid endpoint for {alias}')
        if not allow_paid and (profile.get('paid') is True or
                               (host not in ('localhost', '127.0.0.1', '::1') and profile.get('paid') is not False)):
            raise ValueError(f'route {alias} requires a local endpoint or an explicitly unpaid profile')
        model = route['model']
        if not isinstance(model, str) or not model.strip() or PLACEHOLDER.search(model):
            raise ValueError(f'invalid model for {alias}')
        name = route.get('name', alias)
        # A label is literal text, not a nested config or an OpenCode substitution.
        if not isinstance(name, str) or not name.strip() or '{env:' in name or '{file:' in name:
            raise ValueError(f'invalid display name for {alias}')
        params = {'model': model, 'api_base': endpoint}
        key = profile.get('api_key_env')
        if key:
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', key) or not environ.get(key, '').strip() or PLACEHOLDER.search(environ[key]):
                raise ValueError(f'missing or placeholder credential for {alias}')
            params['api_key'] = 'os.environ/' + key
        elif profile.get('paid', False):
            raise ValueError(f'paid route {alias} has no credential')
        elif host in ('localhost', '127.0.0.1', '::1') and model.startswith('openai/'):
            # The OpenAI adapter requires a key even on an unauthenticated local server.
            # Supplying a non-secret value also prevents use of an ambient provider key.
            params['api_key'] = 'local-no-auth'
        capabilities = route.get('capabilities', {})
        if not isinstance(capabilities, dict) or any(
                type(capabilities.get(flag, False)) is not bool for flag in ('image', 'tools')):
            raise ValueError(f'invalid capabilities for {alias}')
        defaults, options[alias] = effort_options(route)
        params.update(defaults)
        entry = {'model_name': alias, 'litellm_params': params, 'model_info': {'mode': 'chat', 'supports_vision': capabilities.get('image') is True}}
        if effort_routing:
            stamp_effort_decision(entry, route, defaults, options[alias])
        oauth = model.startswith('chatgpt/')
        if recovery and (key or oauth) and not model.startswith('strands_decider/'):
            identity = json.dumps([profile['operator'], profile['account']]).encode()
            account = hashlib.sha256(identity).hexdigest()
            credential = ('chatgpt',) if oauth else ('env', key)
            if owners.setdefault(credential, account) != account:
                raise ValueError('one credential cannot identify multiple accounts')
            accounts[alias] = account
        models.append(entry)
        active[alias] = (route, entry)
        client_models[alias] = {'name': name, 'capabilities': {'tools': capabilities.get('tools') is True, 'input': ['text'] + (['image'] if capabilities.get('image') is True else []), 'output': ['text']}}
    if not models:
        raise ValueError('no enabled routes')
    subscription_models = {
        alias for alias, (_, entry) in active.items()
        if is_subscription_model(entry['litellm_params']['model'])
    }
    fallbacks = []
    for alias, (route, _) in active.items():
        targets = route.get('fallbacks', [])
        if not isinstance(targets, list) or len(set(targets)) != len(targets):
            raise ValueError(f'invalid fallbacks for {alias}')
        for target in targets:
            if target not in active or target == alias:
                raise ValueError(f'unavailable fallback {target} for {alias}')
            if subscription_only and target in subscription_models:
                # The subscription boundary removes this target after preflight.
                # Its capability declaration must not reject an otherwise valid profile.
                continue
            if route.get('capabilities', {}).get('image') and not active[target][0].get('capabilities', {}).get('image'):
                raise ValueError(f'fallback {target} lacks image capability')
            if route.get('capabilities', {}).get('tools') and not active[target][0].get('capabilities', {}).get('tools'):
                raise ValueError(f'fallback {target} lacks tools capability')
        if targets:
            fallbacks.append({alias: targets})
    visiting, visited = set(), set()
    def visit(alias):
        if alias in visiting:
            raise ValueError(f'fallback cycle at {alias}')
        if alias in visited:
            return
        visiting.add(alias)
        for target in active[alias][0].get('fallbacks', []):
            if subscription_only and target in subscription_models:
                continue
            visit(target)
        visiting.remove(alias)
        visited.add(alias)
    for alias in active:
        visit(alias)

    agents = {DEFAULT_AGENT: dict(ORCHESTRATOR_AGENT)}
    for name in MANAGED_AUTO_AGENTS:
        agents[name] = {'model': 'local-gateway/auto'}
    if set(helpers) - {'text', 'image'}:
        raise ValueError('unknown helper type')
    for kind, targets in helpers.items():
        if not isinstance(targets, list) or not targets or len(set(targets)) != len(targets):
            raise ValueError(f'{kind} helper requires distinct route aliases')
        for index, target in enumerate(targets):
            filtered = index > 0 and subscription_only and target in subscription_models
            if target not in active or (kind == 'image' and not filtered
                                        and not active[target][0].get('capabilities', {}).get('image')):
                raise ValueError(f'unavailable {kind} helper route: {target}')
        primary_caps = active[targets[0]][0].get('capabilities', {})
        if primary_caps.get('tools') and any(
                not active[t][0].get('capabilities', {}).get('tools')
                and not (subscription_only and t in subscription_models)
                for t in targets[1:]):
            raise ValueError(f'{kind} helper fallback lacks tools capability')
        alias = kind + '-helper'
        variant_targets[alias] = targets
        variant_clones[alias] = targets[0]
        primary = active[targets[0]][1]
        models.append({**primary, 'model_name': alias})
        accounts[alias] = accounts.get(targets[0])
        client_models[alias] = {**client_models[targets[0]], 'name': kind.title() + ' helper'}
        agents[alias] = {'mode': 'subagent', 'model': 'local-gateway/' + alias}
        if len(targets) > 1:
            fallbacks.append({alias: targets[1:]})
    # Keep the client entry point stable as operators are added or removed.
    if routing is None and 'work' not in active:
        first = models[0]['model_name']
        models.append({**models[0], 'model_name': 'work'})
        variant_targets['work'] = [first]
        accounts['work'] = accounts.get(first)
        client_models['work'] = {**client_models[first], 'name': 'Work'}
        targets = active[first][0].get('fallbacks', [])
        if targets:
            fallbacks.append({'work': targets})
    router_settings = {'fallbacks': fallbacks}
    gateway = {'model_list': models, 'router_settings': router_settings}
    if routing is not None:
        classifier = routing['classifier']
        if any(classifier in targets for targets in helpers.values()) or any(
                classifier == alias or classifier in route.get('fallbacks', [])
                for alias, (route, _) in active.items() if route.get('fallbacks')):
            raise ValueError('classifier cannot be a helper or fallback')
        configure_auto(gateway, effort_routing=effort_routing, **routing)
        client_models.pop(routing['classifier'])
        targets = {t for values in routing['tiers'].values() for t in values} | {routing['default']}
        if any(target not in active for target in targets):
            raise ValueError('routing targets must be enabled chat routes')
        if subscription_only:
            blocked = sorted(row['model_name'] for row in models
                             if row['model_name'] in targets
                             and is_subscription_model(row['litellm_params']['model']))
            if blocked:
                raise ValueError(f'subscription-only Auto cannot use anthropic/claude-* route {blocked[0]}')
        variant_targets['work'] = targets
        caps = [active[target][0].get('capabilities', {}) for target in targets]
        client_models['work'] = {'name': 'Work', 'capabilities': {
            'tools': all(c.get('tools', False) for c in caps),
            'input': ['text'] + (['image'] if all(c.get('image', False) for c in caps) else []),
            'output': ['text']}}
    else:
        if 'auto' in active:
            raise ValueError('auto route collision')
        work = next(m for m in models if m['model_name'] == 'work')
        if subscription_only and is_subscription_model(work['litellm_params']['model']):
            raise ValueError('subscription-only Auto cannot use anthropic/claude-* route work')
        models.append({**work, 'model_name': 'auto'})
        accounts['auto'] = accounts.get('work')
        work_fallback = next((f['work'] for f in fallbacks if 'work' in f), [])
        if work_fallback:
            fallbacks.append({'auto': list(work_fallback)})
    client_models['auto'] = {**client_models['work'], 'name': 'Auto'}
    variant_targets['auto'] = variant_targets.get('work', ['work'])
    if subscription_only:
        if __package__:
            from .subscription_routes import filter_fallback_entries
        else:
            from subscription_routes import filter_fallback_entries
        subscription_names = {
            row['model_name'] for row in models
            if is_subscription_model(row['litellm_params']['model'])}
        filtered_fallbacks, _ = filter_fallback_entries(fallbacks, subscription_names)
        fallbacks[:] = filtered_fallbacks
    destinations = configure_variants(client_models, options, fallbacks, variant_targets, variant_clones)

    def model_basename(model):
        return model.rsplit('/', 1)[-1] if isinstance(model, str) else ''

    def validate_limit(alias, role, route):
        limit = route.get('capabilities', {}).get('limit')
        valid = isinstance(limit, dict)
        if valid:
            for key in ('context', 'output'):
                if type(limit.get(key)) is not int or limit[key] <= 0:
                    valid = False
            if 'input' in limit and (type(limit['input']) is not int or limit['input'] <= 0):
                valid = False
        if not valid:
            raise ValueError(f'lead_policy {role} route {alias} requires a valid limit capability')

    classifier_alias = routing.get('classifier') if isinstance(routing, dict) else None
    forbidden_policy_aliases = {'auto', 'work'}
    if classifier_alias:
        forbidden_policy_aliases.add(classifier_alias)

    def validate_policy_route(alias, role, scoped):
        if alias in forbidden_policy_aliases:
            raise ValueError(f'lead_policy {role} route {alias} is not a concrete chat alias')
        if alias not in scoped:
            raise ValueError(f'lead_policy {role} route {alias} is not scoped')
        _, entry = active[alias]
        if subscription_only and is_subscription_model(entry['litellm_params']['model']):
            raise ValueError(f'lead_policy {role} route {alias} cannot use a subscription-only model')
        lead_effort = entry['litellm_params'].get('reasoning_effort')
        for name in destinations[alias]:
            current_route, current_entry = active[name]
            if subscription_only and is_subscription_model(current_entry['litellm_params']['model']):
                continue
            if name != alias and name not in scoped:
                raise ValueError(f'lead_policy {role} fallback {name} is not scoped')
            profile = connected.get(current_route['profile'])
            host = (urlparse(profile['endpoint']).hostname or '').rstrip('.')
            if profile.get('paid') is True or (
                    host not in ('localhost', '127.0.0.1', '::1')
                    and profile.get('paid') is not False):
                raise ValueError(
                    f'lead_policy {role} route {name} requires an explicitly unpaid or local profile')
            if role == 'lead' and current_route.get('capabilities', {}).get('tools') is not True:
                raise ValueError(f'lead_policy {role} route {name} requires tools capability')
            validate_limit(name, role if name == alias else f'{role} fallback', current_route)
            effective_effort = current_entry['litellm_params'].get('reasoning_effort')
            if (model_basename(current_entry['litellm_params']['model']) == LEAD_MODEL
                    and effective_effort != 'medium'):
                raise ValueError(
                    f'lead_policy requires effective medium reasoning effort for {LEAD_MODEL} on {name}')
            if role == 'lead' and name != alias and effective_effort != lead_effort:
                raise ValueError(f'lead_policy lead fallback {name} must honor the lead reasoning effort')

    lead_alias = adviser_alias = None
    separate_provider = False
    if lead_policy is not None:
        if not isinstance(lead_policy, dict):
            raise ValueError('lead_policy must be an object')
        if set(lead_policy) - LEAD_POLICY_FIELDS:
            raise ValueError('lead_policy contains an unknown field')
        if 'separate_provider' in lead_policy:
            separate_provider = lead_policy['separate_provider']
            if type(separate_provider) is not bool:
                raise ValueError('lead_policy separate_provider must be a boolean')
        scoped_models = lead_policy.get('scoped_models')
        if not isinstance(scoped_models, list) or not scoped_models:
            raise ValueError('lead_policy requires a nonempty scoped_models list')
        scoped = set()
        for alias in scoped_models:
            if not isinstance(alias, str) or not alias.strip():
                raise ValueError('lead_policy scoped_models must contain alias strings')
            if any(token in alias for token in ('*', '?', '[', ']')):
                raise ValueError('lead_policy scoped_models must not contain wildcards')
            if not IDENTIFIER.fullmatch(alias):
                raise ValueError(f'lead_policy scoped_models has an invalid alias: {alias}')
            if alias in scoped:
                raise ValueError('lead_policy scoped_models must be distinct aliases')
            scoped.add(alias)
        if classifier_alias in scoped:
            raise ValueError('lead_policy scoped_models cannot include the classifier alias')
        for field in ('lead', 'adviser'):
            if field in lead_policy:
                value = lead_policy[field]
                if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
                    raise ValueError(f'lead_policy {field} must name a configured alias')
        if 'lead' in lead_policy:
            lead_alias = lead_policy['lead']
            if lead_alias not in active:
                raise ValueError(f'lead_policy lead route {lead_alias} is not configured')
            if lead_alias not in scoped:
                raise ValueError(f'lead_policy lead route {lead_alias} is not scoped')
        else:
            configured = [alias for alias, (route, _) in active.items()
                          if model_basename(route['model']) == LEAD_MODEL and alias in scoped]
            at_medium = [alias for alias in configured
                         if active[alias][1]['litellm_params'].get('reasoning_effort') == 'medium']
            if configured and not at_medium:
                raise ValueError(f'lead_policy requires effective medium effort for {LEAD_MODEL}')
            if len(at_medium) > 1:
                raise ValueError(f'lead_policy requires a unique configured {LEAD_MODEL} route at medium')
            if at_medium:
                lead_alias = at_medium[0]
        if lead_alias is not None:
            validate_policy_route(lead_alias, 'lead', scoped)
        if 'adviser' in lead_policy:
            if lead_alias is None:
                raise ValueError('lead_policy adviser requires an authorized lead')
            adviser_alias = lead_policy['adviser']
            if adviser_alias not in active:
                raise ValueError(f'lead_policy adviser route {adviser_alias} is not configured')
            if adviser_alias not in scoped:
                raise ValueError(f'lead_policy adviser route {adviser_alias} is not scoped')
            if adviser_alias == lead_alias:
                raise ValueError('lead_policy adviser must differ from lead')
            validate_policy_route(adviser_alias, 'adviser', scoped)
        elif lead_alias is not None:
            candidates = [alias for alias, (route, _) in active.items()
                          if model_basename(route['model']) == ADVISER_MODEL
                          and alias in scoped and alias != lead_alias]
            eligible = []
            for candidate in candidates:
                try:
                    validate_policy_route(candidate, 'adviser', scoped)
                except ValueError:
                    continue
                eligible.append(candidate)
            if len(eligible) == 1:
                adviser_alias = eligible[0]
        if separate_provider and lead_alias is None:
            raise ValueError('lead_policy separate_provider requires an authorized lead')
        if lead_alias is not None:
            if adviser_alias is not None:
                lead_models = {
                    model_basename(active[name][1]['litellm_params']['model'])
                    for name in destinations[lead_alias]
                }
                adviser_models = {
                    model_basename(active[name][1]['litellm_params']['model'])
                    for name in destinations[adviser_alias]
                }
                if lead_models & adviser_models:
                    raise ValueError(
                        'lead_policy lead and adviser require distinct actual model identities')
            if separate_provider:
                for role, alias in (('lead', lead_alias), ('adviser', adviser_alias)):
                    if alias is not None and set(destinations[alias]) != {alias}:
                        raise ValueError(
                            f'lead_policy separate_provider {role} route {alias} '
                            'cannot use fallback aliases')
            auto_client = client_models.get('auto', {})
            if ('auto' not in scoped
                    or auto_client.get('capabilities', {}).get('tools') is not True):
                raise ValueError('lead_policy requires scoped tool-capable Auto for workers')
    opencode = {
        '$schema': 'https://opencode.ai/config.json',
        'model': 'local-gateway/auto',
        'default_agent': DEFAULT_AGENT,
        'providers': {'local-gateway': {
            'name': 'Local Gateway',
            'env': ['OPENCODE_GATEWAY_KEY'],
            'package': PROVIDER_PACKAGE,
            'settings': {'baseURL': 'http://127.0.0.1:4412/v1', 'apiKey': '{env:OPENCODE_GATEWAY_KEY}'},
            'models': client_models,
        }},
        'policies': [
            {'action': 'provider.use', 'resource': '*', 'effect': 'deny'},
            {'action': 'provider.use', 'resource': 'local-gateway', 'effect': 'allow'},
        ],
    }
    # The client cannot see a gateway-internal fallback. Use the narrowest
    # declared limits reachable from each alias, including helpers and Auto.
    declared = {name: route.get('capabilities', {}).get('limit')
                for name, (route, _) in active.items() if name in client_models}
    if any('limit' in active[name][0].get('capabilities', {}) for name in declared):
        if __package__:
            from .context_budget import apply
        else:
            from context_budget import apply
        opencode = apply(opencode, {
            alias: [declared.get(name) for name in names]
            for alias, names in destinations.items()
        })
    if separate_provider:
        gateway_models = opencode['providers']['local-gateway']['models']
        orchestrator_models = {}
        for alias in (lead_alias,) + ((adviser_alias,) if adviser_alias is not None else ()):
            orchestrator_models[alias] = gateway_models.pop(alias)
        opencode['providers'][ORCHESTRATOR_PROVIDER] = {
            'name': 'Local Orchestrator',
            'env': [ORCHESTRATOR_KEY_ENV],
            'package': PROVIDER_PACKAGE,
            'settings': {
                'baseURL': 'http://127.0.0.1:4412/v1',
                'apiKey': '{env:' + ORCHESTRATOR_KEY_ENV + '}',
            },
            'models': orchestrator_models,
        }
        opencode['policies'].append({
            'action': 'provider.use', 'resource': ORCHESTRATOR_PROVIDER, 'effect': 'allow',
        })
    opencode['agents'] = agents
    if lead_alias is not None:
        provider = ORCHESTRATOR_PROVIDER if separate_provider else 'local-gateway'
        agents[DEFAULT_AGENT]['model'] = provider + '/' + lead_alias
        options = {'routingSignals': True, 'leadModel': provider + '/' + lead_alias}
        if adviser_alias is not None:
            options['adviserModel'] = provider + '/' + adviser_alias
        opencode['plugins'] = [{'package': './plugins/local-routing', 'options': options}]
        register_callbacks(gateway, ['work_routing.task_meter'])
    gateway['general_settings'] = {
        'master_key': 'os.environ/LITELLM_MASTER_KEY',
        'database_url': 'os.environ/DATABASE_URL',
        'store_model_in_db': False,
        'store_prompts_in_spend_logs': False,
    }
    if any(accounts.values()):
        for row in models:
            account = accounts.get(row['model_name'])
            if account:
                alias = row['model_name']
                row['model_info'] = dict(row['model_info'], id=f"stack.{account}.{alias}")
        gateway['router_settings']['num_retries'] = 0
        gateway.setdefault('litellm_settings', {}).setdefault('callbacks', []).append('account_recovery.guard')
    if effort_routing and routing is None:
        register_callbacks(gateway, [EFFORT_CALLBACK, 'work_routing.task_meter'])
    configure_mcp(gateway, opencode, [] if connectors is None else connectors)
    return gateway, opencode


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('output_directory', type=Path)
    parser.add_argument('--recovery', action='store_true')
    parser.add_argument('--no-paid', action='store_true', help='Reject enabled paid routes')
    parser.add_argument('--subscription-only', action='store_true',
                        help='Keep anthropic/claude-* rows but remove them from fallback lists')
    parser.add_argument('--effort-routing', action='store_true',
                        help='Opt in to per-task reasoning effort decisions on resolved deployments')
    args = parser.parse_args()
    data = json.loads(args.input.read_text())
    subscription_only = args.subscription_only
    if 'subscription_only' in data:
        if type(data['subscription_only']) is not bool:
            raise ValueError('subscription_only must be a boolean')
        subscription_only = subscription_only or data['subscription_only']
    effort_routing = args.effort_routing
    if 'effort_routing' in data:
        if type(data['effort_routing']) is not bool:
            raise ValueError('effort_routing must be a boolean')
        effort_routing = effort_routing or data['effort_routing']
    litellm, opencode = generate(data['profiles'], data['routes'], data.get('helpers'),
                                 allow_paid=not args.no_paid, recovery=args.recovery, routing=data.get('routing'), connectors=data.get('connectors'),
                                 subscription_only=subscription_only, effort_routing=effort_routing,
                                 lead_policy=data.get('lead_policy'))
    if data.get('routing') is None:
        print('Fixed profile: auto and work share a static deployment. Set routing for complexity selection.', file=sys.stderr)
    outputs = [('litellm.json', litellm), ('opencode.json', opencode)]
    serialized = [(name, json.dumps(config, indent=2, allow_nan=False) + '\n')
                  for name, config in outputs]
    args.output_directory.mkdir(parents=True, exist_ok=True)
    created = []
    try:
        for name, content in serialized:
            path = args.output_directory / name
            with path.open('x', encoding='utf-8') as output:
                created.append(path)
                output.write(content)
    except OSError:
        for path in created:
            path.unlink()
        raise


if __name__ == '__main__':
    main()
