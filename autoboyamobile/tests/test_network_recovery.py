"""Offline integration checks for persistent school outages and recovery."""
import copy
import json

import httpx
import pytest

from test_rush import live, engine, posts, parse_course
from test_statistics import course_raw


ACCOUNT = '25377121'


def http_error(status=502, headers=None):
    request = httpx.Request('POST', 'https://example.invalid/sscv/queryStudentSemesterCourseByPage')
    response = httpx.Response(status, headers=headers, request=request)
    return httpx.HTTPStatusError('fixture failure', request=request, response=response)


def fail_catalog(live, failure):
    def broken():
        live.calls.append(('courses', live.clock.time()))
        raise failure
    live.mp.setattr(live.client, 'query_courses', broken)


def add_due_attendance(live):
    raw = course_raw(20, '美育')
    raw['courseStartDate'] = '2026-10-17 11:00:00'
    raw['courseEndDate'] = '2026-10-17 13:00:00'
    raw['checkin'] = None
    raw['courseSignConfig'].update(signStartDate='2026-10-17 11:00:00',
        signEndDate='2026-10-17 12:30:00', signOutStartDate='2026-10-17 13:00:00',
        signOutEndDate='2026-10-17 13:30:00')
    course = parse_course(raw)
    live.chosen.append(course)
    live.runner.cache.save_selected(ACCOUNT, live.chosen)
    return course


def open_normal_candidate(live):
    live.clock.advance(61)  # Outside the protected first minute of opening.
    live.clock.advance(60)


@pytest.mark.parametrize('failure', [http_error(), httpx.ReadTimeout('fixture timeout')])
def test_catalog_failure_preserves_cache_attendance_and_blocks_enrollment(live, failure):
    add_due_attendance(live)
    open_normal_candidate(live)
    old_catalog = copy.deepcopy(live.runner.cache.parsed_courses()[0].raw)
    fail_catalog(live, failure)
    live.mp.setattr(engine, '_last_refresh', 0.0)
    result = engine.tick()
    assert result['ok']
    assert live.runner.cache.parsed_courses()[0].raw == old_catalog
    assert [c['id'] for c in live.runner.cache.load_selected(ACCOUNT)] == [20]
    assert any(c[0] == 'chosen' for c in live.calls)
    assert any(c[0] == 'sign' for c in live.calls)
    assert not posts(live)
    assert live.bridge.values['heartbeat'] == int(live.clock.time() * 1000)
    assert live.bridge.values['refresh_error']
    assert 'https://' not in live.bridge.values['error']
    assert not live.bridge.values.get('auth_needed', False)
    live.clock.advance(1)
    engine.tick()
    assert sum(c[0] == 'courses' for c in live.calls) == 1
    assert sum(c[0] == 'sign' for c in live.calls) == 1  # Success journal survives outage.
    assert not posts(live)


def test_catalog_retries_back_off_and_reset_after_success(live):
    healthy = live.client.query_courses
    fail_catalog(live, http_error())
    key = (ACCOUNT, '课程目录刷新')
    for attempt, delay in enumerate((60, 120, 240, 300, 300), 1):
        with pytest.raises(httpx.HTTPStatusError):
            live.runner.refresh_once()
        assert sum(c[0] == 'courses' for c in live.calls) == attempt
        assert live.runner.read_failures[key]['until'] - live.clock.monotonic() == delay
        live.clock.advance(delay - 1)
        with pytest.raises(engine.RefreshDeferred):
            live.runner.refresh_once()
        assert sum(c[0] == 'courses' for c in live.calls) == attempt
        live.clock.advance(1)
    live.mp.setattr(live.client, 'query_courses', healthy)
    live.runner.refresh_once()
    assert key not in live.runner.read_failures
    fail_catalog(live, http_error())
    with pytest.raises(httpx.HTTPStatusError):
        live.runner.refresh_once()
    assert live.runner.read_failures[key]['until'] - live.clock.monotonic() == 60


def test_failed_forced_refresh_recovers_without_waiting_an_hour(live):
    healthy = live.client.query_courses
    fail_catalog(live, http_error())
    engine.tick(force=True)
    assert live.bridge.values['refresh_error']
    live.mp.setattr(live.client, 'query_courses', healthy)
    live.clock.advance(60)
    engine.tick()
    assert live.bridge.values['refresh_error'] == ''
    assert live.bridge.values['statistics_error'] == ''
    assert live.bridge.values['error'] == ''
    assert engine._last_refresh == live.clock.monotonic()
    assert posts(live)  # Recovery also resumes eligible enrollment.


