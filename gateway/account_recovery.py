"""Local state shared by the profile gateway and the explicit post-login probe."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
from time import time_ns

from litellm import AuthenticationError, CallerCredentialAuthenticationError, ServiceUnavailableError
from litellm.integrations.custom_logger import CustomLogger
from litellm.llms.chatgpt.common_utils import GetAccessTokenError, RefreshAccessTokenError
from recovery_evidence import TrustedEvidence, Outcome, recovery_confirmed

TTL = 120_000_000_000


class Accounts:
    def __init__(self, runtime):
        config = json.loads((runtime / 'profile-litellm.json').read_text())
        self.accounts = {}
        self.aliases = {}
        for row in config['model_list']:
            deployment = row.get('model_info', {}).get('id', '')
            if deployment.startswith('stack.'):
                _, account, alias = deployment.split('.', 2)
                if alias != row['model_name'] or alias in self.aliases or not account:
                    raise ValueError('Ambiguous account mapping')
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
        users = [m.get('content') for m in messages if m.get('role') == 'user']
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
        if not row or not recovery_confirmed(evidence, account_id=account, deployment_id=deployment,
                                             attempt_id=marker, login_at=row[0], now=now, max_age=TTL):
            self.query('UPDATE unavailable SET marker=NULL WHERE account=? AND marker=?', (account, marker))
            return False
        return bool(self.query('DELETE FROM unavailable WHERE account=? AND marker=? RETURNING account',
                               (account, marker)))


def login_failed(error):
    """Only typed provider failures, including the proxy's wrapped OAuth 401."""
    seen = set()
    while isinstance(error, BaseException) and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, CallerCredentialAuthenticationError):
            return False
        if isinstance(error, AuthenticationError):
            return True
        if isinstance(error, (GetAccessTokenError, RefreshAccessTokenError)) and error.status_code == 401:
            return True
        error = error.__cause__ or error.__context__
    return False


class Guard(CustomLogger):
    def __init__(self, accounts):
        super().__init__()
        self.state = accounts

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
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

    async def async_post_call_failure_deployment_hook(self, request_data, exception, call_type, **kwargs):
        deployment = (request_data.get('model_info') or {}).get('id')
        if deployment in self.state.accounts and login_failed(exception):
            self.state.fail(deployment)

    async def async_pre_call_deployment_hook(self, kwargs, call_type):
        deployment = (kwargs.get('model_info') or {}).get('id')
        if deployment not in self.state.accounts:
            return
        messages = kwargs.get('messages') or []
        if not self.state.allowed(deployment, messages):
            raise ServiceUnavailableError(message='Provider login required. Reauthenticate and run recover_account.py.',
                                          llm_provider='openai', model=kwargs.get('model'))
        # Never grant access from a rehearsal. The normal guard above runs first.
        if any(isinstance(m.get('content'), str) and m['content'].startswith(
                'Reply with exactly this token and nothing else: rehearsal_') for m in messages):
            self.state.rehearsal().allowed(deployment, messages)


if 'STACK_RECOVERY_DIR' in os.environ:
    guard = Guard(Accounts(Path(os.environ['STACK_RECOVERY_DIR'])))
