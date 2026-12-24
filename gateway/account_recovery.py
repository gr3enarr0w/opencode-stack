"""Local state shared by the profile gateway and the explicit post-login probe."""
from collections.abc import Mapping
from contextlib import closing
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3
from time import time_ns

from litellm import (
    AuthenticationError, BadRequestError, CallerCredentialAuthenticationError, RateLimitError, ServiceUnavailableError,
)
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.chatgpt.common_utils import GetAccessTokenError, RefreshAccessTokenError
from litellm.proxy._types import ProxyException
from recovery_evidence import TrustedEvidence, Outcome, recovery_confirmed

TTL = 120_000_000_000
NO_ROUTE = ('No permitted route completed this request. A provider credential needs attention. '
            'Reauthenticate outside the gateway, then run recover_account.py to check recovery.')
DIRECT_GUIDANCE = ('Native Claude Code sign-in cannot supply direct anthropic/* credentials. For a '
                   'subscription-only user, run claude auth status, sign in with claude auth login if needed, '
                   'and use claude separately. Only configured fallbacks can be used when available; run '
                   'recover_account.py --status to check recovery.')
DIRECT_CREDENTIAL = 'No permitted route completed this request. ' + DIRECT_GUIDANCE
UNMAPPED_CREDENTIAL = ('No permitted route completed this request. A configured route is not mapped to a '
                       'recovery account. Check its gateway credential or use a permitted configured fallback, '
                       'then run recover_account.py --status.')
NO_ROUTE_STATUS = 424
_NO_ROUTE_TYPE = 'account_recovery_required'


def format_status(rows):
    """Format local operator status without routes hidden behind account names."""
    if not rows:
        return 'No matching configured routes.'
    lines = []
    for row in rows:
        lines.append(f"{row['alias']} (provider: {row['provider']}): {row['status']}")
        lines.append(f"  {row['guidance']}")
    return '\n'.join(lines)


