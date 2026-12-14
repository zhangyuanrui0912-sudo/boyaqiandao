"""Real MobileRunner / mobile network integration, with offline HTTP transport."""
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
import sys

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/src/main/python'))
import autoboya.bykc as bykc
import mobile_engine as engine
from autoboya.crypto import EncryptedRequest
from autoboya.exceptions import SessionExpired
from autoboya.storage import AutoBoyaStore
from mobile_network import MobileBykcClient
from test_mobile import FakeBridge


@pytest.fixture
def session_network(tmp_path, monkeypatch):
    clock = SimpleNamespace(wall=10000.0, mono=1000.0)
    monkeypatch.setattr(engine, 'time', SimpleNamespace(
        time=lambda: clock.wall, monotonic=lambda: clock.mono))
    monkeypatch.setattr(engine, '_opening_priority', lambda *args: False)
    monkeypatch.setattr(engine, '_bridge', FakeBridge())
    store = AutoBoyaStore(tmp_path)
    store.init()
    runner = engine.MobileRunner(store)
    requests, outcomes, authentications, transports = [], [], [], []

    class StaticCrypto:
        def encrypt_request(self, payload):
            return EncryptedRequest(body=b'"request"', headers={})

        def decrypt_response(self, body):
            return {'status': '0', 'data': {}}

    def handler(request):
        requests.append(request)
        status, headers = outcomes.pop(0) if outcomes else (200, {})
        return httpx.Response(status, headers=headers, text='"response"')

    def authenticate(*args):
        authentications.append(args)
        transport = httpx.Client(transport=httpx.MockTransport(handler))
        transports.append(transport)
        return bykc.BykcClient('test-token', http_client=transport, use_vpn=False)

    monkeypatch.setattr(bykc, 'BykcCrypto', StaticCrypto)
    monkeypatch.setattr(engine, 'ensure_bykc_client', authenticate)
    monkeypatch.setattr(engine, 'force_login_bykc_client', authenticate)
    yield SimpleNamespace(clock=clock, runner=runner, requests=requests, outcomes=outcomes,
                          authentications=authentications, transports=transports, store=store,
                          monkeypatch=monkeypatch)
    for transport in transports:
        transport.close()


@pytest.mark.parametrize('status,header,seconds', [
    (429, None, 60), (429, '120', 120), (503, '120', 120),
    (503, formatdate(10120, usegmt=True), 120),
])
def test_server_delay_blocks_other_reads_until_exact_expiry(session_network, status, header, seconds):
    state = session_network
    headers = {'Retry-After': header} if header is not None else {}
    state.outcomes.append((status, headers))
    with pytest.raises(httpx.HTTPStatusError):
        state.runner._with_reauth('student', lambda client: client.query_courses())
    assert len(state.requests) == 1
    assert isinstance(state.runner.clients['student'], MobileBykcClient)
    assert state.runner.gate('student').state['server_until'] == state.clock.wall + seconds

    state.clock.wall += seconds - 0.001
    with pytest.raises(engine.RefreshDeferred):
        state.runner._with_reauth('student', lambda client: client.query_statistics())
    assert len(state.requests) == 1 and len(state.authentications) == 1
    state.clock.wall += 0.001
    assert state.runner._with_reauth('student', lambda client: client.query_statistics()) == {}
    assert len(state.requests) == 2


def test_saved_server_delay_survives_runner_recreation_and_blocks_mutations(session_network):
    state = session_network
    state.outcomes.append((503, {'Retry-After': '120'}))
    with pytest.raises(httpx.HTTPStatusError):
        state.runner._with_reauth('student', lambda client: client.query_courses())
    restored = engine.MobileRunner(state.store)
    with pytest.raises(engine.RefreshDeferred):
        restored._with_reauth('student', lambda client: client.select_course(5))
    assert len(state.requests) == 1 and len(state.authentications) == 1
    state.clock.wall += 120
    assert restored._with_reauth('student', lambda client: client.query_statistics()) == {}
    assert len(state.requests) == 2 and len(state.authentications) == 2


def test_reauthenticated_client_retains_wrapper_and_server_delay(session_network):
    state = session_network
    state.outcomes.append((429, {'Retry-After': '75'}))
    attempts = []

    def operation(client):
        attempts.append(client)
        if len(attempts) == 1:
            raise SessionExpired('expired')
        return client.query_statistics()

    with pytest.raises(httpx.HTTPStatusError):
        state.runner._with_reauth('student', operation)
    assert len(state.authentications) == 2
    assert state.transports[0].is_closed
    assert isinstance(attempts[1], MobileBykcClient)
    with pytest.raises(engine.RefreshDeferred):
        state.runner._with_reauth('student', lambda client: client.query_courses())
    assert len(state.requests) == 1
    state.clock.wall += 75
    assert state.runner._with_reauth('student', lambda client: client.query_statistics()) == {}
    assert len(state.requests) == 2


@pytest.mark.parametrize('status', [429, 503])
def test_rate_limit_during_initial_authentication_also_blocks_next_request(session_network, status):
    state = session_network
    attempts = []
    failure = httpx.HTTPStatusError('limited', request=httpx.Request('GET', 'https://example.test/login'),
                                  response=httpx.Response(status, headers={'Retry-After': '120'}))

    def limited_authentication(*args):
        attempts.append(args)
        raise failure

    state.monkeypatch.setattr(engine, 'ensure_bykc_client', limited_authentication)
    with pytest.raises(httpx.HTTPStatusError):
        state.runner._with_reauth('student', lambda client: client.query_courses())
    with pytest.raises(engine.RefreshDeferred):
        state.runner._with_reauth('student', lambda client: client.query_statistics())
    assert len(attempts) == 1
