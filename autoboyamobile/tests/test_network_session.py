"""Android session, storage and login dispatch exercised with offline HTTP responses."""
from email.utils import formatdate
import json
from types import SimpleNamespace

import httpx
import pytest

import autoboya.bykc as bykc
import mobile_engine as engine
from autoboya.auth import AuthSession
from autoboya.crypto import EncryptedRequest
from autoboya.exceptions import CooldownActive
from autoboya.http import ServerDelay
from autoboya.models import UserRecord
from autoboya.session import save_session
from mobile_network import MobileBykcClient
from test_mobile import FakeBridge

ACCOUNT = "12345678"


@pytest.fixture
def session_network(tmp_path, monkeypatch):
    clock = SimpleNamespace(wall=10000.0, mono=1000.0)
    monkeypatch.setattr(engine, 'time', SimpleNamespace(time=lambda: clock.wall, monotonic=lambda: clock.mono))
    monkeypatch.setattr(engine, '_opening_priority', lambda *args: False)
    monkeypatch.setattr(engine, '_pending', None)
    bridge = FakeBridge()
    bridge.values.update(username=ACCOUNT, login_ok=True, monitor_enabled=True, network_mode="direct")
    monkeypatch.setattr(engine, '_bridge', bridge)
    store = engine.AndroidStore(tmp_path)
    store.init()
    store.upsert_user(UserRecord(ACCOUNT))
    save_session(store, AuthSession(ACCOUNT, 'fixture-token', [], use_vpn=False))
    runner = engine.MobileRunner(store)
    monkeypatch.setattr(engine, '_store', store)
    monkeypatch.setattr(engine, '_runner', runner)
    requests, outcomes, transports = [], [], []

    class StaticCrypto:
        def encrypt_request(self, payload):
            return EncryptedRequest(body=b'"request"', headers={})

        def decrypt_response(self, body):
            return json.loads(body)

    def handler(request):
        requests.append(request)
        if outcomes:
            return outcomes.pop(0)
        return httpx.Response(200, json={'status': '0', 'data': {}})

    def transport():
        client = httpx.Client(transport=httpx.MockTransport(handler))
        transports.append(client)
        return client

    monkeypatch.setattr(bykc, 'BykcCrypto', StaticCrypto)
    runner.sessions.http_factory = transport
    yield SimpleNamespace(clock=clock, runner=runner, requests=requests, outcomes=outcomes,
                          transports=transports, store=store, bridge=bridge, factory=transport)
    for client in transports:
        client.close()


@pytest.mark.parametrize('status,header,seconds', [
    (429, None, 60), (429, '120', 120), (503, '120', 120),
    (503, formatdate(10120, usegmt=True), 120),
])
def test_server_delay_blocks_other_reads_until_exact_expiry(session_network, status, header, seconds):
    state = session_network
    state.outcomes.append(httpx.Response(status, headers={'Retry-After': header} if header else {}))
    with pytest.raises(ServerDelay):
        state.runner._with_reauth(ACCOUNT, lambda client: client.query_courses())
    assert len(state.requests) == 1
    assert isinstance(state.runner.sessions.clients[ACCOUNT], MobileBykcClient)
    assert state.runner.server_until(ACCOUNT) == state.clock.wall + seconds

    state.clock.wall += seconds - 0.001
    with pytest.raises(CooldownActive):
        state.runner._with_reauth(ACCOUNT, lambda client: client.query_statistics())
    assert len(state.requests) == len(state.transports) == 1
    state.clock.wall += 0.001
    assert state.runner._with_reauth(ACCOUNT, lambda client: client.query_statistics()) == {}
    assert len(state.requests) == 2 and len(state.transports) == 1


