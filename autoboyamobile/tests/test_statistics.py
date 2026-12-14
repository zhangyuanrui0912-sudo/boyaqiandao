"""Offline fixtures only: never contact school services or use real credentials."""
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app/src/main/python'))
import mobile_engine as engine
from autoboya.models import ActionResult
from autoboya.scheduler import AutomationRunner
from mobile_statistics import category_statistics as summarize, count, enrollment_exclusion


def category_statistics(raw):
    views = []
    if isinstance(raw, dict) and isinstance(raw.get("statistical"), dict):
        for group in raw["statistical"].values():
            if not isinstance(group, dict): continue
            for key, item in group.items():
                if not isinstance(item, dict): continue
                for _ in range(count(item.get("selectAssessmentCount")) or 0):
                    views.append(dict(id=len(views)+1, category=key.split("|")[-1], outcome="pending"))
    return summarize(raw, views)
from test_mobile import FakeBridge


def statistics(entries, valid=1):
    return {'statistical': {'60|博雅课程': {
        str(i) + '|' + category: {
            'assessmentCount': target, 'selectAssessmentCount': selected,
            'completeAssessmentCount': 0, 'failAssessmentCount': 0,
            'undoneAssessmentCount': selected,
        } for i, (category, target, selected) in enumerate(entries, 55)
    }}, 'validCount': valid}


def test_picture_shape_and_account_valid_count_are_not_confused():
    data = statistics([('德育', 2, 0), ('美育', 1, 0), ('劳动教育', 1, 0), ('安全健康', 1, 1)])
    summary = category_statistics(data)
    assert len(summary['rows']) == 4
    assert summary['valid_count'] == 1
    assert [r['met'] for r in summary['rows']] == [False, False, False, False]
    assert enrollment_exclusion('德育', summary) is None
    assert '待完成课程已足够' in enrollment_exclusion('安全健康', summary)
    assert all('valid_count' not in row for row in summary['rows'])


@pytest.mark.parametrize('value', [None, '', '-', '-1', -1, 2.5, '2.5', True, False, {}, []])
def test_unknown_and_invalid_counts_are_not_zero(value):
    assert count(value) is None


@pytest.mark.parametrize('value,expected', [(0, 0), (2, 2), (' 2 ', 2), ('0', 0)])
def test_nonnegative_integer_counts(value, expected):
    assert count(value) == expected


def test_school_account_targets_are_not_hardcoded():
    summary = category_statistics(statistics([('德育', '7', '6')]))
    assert summary['rows'][0]['remaining'] == 1
    assert enrollment_exclusion('德育', summary) is None


@pytest.mark.parametrize('required,selected', [(1, 1), (1, 2), (0, 0), (0, None)])
def test_met_over_target_and_zero_target_are_blocked(required, selected):
    summary = category_statistics(statistics([('美育', required, selected)]))
    assert enrollment_exclusion('美育', summary)


@pytest.mark.parametrize('required,selected', [(None, 0), (1, None), (-1, 0), (1, 'bad')])
def test_incomplete_category_statistics_block_only_enrollment(required, selected):
    summary = category_statistics(statistics([('美育', required, selected)]))
    assert not summary['rows'][0]['known']
    assert enrollment_exclusion('美育', summary)


def test_missing_category_is_not_assumed_below_target():
    summary = category_statistics(statistics([('德育', 2, 0)]))
    assert enrollment_exclusion('未知类别', summary)
    assert enrollment_exclusion('', summary)


def test_duplicate_category_labels_are_not_silently_merged():
    raw = statistics([('德育', 2, 0)])
    raw['statistical']['61|其他组'] = {'77|德育': {'assessmentCount': 1, 'selectAssessmentCount': 1}}
    summary = category_statistics(raw)
    assert enrollment_exclusion('德育', summary)
    assert all(not row['known'] for row in summary['rows'])


@pytest.mark.parametrize('raw', [None, [], {}, {'statistical': []}, {'statistical': {'bad': []}}])
def test_unrecognized_statistics_are_safe(raw):
    summary = category_statistics(raw)
    assert not summary['rows']
    assert enrollment_exclusion('德育', summary)


def course_raw(id, category):
    return {'id': id, 'courseName': category + '课程' + str(id),
            'courseNewKind2': {'kindName': category},
            'courseStartDate': '2099-10-10 10:00:00',
            'courseSelectStartDate': '2000-01-01 00:00:00',
            'courseSelectEndDate': '2099-01-01 00:00:00',
            'courseCurrentCount': 0, 'courseMaxCount': 100,
            'courseSignConfig': {'signPointList': [{'lat': 40, 'lng': 116, 'radius': 8}],
                                 'signStartDate': '2000-01-01 00:00:00',
                                 'signEndDate': '2099-01-01 00:00:00',
                                 'signOutStartDate': '2000-01-01 00:00:00',
                                 'signOutEndDate': '2099-01-01 00:00:00'}}


