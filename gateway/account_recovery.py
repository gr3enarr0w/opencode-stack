"""Local state shared by the profile gateway and the explicit post-login probe."""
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
NO_ROUTE_STATUS = 424
_NO_ROUTE_TYPE = 'account_recovery_required'


class Accounts:
    def __init__(self, runtime):
        config = json.loads((runtime / 'profile-litellm.json').read_text())
        self.accounts = {}
        self.aliases = {}
        owners = {}
        for row in config['model_list']:
            deployment = (row.get('model_info') or {}).get('id', '')
            if not isinstance(deployment, str) or not deployment.startswith('stack.'):
                continue
            parts = deployment.split('.', 2)
            if len(parts) != 3:
                raise ValueError('Ambiguous account mapping')
            _, account, alias = parts
            if alias != row['model_name'] or alias in self.aliases or not account or not alias:
                raise ValueError('Ambiguous account mapping')
            params = row.get('litellm_params', {})
            credential = params.get('api_key')
            if params.get('model', '').startswith('chatgpt/'):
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
            self.accounts[deployment] = account
            self.aliases[alias] = deployment
        self.path = runtime / 'account-recovery.sqlite'
        self.initialize()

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
        users = [m.get('content') for m in messages if isinstance(m, dict) and m.get('role') == 'user']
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
            isinstance(message, dict) and (
                message.get('role') in ('tool', 'function')
                or message.get('tool_calls') or message.get('function_call')
            )
            for message in messages
        ):
            # Set the router's per-request option before it selects a deployment.
            # The initial call stays eligible, but even an unmapped fallback cannot replay it.
            return {**data, 'disable_fallbacks': True}

    def _note_credential_failure(self, error):
        # The router can hand the original attempt error back across task boundaries.
        error._stack_recovery_required = True
        failures = self._credential_failure.get()
        if failures is not None and not failures:
            failures.append(True)

    async def async_post_call_failure_deployment_hook(self, request_data, exception, call_type, **kwargs):
        deployment = (request_data.get('model_info') or {}).get('id')
        if deployment in self.state.accounts and login_failed(exception):
            self.state.fail(deployment)
            self._note_credential_failure(exception)

    async def async_post_call_failure_hook(self, request_data, original_exception, user_api_key_dict,
                                           traceback_str=None):
        failed = self._credential_failure.get()
        self._credential_failure.set(None)
        marked = vars(original_exception).pop('_stack_recovery_required', False)
        if not (failed or marked) or isinstance(original_exception, CallerCredentialAuthenticationError):
            return
        if isinstance(original_exception, BadRequestError) and not (marked or login_failed(original_exception)):
            return

        # Some LiteLLM paths serialize the original exception even if the hook raises.
        # Sanitize it here, after routing has finished, not on individual attempts.
        original_exception.args = (NO_ROUTE,)
        original_exception.message = original_exception.detail = NO_ROUTE
        original_exception.type = _NO_ROUTE_TYPE
        original_exception.param = None
        original_exception.status_code = original_exception.code = NO_ROUTE_STATUS
        original_exception.body = {'message': NO_ROUTE, 'type': _NO_ROUTE_TYPE}
        original_exception.headers = {}
        # Keep an OpenAI error envelope and avoid OpenCode's generic 401/403 UI.
        raise ProxyException(message=NO_ROUTE, type=_NO_ROUTE_TYPE, param=None,
                             code=NO_ROUTE_STATUS) from None

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        deployment = (kwargs.get('model_info') or {}).get('id')
        if deployment not in self.state.accounts:
            return
        messages = kwargs.get('messages') or []
        if not self.state.allowed(deployment, messages):
            error = ServiceUnavailableError(message=NO_ROUTE, llm_provider='openai', model='')
            self._note_credential_failure(error)
            raise error
        # Never grant access from a rehearsal. The normal guard above runs first.
        if any(isinstance(m, dict) and isinstance(m.get('content'), str) and m['content'].startswith(
                'Reply with exactly this token and nothing else: rehearsal_') for m in messages):
            self.state.rehearsal().allowed(deployment, messages)


if 'STACK_RECOVERY_DIR' in os.environ:
    guard = Guard(Accounts(Path(os.environ['STACK_RECOVERY_DIR'])))