class Accounts:
    def __init__(self, runtime):
        config = json.loads((runtime / 'profile-litellm.json').read_text())
        self.accounts = {}
        self.aliases = {}
        self.routes = {}
        self.lookup = {}
        self._mapped_routes = {}
        owners = {}

        def register(key, route):
            if not isinstance(key, str) or not key:
                return
            if key in self.lookup:
                if self.lookup[key] is not route:
                    self.lookup[key] = None
            else:
                self.lookup[key] = route

        for row in config['model_list']:
            params = row.get('litellm_params') or {}
            if not isinstance(params, Mapping):
                params = {}
            model = params.get('model', '')
            provider = model.split('/', 1)[0] if isinstance(model, str) and '/' in model else ''
            info = row.get('model_info') or {}
            deployment = info.get('id', '') if isinstance(info, Mapping) else ''
            mapped = isinstance(deployment, str) and deployment.startswith('stack.')
            if not mapped:
                alias = row.get('model_name')
                if not isinstance(alias, str) or not alias:
                    continue
                missing = provider == 'anthropic' and not params.get('api_key')
                route = {
                    'alias': alias,
                    'provider': provider,
                    'deployment': deployment if isinstance(deployment, str) and deployment else None,
                    'mapped': False,
                    'account': None,
                    'missing_credential': missing,
                }
                if alias in self.routes:
                    self.lookup[alias] = None
                    continue
                self.routes[alias] = route
                register(alias, route)
                register(route['deployment'], route)
                register(model, route)
                continue
            parts = deployment.split('.', 2)
            if len(parts) != 3:
                raise ValueError('Ambiguous account mapping')
            _, account, alias = parts
            if alias != row['model_name'] or alias in self.aliases or not account or not alias:
                raise ValueError('Ambiguous account mapping')
            credential = params.get('api_key')
            if model.startswith('chatgpt/'):
                slots = [('oauth', 'chatgpt')]
            elif credential:
                slots = [('key', credential)]
                if credential.startswith('os.environ/'):
                    slots = [('env', credential)]
                    value = os.environ.get(credential.removeprefix('os.environ/'))
                    if value:
                        slots.append(('key', value))
            else:
                slots = []
            # Different env references can resolve to the same credential after rotation.
            # Use these values only for validation; persist state under the configured account ID.
            if any(owners.setdefault(slot, account) != account for slot in slots):
                raise ValueError('Ambiguous credential ownership across accounts')
            route = {
                'alias': alias,
                'provider': provider,
                'deployment': deployment,
                'mapped': True,
                'account': account,
                'missing_credential': provider == 'anthropic' and not credential,
            }
            self.accounts[deployment] = account
            self.aliases[alias] = deployment
            self.routes[alias] = route
            self._mapped_routes[deployment] = route
            register(deployment, route)
            register(alias, route)
        self.path = runtime / 'account-recovery.sqlite'
        self.initialize()

    def route_for(self, request_data):
        if not isinstance(request_data, Mapping):
            return None
        info = request_data.get('model_info')
        deployment = info.get('id') if isinstance(info, Mapping) else None
        # Mapped accounts resolve only by their exact deployment ID, never by alias or model name.
        if isinstance(deployment, str) and deployment in self._mapped_routes:
            return self._mapped_routes[deployment]
        candidates = []
        if isinstance(deployment, str):
            candidates.append(deployment)
        candidates.extend((request_data.get('model_name'), request_data.get('model')))
        params = request_data.get('litellm_params')
        if isinstance(params, Mapping):
            candidates.append(params.get('model'))
        for key in candidates:
            if isinstance(key, str) and key in self.lookup:
                route = self.lookup[key]
                if route is not None and not route['mapped']:
                    return route
        return None

    def status(self, alias=None):
        """Safe local guidance for every active route; no network or raw errors."""
        rows = []
        for name, route in self.routes.items():
            if alias is not None and name != alias:
                continue
            if route['missing_credential']:
                state = 'missing_direct_credential'
                guidance = DIRECT_GUIDANCE
            elif not route['mapped']:
                state = 'unmapped'
                guidance = ('This active route has no recovery account mapping. Check its gateway credential '
                            'and configuration; it is not automatically blocked or restored. Use a permitted '
                            'configured fallback where available.')
            else:
                row = self.query('SELECT target, marker FROM unavailable WHERE account=?',
                                 (route['account'],))
                if row:
                    state = 'credential_rejected_or_expired'
                    if route['provider'] == 'chatgpt':
                        guidance = (
                            'The account credential was rejected or expired; only this account is blocked. '
                            'Refresh the local ChatGPT credential without printing the token by running '
                            'runtime/litellm-venv/bin/python -c "from litellm.llms.chatgpt.authenticator '
                            'import Authenticator; Authenticator().get_access_token()" then reload the '
                            'gateway if needed. Run recover_account.py --status and retry this account with '
                            f'recover_account.py {name}. Other accounts and permitted configured fallbacks '
                            'remain usable.')
                    elif route['provider'] in ('opencode_go', 'opencode-go'):
                        guidance = (
                            'The account credential was rejected or expired; only this account is blocked. '
                            'Update the Go credential in macOS Keychain, then reload the gateway. Run '
                            'recover_account.py --status and retry this account with its scoped Go alias: '
                            f'recover_account.py --direct {name}. Other accounts and permitted configured '
                            'fallbacks remain usable.')
                    else:
                        guidance = (
                            'The account credential was rejected or expired; only this account is blocked. '
                            'Reauthenticate outside the gateway, run recover_account.py --status, then run '
                            f'recover_account.py {name} to verify the exact deployment. Other accounts and '
                            'permitted configured fallbacks remain usable.')
                    if row[1]:
                        guidance += ' A recovery probe is pending; wait for it to complete or expire.'
                else:
                    state = 'not_blocked'
                    guidance = ('No local credential block is recorded. An invalid caller key is a caller '
                                'error; a 429, 5xx or timeout is an outage, not a credential failure. Wait and '
                                'use permitted configured fallbacks; do not reauthenticate for an outage.')
            rows.append({'alias': name, 'provider': route['provider'], 'status': state,
                         'mapped': route['mapped'], 'guidance': guidance})
        return rows

    def initialize(self):
        self.path.touch(mode=0o600, exist_ok=True)
        self.query('CREATE TABLE IF NOT EXISTS unavailable '
                   '(account TEXT PRIMARY KEY, target TEXT, marker TEXT, started INTEGER, claimed INTEGER)')

    def rehearsal(self):
        # Separate storage prevents a simulated outage from blocking other callers.
        import copy
        trial = copy.copy(self)
        trial.path = self.path.with_name('rehearsal.sqlite')
        trial.initialize()
        return trial

    def query(self, sql, args=()):
        with closing(sqlite3.connect(self.path)) as db, db:
            return db.execute(sql, args).fetchone()

    def fail(self, deployment):
        self.query('INSERT OR REPLACE INTO unavailable(account) VALUES (?)',
                   (self.accounts[deployment],))

    def begin(self, deployment, marker):
        now = time_ns()
        return self.query('UPDATE unavailable SET target=?, marker=?, started=?, claimed=0 '
                          'WHERE account=? AND (marker IS NULL OR started<?) RETURNING started',
                          (deployment, marker, now, self.accounts[deployment], now-TTL))

    def allowed(self, deployment, messages):
        account = self.accounts[deployment]
        if not self.query('SELECT 1 FROM unavailable WHERE account=?', (account,)):
            return True
        users = [m.get('content') for m in messages if isinstance(m, Mapping) and m.get('role') == 'user']
        if len(users) != 1 or not isinstance(users[0], str):
            return False
        return bool(self.query("UPDATE unavailable SET claimed=1 WHERE account=? AND target=? "
                               "AND claimed=0 AND started>=? AND ?='Reply with exactly this token and nothing else: ' || marker "
                               "RETURNING account", (account, deployment, time_ns()-TTL, users[0])))

    def finish(self, deployment, marker, observed):
        account = self.accounts[deployment]
        row = self.query('SELECT started FROM unavailable WHERE account=? AND target=? AND marker=? AND claimed=1',
                         (account, deployment, marker))
        now = time_ns()
        evidence = TrustedEvidence(self.accounts.get(observed), observed, marker, now, Outcome.SUCCESS)
        if not row or not now - TTL <= row[0] <= now or not recovery_confirmed(
            evidence, account_id=account, deployment_id=deployment,
            attempt_id=marker, login_at=row[0], now=now, max_age=TTL,
        ):
            self.query('UPDATE unavailable SET marker=NULL WHERE account=? AND target=? AND marker=?',
                       (account, deployment, marker))
            return False
        return bool(self.query('DELETE FROM unavailable WHERE account=? AND target=? AND marker=? '
                               'AND started=? AND claimed=1 RETURNING account',
                               (account, deployment, marker, row[0])))


