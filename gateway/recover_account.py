"""After signing in, verify one account through the installed local LiteLLM Auto route."""
import argparse
from http.server import HTTPServer
import os
from pathlib import Path
import secrets
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

from account_recovery import Accounts, DIRECT_GUIDANCE, format_status
from opencode.hosted_probe import OneShotGateway, deployment_verified, invoke


def probe(state, alias, key, binary, endpoint='http://127.0.0.1:4412/v1', *, rehearse=False,
          direct=False):
    route = state.routes.get(alias)
    target = state.aliases.get(alias)
    if not target:
        if route and route['missing_credential']:
            print(DIRECT_GUIDANCE)
        elif route and not route['mapped']:
            print('No recovery account mapping for that configured route. Check its credential and configuration; '
                  'this probe will not change availability.')
        else:
            print('No unavailable account for that configured route, or a recovery probe is already pending.')
        return False
    model = alias if direct else 'auto'
    if rehearse:
        state = state.rehearsal()
        state.fail(target)
    marker = ('rehearsal_' if rehearse else 'recovery_') + secrets.token_hex(16)
    if not state.begin(target, marker):
        print('No unavailable account for that configured route, or a recovery probe is already pending.')
        return False
    observed = None
    try:
        with HTTPServer(('127.0.0.1', 0), OneShotGateway) as gate:
            gate.token = secrets.token_urlsafe(24)
            gate.key, gate.url, gate.model, gate.marker = key, urlsplit(endpoint), model, marker
            gate.recovery_challenge = 'Reply with exactly this token and nothing else: ' + marker
            gate.posts, gate.completed = 0, False
            Thread(target=gate.serve_forever, daemon=True).start()
            probe_args = SimpleNamespace(binary=binary, model=model)
            if route and route['provider'] in ('opencode_go', 'opencode-go'):
                probe_args.output_limit = 1024
            try:
                status = invoke(probe_args, gate)
            finally:
                gate.shutdown()
            if status == 0 and deployment_verified(gate, target):
                observed = gate.deployment_id
    finally:
        restored = state.finish(target, marker, observed)
    return restored


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('alias', nargs='?', help='Configured upstream route expected from Auto')
    parser.add_argument('--status', action='store_true',
                        help='Show safe local recovery status by provider and alias without network or credentials')
    parser.add_argument('--rehearse', action='store_true', help='Use an isolated synthetic outage')
    parser.add_argument('--direct', action='store_true',
                        help='Probe the exact mapped alias instead of Auto using the same scoped key')
    parser.add_argument('--binary', default=str(Path.home() / '.local/bin/opencode'))
    args = parser.parse_args()
    if not args.status and not args.alias:
        parser.error('Supply a route alias, or use --status to show local recovery status')
    runtime = Path(__file__).resolve().parent / 'runtime'
    if not (runtime / 'profile-litellm.json').is_file():
        parser.error('No generated profile installed')
    state = Accounts(runtime)
    if args.status:
        rows = state.status(args.alias)
        if args.alias and not rows:
            parser.error('No configured active route for that alias')
        print(format_status(rows))
    else:
        key = os.environ.get('OPENCODE_GATEWAY_KEY')
        if not key:
            parser.error('Set OPENCODE_GATEWAY_KEY to the scoped gateway key')
        if not probe(state, args.alias, key, args.binary, rehearse=args.rehearse, direct=args.direct):
            raise SystemExit('Recovery unconfirmed. Check login and Auto routing.')
        print('Verified isolated recovery.' if args.rehearse else
              'Verified login and restored account availability.')
