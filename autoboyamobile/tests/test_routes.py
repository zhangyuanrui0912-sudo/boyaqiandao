"""Route recovery uses authenticated read evidence, never mutation replay."""
import json
import httpx
import pytest
import autoboya.bykc as bykc
from autoboya.exceptions import SessionExpired, WriteOutcomeUnknown
from test_network import network_client
from test_rush import live, engine, posts


def automatic(client):
    client.route_mode = 'auto'
    client.use_vpn = client.read_route = client.verified_route = True
    return client


@pytest.mark.parametrize('failure', [502, httpx.ReadTimeout('fixture')])
def test_vpn_query_failure_can_recover_via_direct_personal_read(network_client, failure):
    client, outcomes, requests, _, _, _ = network_client
    automatic(client)
    outcomes.extend([failure, 200])
    assert client.query_chosen_courses('start', 'end') == []
    assert [r.url.host for r in requests] == ['d.buaa.edu.cn', 'bykc.buaa.edu.cn']
    assert client.verified_route is False
    client.select_course(7)
    assert requests[-1].url.host == 'bykc.buaa.edu.cn'


def test_catalog_only_cannot_authorize_writes_on_alternative_route(network_client):
    client, outcomes, requests, _, _, _ = network_client
    automatic(client)
    outcomes.extend([502, 200])
    client.get_all_config()
    assert client.read_route is False and client.verified_route is True
    client.select_course(7)
    assert requests[-1].url.host == 'd.buaa.edu.cn'


def test_direct_failure_can_recover_via_vpn(network_client):
    client, outcomes, requests, _, _, _ = network_client
    client.route_mode = 'auto'
    outcomes.extend([502, 200])
    client.query_statistics()
    assert [r.url.host for r in requests] == ['bykc.buaa.edu.cn', 'd.buaa.edu.cn']
    assert client.verified_route is True


@pytest.mark.parametrize('api', ['choseCourse', 'delChosenCourse', 'signCourseByUser'])
def test_mutation_never_switches_or_replays_after_timeout(network_client, api):
    client, outcomes, requests, _, _, _ = network_client
    automatic(client)
    outcomes.extend([httpx.ReadTimeout('uncertain'), 200])
    with pytest.raises(WriteOutcomeUnknown):
        client.call(api)
    assert len(requests) == 1 and client.verified_route is True


@pytest.mark.parametrize('failure', [(429, {'Retry-After': '90'}), (503, {'Retry-After': '90'})])
def test_rate_limit_cannot_be_bypassed_by_route_switch(network_client, failure):
    client, outcomes, requests, _, _, _ = network_client
    automatic(client)
    outcomes.append(failure)
    with pytest.raises(httpx.HTTPStatusError):
        client.query_statistics()
    assert len(requests) == 1


def test_alternative_auth_failure_keeps_original_session_and_route(network_client, monkeypatch):
    client, outcomes, requests, _, _, _ = network_client
    automatic(client)
    outcomes.extend([502, 200])
    def expired(*args):
        raise SessionExpired('fixture expired')
    monkeypatch.setattr(bykc.BykcCrypto, 'decrypt_response', expired)
    with pytest.raises(httpx.HTTPStatusError) as raised:
        client.query_statistics()
    assert raised.value.response.status_code == 502
    assert client.verified_route is True and client.use_vpn is True


def test_invalid_alternative_response_does_not_validate_route(network_client, monkeypatch):
    client, outcomes, _, _, _, _ = network_client
    automatic(client)
    outcomes.extend([502, 200])
    monkeypatch.setattr(bykc.BykcCrypto, 'decrypt_response', lambda *args: {'status': '0'})
    with pytest.raises(httpx.HTTPStatusError):
        client.query_statistics()
    assert client.verified_route is True


def test_selected_refresh_skips_catalog_and_all_mutations(live):
    result = json.loads(engine.dispatch('refresh_selected'))
    assert result['ok']
    assert any(c[0] == 'chosen' for c in live.calls)
    assert not any(c[0] in {'courses', 'sign', 'select'} for c in live.calls)


def test_reconnect_clears_stale_read_backoff_and_reads_only(live):
    live.runner.read_failures[('25377121', '已选与考勤刷新')] = {
        'until': live.clock.monotonic()+300, 'message': 'fixture', 'failures': 3}
    result = json.loads(engine.dispatch('reconnect', '{"mode":"direct"}'))
    assert result['ok'] and live.bridge.values['network_mode'] == 'direct'
    assert engine._last_refresh == 0
    assert not live.runner.read_failures
    assert not posts(live) and not any(c[0] in {'courses', 'sign'} for c in live.calls)


def test_selected_failure_preserves_cached_progress_and_marks_stale(live):
    before = live.runner.cache.load_statistics('25377121')
    def fail(*args):
        raise httpx.ReadTimeout('fixture')
    live.mp.setattr(live.client, 'query_chosen_courses', fail)
    result = json.loads(engine.dispatch('refresh_selected'))
    assert not result['ok']
    assert live.runner.cache.load_statistics('25377121') == before
    assert live.bridge.values['statistics_error']
    assert not posts(live)