def login_failed(error):
    """Only typed provider failures, including the proxy's wrapped OAuth 401."""
    seen = set()
    oauth_only = False
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (CallerCredentialAuthenticationError, RateLimitError, ServiceUnavailableError,
                              TimeoutError, ConnectionError)):
            return False
        if isinstance(error, AuthenticationError):
            return not oauth_only and error.status_code == 401
        if isinstance(error, (GetAccessTokenError, RefreshAccessTokenError)):
            return error.status_code == 401
        # LiteLLM can translate a ChatGPT OAuth failure into a BadRequestError.
        # An ordinary 400 is not provider auth, even with a generic 401 in its chain.
        oauth_only |= isinstance(error, BadRequestError)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return False


class Guard(CustomLogger):
    def __init__(self, accounts):
        super().__init__()
        self.state = accounts
        self._credential_failure = ContextVar('recovery_credential_failure', default=None)

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        # Deployment attempts can run in child tasks. Share only a request-local flag.
        self._credential_failure.set([])
        messages = data.get('messages')
        if isinstance(messages, list) and any(
            isinstance(message, Mapping) and (
                message.get('role') in ('tool', 'function')
                or message.get('tool_calls') or message.get('function_call')
            )
            for message in messages
        ):
            # Set the router's per-request option before it selects a deployment.
            # The initial call stays eligible, but even an unmapped fallback cannot replay it.
            return {**data, 'disable_fallbacks': True}

    def _note_credential_failure(self, error, kind='account'):
        # The router can hand the original attempt error back across task boundaries.
        error._stack_recovery_required = True
        error._stack_recovery_kind = kind
        failures = self._credential_failure.get()
        if failures is not None and kind not in failures:
            failures.append(kind)

    async def async_post_call_failure_deployment_hook(self, request_data, exception, call_type, **kwargs):
        route = self.state.route_for(request_data)
        if route and login_failed(exception):
            if route['mapped']:
                self.state.fail(route['deployment'])
                self._note_credential_failure(exception, 'account')
            elif route['missing_credential']:
                self._note_credential_failure(exception, 'direct')
            else:
                self._note_credential_failure(exception, 'unmapped')

    async def async_post_call_failure_hook(self, request_data, original_exception, user_api_key_dict,
                                           traceback_str=None):
        failed = self._credential_failure.get()
        self._credential_failure.set(None)
        marked = vars(original_exception).pop('_stack_recovery_required', False)
        marked_kind = vars(original_exception).pop('_stack_recovery_kind', 'account')
        kinds = set(failed or ())
        if marked:
            kinds.add(marked_kind or 'account')
        if not (failed or marked) or isinstance(original_exception, CallerCredentialAuthenticationError):
            return
        if isinstance(original_exception, BadRequestError) and not (marked or login_failed(original_exception)):
            return
        if 'account' in kinds:
            message = NO_ROUTE
        elif 'direct' in kinds:
            message = DIRECT_CREDENTIAL
        else:
            message = UNMAPPED_CREDENTIAL

        # Some LiteLLM paths serialize the original exception even if the hook raises.
        # Sanitize it here, after routing has finished, not on individual attempts.
        original_exception.args = (message,)
        original_exception.message = original_exception.detail = message
        original_exception.type = _NO_ROUTE_TYPE
        original_exception.param = None
        original_exception.status_code = original_exception.code = NO_ROUTE_STATUS
        original_exception.body = {'message': message, 'type': _NO_ROUTE_TYPE}
        original_exception.headers = {}
        # Keep an OpenAI error envelope and avoid OpenCode's generic 401/403 UI.
        raise ProxyException(message=message, type=_NO_ROUTE_TYPE, param=None,
                             code=NO_ROUTE_STATUS) from None

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        route = self.state.route_for(kwargs)
        if not route or not route['mapped']:
            return
        deployment = route['deployment']
        messages = kwargs.get('messages') or []
        if not self.state.allowed(deployment, messages):
            error = ServiceUnavailableError(message=NO_ROUTE, llm_provider='openai', model='')
            self._note_credential_failure(error)
            raise error
        # Never grant access from a rehearsal. The normal guard above runs first.
        if any(isinstance(m, Mapping) and isinstance(m.get('content'), str) and m['content'].startswith(
                'Reply with exactly this token and nothing else: rehearsal_') for m in messages):
            self.state.rehearsal().allowed(deployment, messages)


if 'STACK_RECOVERY_DIR' in os.environ:
    guard = Guard(Accounts(Path(os.environ['STACK_RECOVERY_DIR'])))