def test_saved_server_delay_survives_runner_recreation_and_blocks_mutations(session_network):
    state = session_network
    state.outcomes.append(httpx.Response(503, headers={'Retry-After': '120'}))
    with pytest.raises(ServerDelay):
        state.runner._with_reauth(ACCOUNT, lambda client: client.query_courses())
    restored = engine.MobileRunner(state.store)
    restored.sessions.http_factory = state.factory
    with pytest.raises(CooldownActive):
        restored._with_reauth(ACCOUNT, lambda client: client.select_course(5))
    assert len(state.requests) == len(state.transports) == 1
    state.clock.wall += 120
    assert restored._with_reauth(ACCOUNT, lambda client: client.query_statistics()) == {}
    assert len(state.requests) == len(state.transports) == 2
    assert not state.store.path(f'sessions/{ACCOUNT}.json').exists()


def test_catalog_rate_limit_stops_personal_reads_in_same_turn(session_network):
    state = session_network
    state.outcomes.append(httpx.Response(429, headers={'Retry-After': '90'}))
    with pytest.raises(CooldownActive):
        state.runner.refresh_once()
    assert state.runner.server_until(ACCOUNT) == state.clock.wall + 90
    assert len(state.requests) == 1
    state.clock.wall += 89
    assert engine.pulse()['next_delay_ms'] == 1000
    assert len(state.requests) == 1


def test_business_token_is_reacquired_on_existing_http_client(session_network):
    state = session_network
    state.outcomes.extend([
        httpx.Response(401),
        httpx.Response(302, headers={'Location': 'https://bykc.buaa.edu.cn/cas-login?token=renewed'}),
    ])
    assert state.runner._with_reauth(ACCOUNT, lambda client: client.query_statistics()) == {}
    assert len(state.transports) == 1 and not state.transports[0].is_closed
    assert [r.headers.get('authtoken') for r in state.requests] == ['fixture-token', None, 'renewed']


def test_rate_limit_from_auth_chain_pauses_before_a_second_http_request(session_network):
    state = session_network
    state.outcomes.extend([httpx.Response(401), httpx.Response(503, headers={'Retry-After': '120'})])
    with pytest.raises(ServerDelay):
        state.runner._with_reauth(ACCOUNT, lambda client: client.query_statistics())
    with pytest.raises(CooldownActive):
        state.runner._with_reauth(ACCOUNT, lambda client: client.query_statistics())
    assert len(state.requests) == 2


def test_android_captcha_pauses_background_and_existing_login_dispatch_resumes_it(session_network):
    state = session_network
    form = """<html><form id="loginForm"><input name="execution" value="fixture"></form>
    <script>config.captcha = { type: 'image', id: 'fixture-cap' };</script></html>"""
    state.outcomes.extend([
        httpx.Response(401),
        httpx.Response(302, headers={'Location': 'https://sso.buaa.edu.cn/login?service=fixture'}),
        httpx.Response(200, text=form, headers={'Set-Cookie': 'flow=fixture; Secure; Path=/'}),
    ])
    with pytest.raises(engine.CaptchaRequired):
        state.runner._with_reauth(ACCOUNT, lambda client: client.query_statistics())
    assert state.bridge.values['auth_needed']
    assert [notice[0] for notice in state.bridge.notices] == ['auth']
    assert not engine.pulse()['ok']
    assert len(state.requests) == 3
    state.outcomes.append(httpx.Response(200, content=b'fixture image'))
    waiting = json.loads(engine.dispatch('login', json.dumps({'username': ACCOUNT, 'password': 'dummy', 'campus': '北京'})))
    assert waiting['captcha'] and state.requests[-1].url.path == '/captcha'
    assert state.requests[-1].headers['cookie'] == 'flow=fixture'
    assert not engine.pulse()['ok']
    assert len(state.requests) == 4
    state.outcomes.extend([
        httpx.Response(200, text='OK'), httpx.Response(200),
        httpx.Response(302, headers={'Location': 'https://bykc.buaa.edu.cn/cas-login?token=after-captcha'}),
    ])
    assert json.loads(engine.dispatch('captcha', '{"captcha":"manual"}'))['ok']
    assert state.bridge.values['auth_needed'] is False
    assert state.runner._with_reauth(ACCOUNT, lambda client: client.query_statistics()) == {}
    assert state.requests[-1].headers['authtoken'] == 'after-captcha'
    assert not state.store.path(f'sessions/{ACCOUNT}.json').exists()
