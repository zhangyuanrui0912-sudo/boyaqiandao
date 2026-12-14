"""Offline regression for timeout/502 recovery and mutation safety."""
from pathlib import Path
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/src/main/python'))
import autoboya.bykc as bykc
from autoboya.crypto import EncryptedRequest
from autoboya.exceptions import SessionExpired, WriteOutcomeUnknown
from mobile_network import (READ_APIS, configure_client, is_transient_error,
                            network_error_message)


@pytest.fixture
def network_client(monkeypatch):
    requests, encryptions, sleeps = [], [], []
    outcomes = []

    class StaticCrypto:
        def encrypt_request(self, payload):
            encryptions.append(payload)
            return EncryptedRequest(body=b'"request"', headers={})

        def decrypt_response(self, body):
            return {'status': '0', 'data': {}}

    def handler(request):
        requests.append(request)
        outcome = outcomes.pop(0) if outcomes else 200
        if isinstance(outcome, Exception):
            raise outcome
        if isinstance(outcome, tuple):
            return httpx.Response(outcome[0], headers=outcome[1])
        return httpx.Response(outcome, text='"response"')

    monkeypatch.setattr(bykc, 'BykcCrypto', StaticCrypto)
    http = httpx.Client(transport=httpx.MockTransport(handler))
    source = bykc.BykcClient('test-token', http_client=http, use_vpn=False)
    client = configure_client(source, sleep=sleeps.append)
    yield client, outcomes, requests, encryptions, sleeps, source
    http.close()


@pytest.mark.parametrize('api', sorted(READ_APIS))
@pytest.mark.parametrize('failure', [502, 503, 504, httpx.ReadTimeout('read timed out')])
def test_query_retries_once_then_recovers(network_client, api, failure):
    client, outcomes, requests, encryptions, sleeps, _ = network_client
    outcomes.extend([failure, 200])
    assert client.call(api, {'id': 5}) == {'status': '0', 'data': {}}
    assert len(requests) == 2 and len(encryptions) == 2
    assert all(r.method == 'POST' for r in requests)
    assert sleeps == [0.5]


def test_repeated_timeout_propagates_original_error_after_two_attempts(network_client):
    client, outcomes, requests, _, sleeps, _ = network_client
    last = httpx.ReadTimeout('again')
    outcomes.extend([httpx.ReadTimeout('first'), last, 200])
    with pytest.raises(httpx.ReadTimeout) as raised:
        client.query_courses()
    assert raised.value is last
    assert len(requests) == 2 and sleeps == [0.5]


@pytest.mark.parametrize('api', ['choseCourse', 'delChosenCourse', 'signCourseByUser', 'unknownApi'])
@pytest.mark.parametrize('failure', [502, httpx.ReadTimeout('uncertain result')])
def test_mutations_and_unknown_endpoints_are_never_replayed(network_client, api, failure):
    client, outcomes, requests, _, sleeps, _ = network_client
    outcomes.extend([failure, 200])
    with pytest.raises(WriteOutcomeUnknown):
        client.call(api, {'id': 5})
    assert len(requests) == 1 and sleeps == []


@pytest.mark.parametrize('failure', [400, 401, 403, 429, (429, {'Retry-After': '60'}),
                                    (503, {'Retry-After': '120'}),
                                    (503, {'Retry-After': 'Fri, 30 Oct 2026 07:00:00 GMT'})])
def test_permanent_errors_and_server_delays_leave_retry_to_scheduler(network_client, failure):
    client, outcomes, requests, _, sleeps, _ = network_client
    outcomes.extend([failure, 200])
    with pytest.raises(SessionExpired if failure == 401 else httpx.HTTPStatusError):
        client.query_courses()
    assert len(requests) == 1 and sleeps == []


def test_opening_window_can_cancel_retry_before_wait(network_client):
    client, outcomes, requests, _, sleeps, _ = network_client
    outcomes.extend([502, 200])
    client.can_retry = lambda: False
    with pytest.raises(httpx.HTTPStatusError):
        client.query_courses()
    assert len(requests) == 1 and sleeps == []


def test_opening_window_can_cancel_retry_after_wait(network_client):
    client, outcomes, requests, _, sleeps, _ = network_client
    outcomes.extend([502, 200])
    checks = iter([True, False])
    client.can_retry = lambda: next(checks)
    with pytest.raises(httpx.HTTPStatusError):
        client.query_courses()
    assert len(requests) == 1 and sleeps == [0.5]


def test_configuration_keeps_existing_transport_session_hooks_and_route(network_client):
    client, _, _, _, _, source = network_client
    assert client.client is source.client
    assert client.token == source.token and client.use_vpn == source.use_vpn
    assert configure_client(client) is client


def test_auth_expiration_is_not_a_transient_network_error():
    assert not is_transient_error(SessionExpired('expired'))
    assert is_transient_error(httpx.ConnectError('offline'))
    assert is_transient_error(httpx.ReadTimeout('timeout'))


def test_messages_hide_full_url_and_redact_other_errors():
    url = 'https://d.buaa.edu.cn/private-path?password=secret'
    response = httpx.Response(502, request=httpx.Request('POST', url))
    with pytest.raises(httpx.HTTPStatusError) as raised:
        response.raise_for_status()
    message = network_error_message(raised.value)
    assert 'HTTP 502' in message and '学校服务' in message
    assert 'https' not in message and 'secret' not in message
    assert '超时' in network_error_message(httpx.ReadTimeout('The read operation timed out'))
    assert 'secret' not in network_error_message(ValueError('password=secret'))
