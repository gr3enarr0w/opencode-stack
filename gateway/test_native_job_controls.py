import io
import unittest
from urllib.parse import urlsplit, parse_qs

from native_job_controls import NativeControls, Unsupported, Uncertain, replay_stream


class FixtureAPI:
    def __init__(self):
        self.rows = [{'id': 'a', 'sessionID': 'one', 'status': 'running'},
                     {'id': 'b', 'sessionID': 'two', 'status': 'running'}]
        self.calls = []
        self.timeout = False
    def request(self, path, *, method='GET'):
        self.calls.append((method, path))
        if method == 'POST':
            if self.timeout:
                raise TimeoutError()
            self.rows[0]['status'] = 'cancelled'
            return 204, None
        owner = parse_qs(urlsplit(path).query)['sessionID'][0]
        return 200, {'data': [dict(row) for row in self.rows if row['sessionID'] == owner]}


class NativeControlsTest(unittest.TestCase):
    def setUp(self):
        self.api = FixtureAPI()
        self.paths = {'/api/experimental/job': {'get': {}},
                      '/api/experimental/job/{id}/cancel': {'post': {}},
                      '/api/pty/{ptyID}/connect': {'get': {}}}
        self.control = NativeControls(self.api, self.paths)

    def test_scoped_cancel_and_timeout_recheck(self):
        self.api.timeout = True
        with self.assertRaises(Uncertain):
            self.control.cancel('one', 'a')
        self.assertEqual(self.control.status('one', 'a')['status'], 'running')
        self.assertEqual(self.api.rows[1]['status'], 'running')
        self.api.timeout = False
        self.assertEqual(self.control.cancel('one', 'a'), 'requested')
        self.assertEqual(self.control.cancel('one', 'a'), 'already_terminal')
        self.assertEqual(self.api.rows[1]['status'], 'running')
        self.assertEqual(sum(m == 'POST' for m, _ in self.api.calls), 2)
        with self.assertRaises(LookupError):
            self.control.cancel('two', 'a')

    def test_cancel_rejects_ambiguous_id_across_owners(self):
        # A server may ignore the session filter. The cancel route accepts only
        # an ID, so a duplicate in its response cannot be safely disambiguated.
        self.api.request = lambda path, method='GET': (200, {'data': [
            {'id': 'a', 'sessionID': 'one', 'status': 'running'},
            {'id': 'a', 'sessionID': 'two', 'status': 'running'},
        ]}) if method == 'GET' else self.fail('ambiguous cancellation sent')
        with self.assertRaises((LookupError, Uncertain)):
            self.control.cancel('one', 'a')

    def test_exact_correlation_with_unfiltered_and_incomplete_rows(self):
        rows = [{'id': 'a', 'sessionID': 'one', 'status': 'running'},
                {'id': 'b', 'sessionID': 'two', 'status': 'running'}]
        self.api.request = lambda path, method='GET': (200, {'data': rows})
        self.assertEqual(self.control.jobs('one'), [rows[0]])
        self.assertEqual(self.control.status('one', 'a'), rows[0])
        with self.assertRaises(LookupError):
            self.control.status('one', 'b')
        for extra in ({'id': 'a', 'sessionID': 'one'}, {'id': 'a'}):
            with self.subTest(extra=extra):
                rows.append(extra)
                with self.assertRaises(LookupError):
                    self.control.status('one', 'a')
                rows.pop()

    def test_reconnect_uses_cursor_and_never_sends_input(self):
        calls = []
        def connect(path):
            calls.append(path)
            return object()
        self.control.connect_pty('pty_1', 0, connect)
        self.control.connect_pty('pty_1', 42, connect)
        self.assertEqual(calls, ['/api/pty/pty_1/connect?cursor=0',
                                 '/api/pty/pty_1/connect?cursor=42'])
        with self.assertRaises(ValueError):
            self.control.connect_pty('../other', 0, connect)
        with self.assertRaises(Unsupported):
            NativeControls(self.api, {}).connect_pty('pty_1', 0, connect)

    def test_replay_reads_retained_output_without_input(self):
        class Socket:
            def __init__(self):
                self.frames = iter(['recent output', b' after reconnect'])
            def settimeout(self, timeout):
                pass
            def recv(self):
                try:
                    return next(self.frames)
                except StopIteration:
                    raise TimeoutError()
            def send(self, data):
                raise AssertionError('replay sent terminal input')
        output = io.BytesIO()
        replay_stream(Socket(), 1, output, TimeoutError)
        self.assertEqual(output.getvalue(), b'recent output after reconnect')

    def test_replay_disconnect_is_not_reported_as_complete(self):
        for closed in ('', b'', None):
            with self.subTest(closed=closed):
                class Socket:
                    def settimeout(self, timeout):
                        pass
                    def recv(self):
                        return closed
                with self.assertRaises(Uncertain):
                    replay_stream(Socket(), .01, io.BytesIO(), TimeoutError)

    def test_timeout_after_server_cancels_does_not_repeat_request(self):
        def request(path, *, method='GET'):
            if method == 'POST':
                self.api.calls.append((method, path))
                self.api.rows[0]['status'] = 'cancelled'
                raise TimeoutError()
            return original(path, method=method)
        original = self.api.request
        self.api.request = request
        with self.assertRaises(Uncertain):
            self.control.cancel('one', 'a')
        self.assertEqual(self.control.status('one', 'a')['status'], 'cancelled')
        self.assertEqual(self.control.cancel('one', 'a'), 'already_terminal')
        self.assertEqual(self.api.rows[1]['status'], 'running')
        self.assertEqual(sum(method == 'POST' for method, _ in self.api.calls), 1)

if __name__ == '__main__':
    unittest.main()
