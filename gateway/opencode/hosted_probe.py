#!/usr/bin/env python3
"""Explicit, billable smoke test through an existing OpenAI-compatible gateway."""
import argparse
from http.client import HTTPConnection, HTTPSConnection, HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
from threading import Thread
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


def _recovery_content_matches(content, challenge):
    if not isinstance(content, str):
        return False
    if content == challenge:
        return True
    if not content.startswith(challenge):
        return False
    boundary = content[len(challenge):len(challenge) + 1]
    return bool(boundary) and not (boundary.isalnum() or boundary == '_')


def _recovery_relay_payload(payload, challenge, model):
    """Build the exact recovery challenge request or refuse the client request."""
    if not isinstance(payload, dict) or payload.get('model') != model:
        return None
    if payload.get('tools') or payload.get('functions') or payload.get('tool_choice'):
        return None
    messages = payload.get('messages')
    if not isinstance(messages, list) or not messages:
        return None
    users = 0
    for message in messages:
        if not isinstance(message, dict):
            return None
        if (message.get('tool_calls') or message.get('function_call')
                or message.get('tool_call_id')):
            return None
        role = message.get('role')
        if role == 'system':
            continue
        if role != 'user':
            return None
        users += 1
        if users > 1 or not _recovery_content_matches(message.get('content'), challenge):
            return None
    if users != 1:
        return None
    return {'model': model, 'messages': [{'role': 'user', 'content': challenge}], 'stream': True}


class OneShotGateway(BaseHTTPRequestHandler):
    """Serialize probe calls and forward only the authenticated synthetic request."""

    def log_message(self, *args):
        pass

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def forward_error(self, response):
        return self.send_error(403)

    def do_POST(self):
        gate = self.server
        mini = getattr(gate, 'mini_prompt', None)
        recovery_challenge = getattr(gate, 'recovery_challenge', None)
        if not mini:
            gate.posts += 1
        if self.path != '/v1/chat/completions' or (not mini and gate.posts != 1):
            return self.send_error(403)
        if self.headers.get('Authorization') != 'Bearer ' + gate.token:
            return self.send_error(403)
        try:
            size = int(self.headers['Content-Length'])
            if not 0 < size <= 1_000_000:
                return self.send_error(400)
            body = self.rfile.read(size)
            payload = json.loads(body)
            if payload.get('model') != gate.model or gate.marker not in body.decode():
                return self.send_error(403)
            if recovery_challenge:
                if mini:
                    return self.send_error(403)
                relayed = _recovery_relay_payload(payload, recovery_challenge, gate.model)
                if relayed is None:
                    return self.send_error(403)
                body = json.dumps(relayed).encode()
            elif mini:
                # A title request can quote the prompt. Only forward the
                # single exact user turn, and reject all background calls.
                users = [m.get('content') for m in payload.get('messages', []) if m.get('role') == 'user']
                if users != [mini]:
                    return self.send_error(403)
                gate.posts += 1
                if gate.posts != 1:
                    return self.send_error(403)
                if payload.get('n', 1) != 1 or ('max_tokens' in payload and 'max_completion_tokens' in payload):
                    return self.send_error(400)
                limit = 'max_tokens' if 'max_tokens' in payload else 'max_completion_tokens'
                payload[limit] = min(int(payload.get(limit, 256)), 256)
                body = json.dumps(payload).encode()
        except (ValueError, TypeError, AttributeError):
            return self.send_error(400)
        url = gate.url
        connect = HTTPSConnection if url.scheme == 'https' else HTTPConnection
        upstream = connect(url.hostname, url.port, timeout=60)
        try:
            headers = {'Authorization': 'Bearer ' + gate.key, 'Content-Type': 'application/json',
                       'Accept': 'text/event-stream'}
            # LiteLLM derives upstream affinity from x-session-id. Preserve
            # the adapter's session headers without copying arbitrary credentials.
            for name in ('x-session-id', 'x-session-affinity', 'x-opencode-session', 'x-opencode-session-id'):
                if value := self.headers.get(name):
                    headers[name] = value
            upstream.request('POST', url.path.rstrip('/') + '/chat/completions', body, headers)
            response = upstream.getresponse()
            if response.status != 200:
                print(f'Gateway rejected probe (HTTP {response.status})')
                return self.forward_error(response)
            self.send_response(200)
            self.send_header('Content-Type', response.getheader('Content-Type', 'text/event-stream'))
            self.end_headers()
            while chunk := response.read1(65536):
                self.wfile.write(chunk)
            gate.deployment_id = response.getheader("x-litellm-model-id")
            gate.completed = True
        except (HTTPException, OSError):
            print('Gateway transport failed')
            gate.completed = False
        finally:
            upstream.close()


