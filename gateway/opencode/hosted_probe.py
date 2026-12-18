#!/usr/bin/env python3
"""Explicit, billable smoke test through an existing OpenAI-compatible gateway."""
import argparse
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
from urllib.parse import urlsplit


def verified(output, marker):
    try:
        events = [json.loads(line) for line in output.splitlines() if line.strip()]
        words = ''.join(e['part']['text'] for e in events if e['type'] == 'text')
        return (words.strip() == marker and events[-1]['type'] == 'step_finish'
                and events[-1]['part']['reason'] == 'stop'
                and all(e['type'] in ('step_start', 'text', 'step_finish') for e in events))
    except (ValueError, KeyError, TypeError, IndexError):
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', required=True, help='Gateway OpenAI-compatible base URL')
    parser.add_argument('--model', required=True, help='Gateway model identifier')
    parser.add_argument('--key-env', required=True, help='Environment variable holding gateway key')
    parser.add_argument('--binary', default=str(Path.home() / '.local/bin/opencode'))
    args = parser.parse_args()
    url = urlsplit(args.endpoint)
    if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
        parser.error('endpoint must be an HTTP(S) URL without credentials')
    if url.query or url.fragment or (url.scheme == 'http' and url.hostname not in ('127.0.0.1', '::1', 'localhost')):
        parser.error('Use HTTPS or loopback HTTP, without query parameters or fragments')
    key = os.environ.get(args.key_env)
    if not key:
        parser.error('selected key environment variable is empty or missing')
    marker = 'probe_' + secrets.token_hex(6)
    config = {'model': 'probe/' + args.model, 'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'}],
              'providers': {'probe': {
        'name': 'Probe gateway', 'package': '@opencode/ai/providers/openai-compatible',
        'settings': {'baseURL': args.endpoint, 'apiKey': '{env:PROBE_GATEWAY_KEY}'},
        'models': {args.model: {'name': args.model, 'limit': {'context': 65536, 'output': 256},
                               'capabilities': {'tools': False, 'input': ['text'], 'output': ['text']}}}}}}
    with tempfile.TemporaryDirectory(prefix='opencode-hosted-probe-') as tmp:
        root = Path(tmp)
        for part in ('home', 'config/opencode', 'data', 'cache', 'state', 'project'):
            (root / part).mkdir(parents=True)
        (root / 'config/opencode/opencode.json').write_text(json.dumps(config))
        env = {'PATH': os.environ.get('PATH', ''), 'HOME': str(root / 'home'), 'PROBE_GATEWAY_KEY': key}
        env['OPENCODE_CONFIG'] = str(root / 'config/opencode/opencode.json')
        env.update({f'XDG_{name.upper()}_HOME': str(root / name) for name in ('config', 'data', 'cache', 'state')})
        try:
            result = subprocess.run([args.binary, 'run', '--standalone', '--format', 'json',
                                     '--title', 'Synthetic hosted check', '--model', 'probe/' + args.model,
                                     'Reply with exactly this token and nothing else: ' + marker],
                                    cwd=root / 'project', env=env, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print('Hosted probe could not complete:', type(exc).__name__)
            return 1
        if result.returncode != 0 or not verified(result.stdout, marker):
            print('Hosted probe failed: CLI returned nonzero or response omitted the unique marker.')
            return 1
        print('OpenCode verified an exact reply for the selected route:', args.model)
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
