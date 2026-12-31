"""Capability-gated access to OpenCode's native jobs and PTY stream."""
import argparse
import base64
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


class Unsupported(RuntimeError):
    pass


class Uncertain(RuntimeError):
    pass


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise ValueError('invalid identifier')
    return value


class NativeControls:
    def __init__(self, api, paths):
        self.api, self.paths = api, paths

    def require(self, path, method):
        if not isinstance(self.paths.get(path, {}).get(method), dict):
            raise Unsupported('server does not advertise ' + method.upper() + ' ' + path)

    def _rows(self, owner):
        self.require('/api/experimental/job', 'get')
        code, data = self.api.request('/api/experimental/job?' + urlencode({'sessionID': identifier(owner)}))
        if code != 200:
            raise Uncertain('job list unavailable: HTTP %s' % code)
        if isinstance(data, dict):
            data = data.get('data')
        if not isinstance(data, list) or any(not isinstance(row, dict) for row in data):
            raise Uncertain('unexpected job list response')
        return data

    def jobs(self, owner):
        return [row for row in self._rows(owner) if row.get('sessionID') == owner]

    def status(self, owner, job):
        identifier(job)
        rows = [row for row in self._rows(owner) if row.get('id') == job]
        if len(rows) != 1 or rows[0].get('sessionID') != owner:
            raise LookupError('job not found uniquely under owner; liveness unknown')
        return rows[0]

    def cancel(self, owner, job):
        self.require('/api/experimental/job/{id}/cancel', 'post')
        row = self.status(owner, job)
        if row.get('status') in ('completed', 'error', 'cancelled'):
            return 'already_terminal'
        if row.get('status') != 'running':
            raise Uncertain('job status unknown')
        try:
            code, _ = self.api.request('/api/experimental/job/' + identifier(job) + '/cancel', method='POST')
        except (TimeoutError, URLError, OSError) as exc:
            raise Uncertain('cancellation outcome unknown; recheck job before retry') from exc
        if code != 204:
            raise Uncertain('cancellation not confirmed (HTTP %s); recheck job before retry' % code)
        return 'requested'

    def connect_pty(self, pty, cursor, connect):
        self.require('/api/pty/{ptyID}/connect', 'get')
        if not isinstance(cursor, int) or isinstance(cursor, bool) or cursor < -1:
            raise ValueError('cursor must be an integer >= -1')
        return connect('/api/pty/' + identifier(pty) + '/connect?' + urlencode({'cursor': cursor}))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def replay_stream(ws, seconds, output, timeout_error):
    deadline = time.monotonic() + seconds
    while (remaining := deadline - time.monotonic()) > 0:
        ws.settimeout(remaining)
        try:
            data = ws.recv()
        except timeout_error:
            break
        if data in ('', b'', None):
            raise Uncertain('PTY connection closed before replay window ended; output may be incomplete')
        output.write(data if isinstance(data, bytes) else data.encode())
        output.flush()


class API:
    def __init__(self, url, password):
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.netloc or parts.path not in ('', '/') or parts.query or parts.fragment:
            raise ValueError('server must be an http(s) origin')
        self.url = url.rstrip('/')
        self.auth = 'Basic ' + base64.b64encode(('opencode:' + password).encode()).decode()
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def request(self, path, *, method='GET'):
        req = Request(self.url + path, method=method, headers={'Authorization': self.auth})
        try:
            with self.opener.open(req, timeout=5) as response:
                raw = response.read()
                if not raw or response.headers.get_content_type() != 'application/json':
                    return response.status, None
                try:
                    return response.status, json.loads(raw)
                except (ValueError, UnicodeDecodeError):
                    raise Uncertain('server returned invalid JSON') from None
        except HTTPError as exc:
            exc.close()
            return exc.code, None

    def spec(self):
        for path in ('/doc', '/api/doc', '/openapi.json', '/api/openapi.json', '/api/openapi'):
            status, data = self.request(path)
            if status == 200 and isinstance(data, dict) and isinstance(data.get('paths'), dict):
                return data['paths']
        raise Unsupported('server API description unavailable')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server', required=True, help='OpenCode server origin')
    sub = parser.add_subparsers(dest='action', required=True)
    for name in ('list', 'status', 'cancel'):
        cmd = sub.add_parser(name)
        cmd.add_argument('--owner', required=True)
        if name != 'list':
            cmd.add_argument('--job', required=True)
    replay = sub.add_parser('replay')
    replay.add_argument('--pty', required=True)
    replay.add_argument('--cursor', type=int, required=True)
    replay.add_argument('--seconds', type=float, default=2)
    args = parser.parse_args()
    try:
        password = os.environ.get('OPENCODE_PASSWORD', '')
        api = API(args.server, password)
        control = NativeControls(api, api.spec())
        if args.action == 'replay':
            if not 0 < args.seconds <= 60:
                raise ValueError('seconds must be in (0, 60]')
            import websocket  # Optional websocket-client package, only needed for PTY replay.
            ws_url = ('wss' if api.url.startswith('https:') else 'ws') + api.url[api.url.index(':'):]
            ws = control.connect_pty(args.pty, args.cursor, lambda path: websocket.create_connection(
                ws_url + path, header=['Authorization: ' + api.auth], timeout=args.seconds,
                http_proxy_host=None))
            try:
                replay_stream(ws, args.seconds, sys.stdout.buffer, websocket.WebSocketTimeoutException)
            finally:
                ws.close()
        else:
            result = (control.jobs(args.owner) if args.action == 'list' else
                      control.status(args.owner, args.job) if args.action == 'status' else
                      {'outcome': control.cancel(args.owner, args.job)})
            print(json.dumps(result))
    except (ValueError, LookupError, Unsupported, Uncertain, OSError, URLError, ImportError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