def test_statistics_failure_is_attempted_once_per_round_and_keeps_saved_results(live):
    open_normal_candidate(live)
    saved_raw = copy.deepcopy(live.pool[0].raw)
    saved_raw.update(id=20, courseNewKind2={'kindName': '美育'}, checkin=1)
    saved_raw['_mobile_school_checked_at'] = 123
    live.runner.cache.save_selected(ACCOUNT, [parse_course(saved_raw)])
    selected_before = live.runner.cache.load_selected(ACCOUNT)
    stats_before = copy.deepcopy(live.runner.cache.load_statistics(ACCOUNT))
    live.bridge.values['statistics_at'] = 123
    def broken_stats():
        live.calls.append(('stats', live.clock.time()))
        raise httpx.ReadTimeout('fixture timeout')
    live.mp.setattr(live.client, 'query_statistics', broken_stats)
    attempts = []
    original = live.runner._refresh_user_cache
    def observed(username):
        attempts.append(username)
        return original(username)
    live.mp.setattr(live.runner, '_refresh_user_cache', observed)
    engine.tick()
    assert attempts == [ACCOUNT]
    assert sum(c[0] == 'stats' for c in live.calls) == 1
    assert not posts(live)
    assert live.runner.cache.load_statistics(ACCOUNT) == stats_before
    assert live.runner.cache.load_selected(ACCOUNT) == selected_before
    assert live.bridge.values['statistics_at'] == 123
    assert live.bridge.values['statistics_error']


def test_initial_failed_pulse_keeps_a_nonbusy_schedule(live):
    fail_catalog(live, httpx.ReadTimeout('fixture timeout'))
    live.runner.cache.save_courses([])
    live.mp.setattr(engine, '_last_refresh', 0.0)
    live.mp.setattr(engine, '_next_normal', 0.0)
    result = engine.pulse()
    assert result['next_delay_ms'] == 60000
    calls = len(live.calls)
    for _ in range(5):
        live.clock.advance(1)
        result = engine.pulse()
        assert result['next_delay_ms'] >= 55000
    assert len(live.calls) == calls
    live.clock.advance(55)
    assert engine.pulse()['next_delay_ms'] == 60000
    assert sum(c[0] == 'courses' for c in live.calls) == 2


def test_rush_preparation_failure_keeps_attendance_and_recovers_catalog(live):
    add_due_attendance(live)
    live.mp.setattr(engine, '_next_normal', 0.0)
    healthy = live.client.query_courses
    fail_catalog(live, http_error())
    result = engine.pulse()
    assert not result['ok']
    assert any(c[0] == 'sign' for c in live.calls)
    assert not posts(live)
    live.mp.setattr(live.client, 'query_courses', healthy)
    live.clock.advance(60)
    engine.pulse()
    assert sum(c[0] == 'courses' for c in live.calls) == 2
    assert live.bridge.values.get('refresh_error', '') == ''
    assert live.bridge.values.get('statistics_error', '') == ''


def test_catalog_rate_limit_does_not_fall_through_to_personal_reads(live):
    # Restore the real wrapper to verify its account-wide HTTP 429 handling.
    live.mp.setattr(live.runner, '_with_reauth',
                   engine.MobileRunner._with_reauth.__get__(live.runner))
    live.mp.setattr(engine, 'ensure_bykc_client', lambda *args: live.client)
    fail_catalog(live, http_error(429, {'Retry-After': '90'}))
    with pytest.raises((httpx.HTTPStatusError, engine.RefreshDeferred)):
        live.runner.refresh_once()
    assert [c[0] for c in live.calls] == ['courses']
    assert live.runner.gate(ACCOUNT).state['server_until'] == live.clock.time() + 90
    live.clock.advance(89)
    engine.pulse()
    assert [c[0] for c in live.calls] == ['courses']


def test_manual_refresh_failure_schedules_recovery(live):
    healthy = live.client.query_courses
    fail_catalog(live, http_error())
    result = json.loads(engine.dispatch('refresh'))
    assert not result['ok']
    live.mp.setattr(live.client, 'query_courses', healthy)
    live.clock.advance(60)
    engine.tick()
    assert sum(c[0] == 'courses' for c in live.calls) == 2
    assert live.bridge.values.get('refresh_error', '') == ''
    assert live.bridge.values['error'] == ''