@pytest.fixture
def mobile(tmp_path, monkeypatch):
    bridge = FakeBridge()
    bridge.values.update(login_ok=True, monitor_enabled=True)
    store = engine.AndroidStore(tmp_path)
    monkeypatch.setattr(engine, '_bridge', bridge)
    monkeypatch.setattr(engine, '_store', store)
    store.init()
    store.save_users([{'username': '25377121', 'enabled': True, 'campus': '北京'}])
    runner = AutomationRunner(store)
    monkeypatch.setattr(engine, '_runner', runner)
    monkeypatch.setattr(engine, '_last_refresh', time.monotonic())
    calls = []
    def sign(username, course, action):
        calls.append((action, course.id))
        return ActionResult(username, action, course.id, True, 'offline fake')
    monkeypatch.setattr(runner, '_sign_for_user', sign)
    client = SimpleNamespace(query_statistics=lambda: runner.cache.load_statistics(engine._account()))
    monkeypatch.setattr(runner, '_with_reauth', lambda username, operation: operation(client))
    monkeypatch.setattr(runner, '_refresh_user_cache', lambda username: None)
    def select(user, id):
        calls.append(('select', id))
        chosen = runner.cache.load_selected(user.username)
        course = next(c for c in runner.cache.load_courses() if c['id'] == id)
        runner.cache.save_selected(user.username, chosen + [course])
        raw = runner.cache.load_statistics(user.username)
        for categories in raw['statistical'].values():
            for key, item in categories.items():
                if key.split('|')[-1] == course['courseNewKind2']['kindName']:
                    item['selectAssessmentCount'] += 1
        runner.cache.save_statistics(user.username, raw)
        return ActionResult(user.username, 'select', id, True, 'offline fake')
    monkeypatch.setattr(runner, '_select_for_user', select)
    return bridge, runner, calls, monkeypatch


def test_live_tick_blocks_met_category_keeps_other_enrollment_and_attendance(mobile):
    bridge, runner, calls, _ = mobile
    runner.cache.save_statistics('25377121', statistics([('安全健康', 1, 1), ('德育', 2, 0)]))
    runner.cache.save_courses([course_raw(1, '安全健康'), course_raw(2, '德育')])
    runner.cache.save_selected('25377121', [course_raw(9, '安全健康')])
    result = engine.tick()
    assert result['ok']
    assert ('select', 1) not in calls
    assert ('select', 2) in calls
    assert ('sign', 9) in calls and ('signout', 9) in calls
    view = json.loads(bridge.values['category_statistics'])
    assert view['username'] == '25377121'
    assert view['rows'][1]['selected'] == 1


def test_live_tick_rechecks_each_success_in_the_same_round(mobile):
    _, runner, calls, _ = mobile
    runner.cache.save_statistics('25377121', statistics([('美育', 1, 0)]))
    runner.cache.save_courses([course_raw(1, '美育'), course_raw(2, '美育')])
    engine.tick()
    assert [id for action, id in calls if action == 'select'] == [1]


def test_same_round_reservation_blocks_extra_course_even_if_statistics_lag(mobile):
    _, runner, calls, monkeypatch = mobile
    runner.cache.save_statistics('25377121', statistics([('美育', 1, 0)]))
    runner.cache.save_courses([course_raw(1, '美育'), course_raw(2, '美育')])
    def delayed_select(user, id):
        calls.append(('select', id))
        return ActionResult(user.username, 'select', id, True, 'offline lag fixture')
    monkeypatch.setattr(runner, '_select_for_user', delayed_select)
    engine.tick()
    assert [id for action, id in calls if action == 'select'] == [1]


def test_failed_enrollment_does_not_consume_category_quota(mobile):
    _, runner, calls, monkeypatch = mobile
    runner.cache.save_statistics('25377121', statistics([('美育', 1, 0)]))
    runner.cache.save_courses([course_raw(1, '美育'), course_raw(2, '美育')])
    def fail(user, id):
        calls.append(('select', id))
        return ActionResult(user.username, 'select', id, False, 'offline business failure', terminal=True)
    monkeypatch.setattr(runner, '_select_for_user', fail)
    engine.tick()
    assert [id for action, id in calls if action == 'select'] == [1, 2]


def test_statistics_network_error_does_not_stop_attendance(mobile):
    bridge, runner, calls, monkeypatch = mobile
    runner.cache.save_statistics('25377121', statistics([('美育', 1, 0)]))
    runner.cache.save_courses([course_raw(1, '美育')])
    runner.cache.save_selected('25377121', [course_raw(9, '美育')])
    def no_stats(username, operation):
        raise OSError('offline network fixture')
    monkeypatch.setattr(runner, '_refresh_user_cache', lambda username: no_stats(username, None))
    engine.tick()
    assert ('select', 1) not in calls
    assert ('sign', 9) in calls and ('signout', 9) in calls
    assert bridge.values['statistics_error']


def test_current_account_statistics_do_not_use_other_students_targets(mobile):
    bridge, runner, calls, _ = mobile
    runner.cache.save_statistics('25377121', statistics([('美育', 1, 1)]))
    runner.cache.save_statistics('25377122', statistics([('美育', 3, 0)]))
    runner.cache.save_courses([course_raw(1, '美育')])
    runner.store.save_users([{'username': '25377122', 'enabled': True, 'campus': '北京'}])
    bridge.values['username'] = '25377122'
    result = engine.tick()
    assert ('select', 1) in calls
    assert result['category_statistics']['username'] == '25377122'
    assert result['category_statistics']['rows'][0]['required'] == 3


def test_category_resumes_after_school_count_drops_below_target(mobile):
    _, runner, calls, _ = mobile
    runner.cache.save_statistics('25377121', statistics([('美育', 1, 1)]))
    held=course_raw(9, '美育')
    held['courseSignConfig']['signStartDate']='2099-01-01 00:00:00'
    held['courseSignConfig']['signOutStartDate']='2099-01-01 00:00:00'
    runner.cache.save_selected('25377121', [held])
    runner.cache.save_courses([course_raw(1, '美育')])
    engine.tick()
    assert not calls
    runner.cache.save_statistics('25377121', statistics([('美育', 1, 0)]))
    runner.cache.save_selected('25377121', [])
    engine.tick()
    assert calls == [('select', 1)]


def test_manual_selection_can_override_category_limit(mobile):
    _, runner, calls, _ = mobile
    runner.cache.save_statistics('25377121', statistics([('美育', 1, 1)]))
    runner.cache.save_courses([course_raw(1, '美育')])
    assert engine._manual('select', 1)['ok']
    assert calls == [('select', 1)]
