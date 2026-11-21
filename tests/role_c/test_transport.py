import unittest
from unittest.mock import call, patch
from spl_client import HTTPSCore, SafetyError
from spl_client.protocol import CoreRateLimited, canonical
from spl_client.transport import response_signature


class Connection:
    def __init__(self, mode, headers=None):
        self.mode = mode
        self.headers = headers or {}
        self.nonce = None
        self.status = {'redirect': 302, 'limited': 429}.get(mode, 200)

    def request(self, method, path, body, headers):
        self.nonce = headers['X-SPL-Nonce']
        self.sent = (method, path, body)

    def getresponse(self):
        return self

    def read(self, _):
        return canonical({'profile_version': '1'})

    def getheader(self, name, default=''):
        if name != 'X-SPL-Response-Signature':
            return self.headers.get(name, default)
        if self.mode == 'tampered':
            return 'bad'
        return response_signature(b'k' * 32, self.nonce, canonical({'profile_version': '1'}))

    def close(self):
        pass


class Transport(unittest.TestCase):
    def client(self):
        client = HTTPSCore.__new__(HTTPSCore)
        client.host, client.port, client.context = 'localhost', 443, None
        client.key_id, client.key, client.timeout = 'key', b'k' * 32, 15
        return client

    def call(self, mode):
        client = self.client()
        with patch('spl_client.transport.http.client.HTTPSConnection', return_value=Connection(mode)):
            return client.profile('profile')

    def test_authenticated_response(self):
        self.assertEqual(self.call('valid'), {'profile_version': '1'})

    def test_invalid_response_auth_rejected(self):
        with self.assertRaises(SafetyError):
            self.call('tampered')

    def test_redirect_not_followed(self):
        with self.assertRaises(SafetyError):
            self.call('redirect')

    def test_rate_limit_has_its_own_safe_code(self):
        with patch('spl_client.transport.time.sleep') as sleep, self.assertRaisesRegex(CoreRateLimited, '^CORE_RATE_LIMIT$'):
            self.call('limited')
        self.assertEqual(sleep.call_args_list, [call(.25), call(.5)])

    def test_explicit_refusal_only_resigns_the_same_event(self):
        refused = Connection('limited', {'Retry-After': '2'})
        valid = Connection('valid')
        body = {'event_id': 'same-id', 'attempt_id': 'same-attempt'}
        with patch('spl_client.transport.http.client.HTTPSConnection', side_effect=[refused, valid]), \
                patch('spl_client.transport.time.sleep') as sleep:
            self.client().call('POST', '/v1/decisions', body)
        sleep.assert_called_once_with(2)
        self.assertEqual(refused.sent, ('POST', '/v1/decisions', canonical(body)))
        self.assertEqual(refused.sent, valid.sent)
        self.assertNotEqual(refused.nonce, valid.nonce)

    def test_effects_commands_and_excessive_wait_are_not_retried(self):
        for path, delay in [('/v1/effects', 1), ('/v1/reviews/key/commands', 1),
                            ('/v1/decisions', 60), ('/v1/events', 2)]:
            reply = Connection('limited', {'Retry-After': str(delay)})
            with self.subTest(path=path), patch('spl_client.transport.time.sleep') as sleep, \
                    patch('spl_client.transport.http.client.HTTPSConnection', return_value=reply) as connect:
                with self.assertRaises(CoreRateLimited) as caught:
                    self.client().call('POST', path, {}, timeout=2)
                self.assertEqual(caught.exception.retry_after, delay)
                connect.assert_called_once()
                sleep.assert_not_called()

    def test_quota_hints_pace_the_next_operation_within_its_deadline(self):
        client = self.client()
        with patch('spl_client.transport.time.monotonic', return_value=10), \
                patch('spl_client.transport.time.sleep') as sleep:
            client._pace(Connection('valid', {'RateLimit-Reset': '30', 'RateLimit-Remaining': '120'}))
            client.wait_for_operation(5)
            sleep.assert_called_once_with(1)
            client._pace(Connection('valid', {'RateLimit-Reset': '2', 'RateLimit-Remaining': '3'}))
            with self.assertRaises(CoreRateLimited):
                client.wait_for_operation(1)
            sleep.assert_called_once()

    def test_result_ack_must_match_submitted_event(self):
        client = HTTPSCore.__new__(HTTPSCore)
        body = {'event_id': 'result-1', 'operation_id': 'op-1'}
        for event_id in (None, 'other'):
            with self.subTest(event_id=event_id), patch.object(client, 'call', return_value={
                'durable': True, 'event_id': event_id,
            }), self.assertRaisesRegex(SafetyError, 'RESULT_NOT_DURABLE'):
                client.result(body)

    def test_plain_http_never_permitted(self):
        with self.assertRaises(SafetyError):
            HTTPSCore('http://localhost', ca_file='unused', key_id='key', key=b'k' * 32)
