"""After signing in, verify one account through the installed local LiteLLM Auto route."""
import argparse
from http.server import HTTPServer
import os
from pathlib import Path
import secrets
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

from account_recovery import Accounts
from opencode.hosted_probe import OneShotGateway, deployment_verified, invoke


def probe(state, alias, key, binary, endpoint='http://127.0.0.1:4412/v1', *, rehearse=False):
    target = state.aliases.get(alias)
    if rehearse and target:
        state = state.rehearsal()
        state.fail(target)
    marker = ('rehearsal_' if rehearse else 'recovery_') + secrets.token_hex(16)
    if not target or not state.begin(target, marker):
        print('No unavailable account for that configured route, or a recovery probe is already pending.')
        return False
    observed = None
    try:
        with HTTPServer(('127.0.0.1', 0), OneShotGateway) as gate:
            gate.token = secrets.token_urlsafe(24)
            gate.key, gate.url, gate.model, gate.marker = key, urlsplit(endpoint), 'auto', marker
            gate.posts, gate.completed = 0, False
            Thread(target=gate.serve_forever, daemon=True).start()
            try:
                status = invoke(SimpleNamespace(binary=binary, model='auto'), gate)
            finally:
                gate.shutdown()
            if status == 0 and deployment_verified(gate, target):
                observed = gate.deployment_id
    finally:
        restored = state.finish(target, marker, observed)
    return restored


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('alias', help='Configured upstream route expected from Auto')
    parser.add_argument('--rehearse', action='store_true', help='Use an isolated synthetic outage')
    parser.add_argument('--binary', default=str(Path.home() / '.local/bin/opencode'))
    args = parser.parse_args()
    key = os.environ.get('OPENCODE_GATEWAY_KEY')
    if not key:
        parser.error('Set OPENCODE_GATEWAY_KEY to the scoped gateway key')
    runtime = Path(__file__).resolve().parent / 'runtime'
    if not (runtime / 'profile-litellm.json').is_file():
        parser.error('No generated profile installed')
    if not probe(Accounts(runtime), args.alias, key, args.binary, rehearse=args.rehearse):
        raise SystemExit('Recovery unconfirmed. Check login and Auto routing.')
    print('Verified isolated recovery.' if args.rehearse else 'Verified login and restored account availability.')