def deployment_verified(gate, expected):
    """Only a complete single response with exact gateway attribution qualifies."""
    return (gate.posts == 1 and gate.completed and isinstance(expected, str)
            and bool(expected.strip()) and "," not in expected
            and getattr(gate, "deployment_id", None) == expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--endpoint', required=True, help='Gateway OpenAI-compatible base URL')
    parser.add_argument('--model', required=True, help='Gateway model identifier')
    parser.add_argument('--expect-deployment', help='Require this LiteLLM deployment ID as well as the exact reply')
    parser.add_argument('--key-env', required=True, help='Environment variable holding gateway key')
    parser.add_argument('--binary', default=str(Path.home() / '.local/bin/opencode'))
    args = parser.parse_args()
    if args.expect_deployment is not None and (
            not args.expect_deployment.strip() or ',' in args.expect_deployment
            or args.expect_deployment != args.expect_deployment.strip()):
        parser.error('Expected one nonempty deployment identifier')
    url = urlsplit(args.endpoint)
    if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
        parser.error('endpoint must be an HTTP(S) URL without credentials')
    if url.query or url.fragment or (url.scheme == 'http' and url.hostname not in ('127.0.0.1', '::1', 'localhost')):
        parser.error('Use HTTPS or loopback HTTP, without query parameters or fragments')
    key = os.environ.get(args.key_env)
    if not key:
        parser.error('selected key environment variable is empty or missing')
    marker = 'probe_' + secrets.token_hex(6)
    with HTTPServer(('127.0.0.1', 0), OneShotGateway) as gate:
        gate.token = secrets.token_urlsafe(24)
        gate.key, gate.url, gate.model, gate.marker = key, url, args.model, marker
        gate.posts, gate.completed = 0, False
        Thread(target=gate.serve_forever, daemon=True).start()
        try:
            status = invoke(args, gate)
        finally:
            gate.shutdown()
        if gate.posts != 1 or not gate.completed:
            print(f'Expected one completed inference request, observed {gate.posts} POSTs.')
            return 1
        if status == 0 and args.expect_deployment is not None:
            if not deployment_verified(gate, args.expect_deployment):
                print("The route replied but the requested deployment was not verified.")
                return 1
            print("Verified the expected LiteLLM deployment.")
        if status == 0:
            print('Verified one exact OpenCode response for route:', args.model)
        return status


def invoke(args, gate):
    marker = gate.marker
    output_limit = getattr(args, 'output_limit', 256)
    config = {'model': 'probe/' + args.model, 'permissions': [{'action': '*', 'resource': '*', 'effect': 'deny'}],
              'providers': {'probe': {
        'name': 'Probe gateway', 'package': '@opencode/ai/providers/openai-compatible',
        'settings': {'baseURL': f'http://127.0.0.1:{gate.server_port}/v1', 'apiKey': '{env:PROBE_GATEWAY_KEY}'},
        'models': {args.model: {'name': args.model, 'limit': {'context': 65536, 'output': output_limit},
                               'capabilities': {'tools': False, 'input': ['text'], 'output': ['text']}}}}}}
    with tempfile.TemporaryDirectory(prefix='opencode-hosted-probe-') as tmp:
        root = Path(tmp)
        for part in ('home', 'config/opencode', 'data', 'cache', 'state', 'project'):
            (root / part).mkdir(parents=True)
        (root / 'config/opencode/opencode.json').write_text(json.dumps(config))
        env = {'PATH': os.environ.get('PATH', ''), 'HOME': str(root / 'home'), 'PROBE_GATEWAY_KEY': gate.token}
        env['OPENCODE_DISABLE_FREE_MODELS'] = '1'
        env['OPENCODE_DISABLE_MODELS_FETCH'] = '1'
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
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
