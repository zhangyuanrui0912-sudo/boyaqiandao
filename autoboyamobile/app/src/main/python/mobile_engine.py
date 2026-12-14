"""Android shell for an unmodified AutoBoya core.

Only platform storage/UI and the user-requested interest/category gates are implemented
here. Authentication, wire crypto, candidate rules, random coordinates,
failure limits, and sign API calls remain upstream code.
"""
from __future__ import annotations

import base64
import json
import logging
import math
import os
import threading
import time
import httpx
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from autoboya.auth import AuthClient
from autoboya.bykc import parse_course
from autoboya.cache import serialize_course
from autoboya.exceptions import (CaptchaRequired, LoginError, SessionExpired, BoyaApiError,
                                AlreadySelected, CourseFull, CourseNotOpen, SelectionLimitReached)
from autoboya.logging import redact
from autoboya.models import UserRecord, ActionResult, AutomationDecision
from autoboya.scheduler import AutomationRunner, journal_key, course_matches_user_campus
from autoboya.session import save_session, ensure_bykc_client, force_login_bykc_client
from autoboya.storage import AutoBoyaStore
from mobile_statistics import category_statistics, enrollment_exclusion
from mobile_attendance import attendance, course_key
from mobile_license import verify_code
from mobile_rush import RetryGate, semester_window, rush_phase, rush_eligible, opening, retry_after
from autoboya.rules import parse_dt, has_autonomous_sign
from mobile_network import configure_client, is_transient_error, network_error_message

_lock = threading.RLock()
_store = None
_runner = None
_bridge = None
_pending = None
_last_refresh = 0.0
_next_normal = 0.0
_prepared = {}
_pulse_account = ''


class LicenseRequired(ValueError):
    pass


class EnrollmentDeferred(ValueError):
    pass


class RefreshDeferred(Exception):
    """A failed read is cooling down; no request has been sent."""
    pass


def _configure_connection(client):
    mode = str(_bridge.text('network_mode', 'auto'))
    if mode not in {'auto', 'direct', 'vpn'}:
        mode = 'auto'
    def report(message):
        _bridge.put('network_status', message)
        _bridge.log(message)
    return configure_client(client, can_retry=lambda: not _opening_priority(60),
                            route_mode=mode, report=report)


def check_license(username, code):
    if username != _account() and not verify_code(code):
        raise LicenseRequired('更改学号需要当前小时的 8 位许可码')


class AndroidStore(AutoBoyaStore):
    def load_unsafe_password(self, username):
        # Upstream password_for fallback hook; no plaintext secrets.json.
        return str(_bridge.loadSecure('password_' + username)) or None

    def load_json(self, relative, default=None):
        if relative.startswith('sessions/'):
            saved = str(_bridge.loadSecure(relative))
            return json.loads(saved) if saved else default
        return super().load_json(relative, default)

    def save_json(self, relative, value, mode=None):
        if relative.startswith('sessions/'):
            _bridge.saveSecure(relative, json.dumps(value))
            return
        super().save_json(relative, value, mode)


class AndroidLogs(logging.Handler):
    def emit(self, record):
        try:
            _bridge.log(redact(record.getMessage()))
        except Exception:
            pass


class MobileRunner(AutomationRunner):
    """Keep a semester scope and preserve accepted actions if a later read fails."""
    def __init__(self, store):
        super().__init__(store)
        self.clients = {}
        self.gates = {}
        self.defer_refresh = False
        self.automatic = False
        self.last_attendance_sync = 0.0
        self.read_failures = {}

    def _read_with_backoff(self, key, operation):
        state = self.read_failures.get(key, {})
        remaining = state.get('until', 0) - time.monotonic()
        if remaining > 0:
            raise RefreshDeferred(f"{state['message']}；约 {math.ceil(remaining)} 秒后自动重试")
        try:
            result = operation()
        except Exception as exc:
            if is_transient_error(exc):
                failures = state.get('failures', 0) + 1
                delay = min(300, 60 * 2 ** min(failures - 1, 3))
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.headers.get('Retry-After'):
                    delay = max(delay, retry_after(exc.response.headers['Retry-After'], time.time()))
                message = network_error_message(exc)
                self.read_failures[key] = dict(failures=failures, until=time.monotonic()+delay, message=message)
                _bridge.log(f'{key[1]}失败：{message}；约 {math.ceil(delay)} 秒后自动重试')
            raise
        self.read_failures.pop(key, None)
        return result

    def gate(self, username):
        if username not in self.gates:
            self.gates[username] = RetryGate(self.store, username, time.time, time.monotonic)
        return self.gates[username]

    def close_clients(self):
        for client in self.clients.values():
            client.client.close()
        self.clients.clear()
        self.read_failures.clear()

    def _with_reauth(self, username, operation):
        remaining = self.gate(username).state.get('server_until', 0) - time.time()
        if remaining > 0:
            raise RefreshDeferred(f'学校要求暂缓请求；约 {math.ceil(remaining)} 秒后自动重试')
        try:
            if username not in self.clients:
                self.clients[username] = _configure_connection(ensure_bykc_client(self.store, username))
            client = self.clients[username]
            try:
                return operation(client)
            except SessionExpired:
                client.client.close()
                self.clients.pop(username, None)
                self.clients[username] = _configure_connection(force_login_bykc_client(self.store, username))
                return operation(self.clients[username])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429 or (exc.response.status_code == 503 and exc.response.headers.get('Retry-After')):
                gate = self.gate(username)
                gate.state['global_until'] = max(gate.state.get('global_until', 0),
                    time.time() + retry_after(exc.response.headers.get('Retry-After'), time.time()))
                gate.state['server_until'] = gate.state['global_until']
                gate.save()
            raise

    def _refresh_user_cache(self, username):
        def fetch(client):
            start, end = semester_window(client.get_all_config())
            chosen = client.query_chosen_courses(start, end)
            # Chosen-course summaries can omit the attendance configuration.
            catalog = {c.id: c for c in self.cache.parsed_courses()}
            for i, course in enumerate(chosen):
                if not course.sign_config.get('signOutEndDate'):
                    detail = catalog.get(course.id)
                    if not detail or not detail.sign_config.get('signOutEndDate'):
                        try:
                            detail = client.query_course_detail(course.id)
                        except httpx.HTTPStatusError:
                            raise
                        except Exception:
                            detail = None
                    if detail:
                        merged = dict(detail.raw)
                        merged.update({k: v for k, v in course.raw.items() if v is not None and v != ''})
                        # Personal attendance comes ONLY from this selected
                        # record, including an explicit null/cleared result.
                        merged['checkin'] = course.raw.get('checkin')
                        merged['courseSignConfig'] = dict(detail.sign_config,
                            **{k: v for k, v in course.sign_config.items() if v is not None and v != ''})
                        chosen[i] = parse_course(merged)
            return start, end, chosen, client.query_statistics()
        start, end, chosen, stats = self._read_with_backoff((username, '已选与考勤刷新'),
            lambda: self._with_reauth(username, fetch))
        checked_at = int(time.time() * 1000)
        for course in chosen:
            course.raw['_mobile_school_checked_at'] = checked_at
            course.raw.pop('_mobile_attendance_missing', None)
        self.cache.save_selected(username, chosen)
        self.cache.save_statistics(username, stats)
        scopes = self.store.load_json('cache/mobile_scopes.json', {})
        scopes[username] = start + '|' + end
        self.store.save_json('cache/mobile_scopes.json', scopes)
        self.last_attendance_sync = time.monotonic()
        _statistics_refreshed()

    def refresh_once(self):
        users = [u for u in self.store.user_records() if u.enabled]
        if not users:
            return
        catalog_error = None
        try:
            courses = self._read_with_backoff((users[0].username, '课程目录刷新'),
                lambda: self._with_reauth(users[0].username, lambda client: client.query_courses()))
            self.cache.save_courses(courses)
        except Exception as exc:
            if not isinstance(exc, RefreshDeferred) and not is_transient_error(exc):
                raise
            catalog_error = exc
        # A catalog outage must not prevent refreshing personal attendance.
        for user in users:
            self._refresh_user_cache(user.username)
        if catalog_error is not None:
            raise catalog_error

    def _select_for_user(self, user, course_id):
        course = next((c for c in self.cache.parsed_courses() if c.id == course_id), None)
        if course is None:
            return ActionResult(user.username, 'select', course_id, False, '请刷新课程')
        gate = self.gate(user.username)
        if gate.item(course).get('done'):
            return ActionResult(user.username, 'select', course_id, True, '已报名')
        if gate.wait(course) > 0:
            return ActionResult(user.username, 'select', course_id, False, '等待重试或学校限制')
        try:
            if gate.item(course).get('uncertain'):
                self._refresh_user_cache(user.username)
                if any(int(c.get('id', 0)) == course_id for c in self.cache.load_selected(user.username)):
                    _remember_selection(course)
                    gate.success(course)
                    return ActionResult(user.username, 'select', course_id, True, '已确认报名成功')
                gate.checked_absent(course)
            def submit(client):
                # Recheck after authentication/reconciliation, right before POST.
                if gate.wait(course) > 0:
                    raise EnrollmentDeferred('等待下一次允许请求')
                if self.automatic and (not _flag('monitor_enabled') or not _flag('auto_select', True)
                                       or str(_bridge.intent(course_id)) != 'want'):
                    raise EnrollmentDeferred('已暂停报名')
                if self.automatic and opening(course) and datetime.now() < opening(course):
                    raise CourseNotOpen('尚未开放报名')
                if self.automatic:
                    deadline = parse_dt(course.select_end)
                    if not deadline or datetime.now() > deadline:
                        raise EnrollmentDeferred('报名已结束')
                    if parse_dt(course.course_end) and datetime.now() >= parse_dt(course.course_end):
                        raise EnrollmentDeferred('课程已结束')
                    if self.defer_refresh and rush_phase(course, datetime.now()) != 'rush':
                        raise EnrollmentDeferred('开抢加速已结束')
                    if enrollment_exclusion(course.category, _category_summary()):
                        raise EnrollmentDeferred('分类名额已足够或记录待核对')
                gate.begin(course)
                return self._timed_select(client, course)
            self._with_reauth(user.username, submit)
        except EnrollmentDeferred as exc:
            return ActionResult(user.username, 'select', course_id, False, str(exc))
        except AlreadySelected:
            pass  # Explicit server confirmation; do not count it as a failure.
        except (LoginError, CaptchaRequired) as exc:
            _bridge.put('auth_needed', True)
            return ActionResult(user.username, 'select', course_id, False, str(exc))
        except Exception as exc:
            gate.failure(course, exc)
            return ActionResult(user.username, 'select', course_id, False, network_error_message(exc),
                                terminal=gate.item(course).get('blocked', False))
        _remember_selection(course)
        gate.success(course)
        self._refresh_after_action(user.username)
        return ActionResult(user.username, 'select', course_id, True, '报名成功')

    def _timed_select(self, client, course):
        """Measure request dispatch, not the earlier timer wake-up.

        HTTPX's request hook is before the transport; it cannot measure school
        arrival time. No logging or disk I/O is done inside that hook.
        """
        started = time.monotonic()
        sample = {'course_id': course.id, 'opening': course.select_start,
                  'call_at_ms': round(time.time()*1000), 'basis': '业务调用'}
        transport = getattr(client, 'client', None)
        hooks = transport.event_hooks['request'] if isinstance(transport, httpx.Client) else None
        def dispatched(request):
            if 'choseCourse' in request.url.path and 'request_at_ms' not in sample:
                sample.update(request_at_ms=round(time.time()*1000), basis='HTTP发送前')
        if hooks is not None:
            hooks.append(dispatched)
        try:
            result = client.select_course(course.id)
            sample['result'] = '接口成功'
            return result
        except Exception as exc:
            sample['result'] = type(exc).__name__
            raise
        finally:
            if hooks is not None:
                hooks.remove(dispatched)
            sample['elapsed_ms'] = round((time.monotonic()-started)*1000)
            sample['finished_at_ms'] = round(time.time()*1000)
            stamp = sample.get('request_at_ms', sample['call_at_ms'])
            sample['offset_ms'] = stamp-round(opening(course).timestamp()*1000) if opening(course) else None
            try:
                path = 'cache/mobile_request_timing.json'
                history = self.store.load_json(path, {})
                history[_account()] = (history.get(_account(), []) + [sample])[-100:]
                self.store.save_json(path, history)
                offset = f"{sample['offset_ms']:+d} ms" if sample['offset_ms'] is not None else '未知'
                note = f"课程 #{course.id}：{sample['basis']}距开放 {offset}，调用耗时 {sample['elapsed_ms']} ms（手机时钟）"
                _bridge.put('last_rush_timing', note)
                _bridge.log(note)
            except Exception:
                # Telemetry must never turn an accepted enrollment into failure.
                pass

    def execute_decisions(self, decisions):
        results = []
        for decision in decisions:
            if self.gate(_account()).state.get('server_until', 0) > time.time():
                break
            if decision.action != 'select':
                results.extend(super().execute_decisions([decision]))
                continue
            if not _flag('monitor_enabled') or not _flag('auto_select', True):
                continue
            course = next((c for c in self.cache.parsed_courses() if c.id == decision.course_id), None)
            user = self.store.get_user(_account())
            if (not course or not user or str(_bridge.intent(course.id)) != 'want'
                    or not course_matches_user_campus(course, user)
                    or any(c.id == course.id for c in _chosen_courses())
                    or self.gate(user.username).wait(course) > 0):
                continue
            self.automatic = True
            try:
                results.append(self._select_for_user(user, course.id))
            finally:
                self.automatic = False
        return results

    def _sign_for_user(self, username, course, action):
        if not course or not course.sign_config.get('signPointList'):
            return ActionResult(username, action, course.id if course else 0, False, '缺少签到配置')
        from autoboya.rules import random_point_in_radius
        point = course.sign_config['signPointList'][-1]
        lat, lng = random_point_in_radius(float(point['lat']), float(point['lng']), float(point.get('radius') or 8))
        try:
            self._with_reauth(username, lambda client: client.sign_course(course.id, lat, lng, 1 if action == 'sign' else 2))
        except Exception as exc:
            return ActionResult(username, action, course.id, False, network_error_message(exc))
        path = 'cache/mobile_attendance.json'
        saved = self.store.load_json(path, {})
        saved.setdefault(username, {}).setdefault(course_key(course), {})[action] = True
        self.store.save_json(path, saved)
        self._refresh_after_action(username)
        return ActionResult(username, action, course.id, True, '签到成功' if action == 'sign' else '签退成功')

    def _refresh_after_action(self, username):
        if self.defer_refresh:
            return
        try:
            self._refresh_user_cache(username)
        except Exception as exc:
            _bridge.put('statistics_error', '操作成功，课程刷新失败，请重试')
            if not isinstance(exc, RefreshDeferred):
                _bridge.log('操作成功，后续刷新失败：' + network_error_message(exc))


def initialize(root, bridge):
    global _bridge, _store, _runner
    with _lock:
        if _store is not None:
            return
        _bridge = bridge
        os.environ['AUTOBOYA_HOME'] = str(root)
        os.environ['TZ'] = 'Asia/Shanghai'
        if hasattr(time, 'tzset'):
            time.tzset()
        _store = AndroidStore(Path(str(root)))
        _store.init()
        _runner = MobileRunner(_store)
        logger = logging.getLogger('autoboya')
        logger.setLevel(logging.INFO)
        logger.addHandler(AndroidLogs())


def _account():
    return str(_bridge.text('username', '00000000'))


def _flag(name, default=False):
    return bool(_bridge.flag(name, default))


def _captcha(exc):
    return {'ok': False, 'captcha': True,
            'image': base64.b64encode(exc.challenge.image_path.read_bytes()).decode(),
            'message': '请填写学校验证码后继续登录'}


def _begin_login(args):
    global _pending
    username = str(args.get('username', '')).strip()
    if not username.isdigit() or not 8 <= len(username) <= 10:
        raise ValueError('请输入 8 至 10 位学号')
    if username == '00000000':
        raise ValueError('请先点“更改学号”，填写你的学号')
    check_license(username, args.get('license_code', ''))
    password = str(args.get('password', ''))
    if not password:
        raise ValueError('请输入密码')
    previous = _account()
    if isinstance(_runner, MobileRunner):
        _runner.close_clients()
    _bridge.put('login_ok', False)
    _bridge.put('auth_needed', True)
    if previous != username:
        _runner.cache.save_courses([])
        _store.save_json('cache/selected.json', {})
        _bridge.put('courses', '[]')
        _bridge.put('selected', '[]')
        _bridge.put('statistics', '{}')
        _bridge.put('category_statistics', '{}')
        _bridge.put('statistics_at', 0)
        _bridge.put('statistics_error', '')
        _bridge.put('refresh_error', '')
    _bridge.put('username', username)
    _bridge.saveSecure('password_' + username, password)
    # This app intentionally has one active account.
    _store.save_users([asdict(UserRecord(username, password_ref='android-keystore', campus=args.get('campus', '北京'))) ])
    client = AuthClient(_store)
    _pending = (client, username, password)
    try:
        client.preflight_login()
    except CaptchaRequired as exc:
        return _captcha(exc)
    return _complete_login({'captcha': ''})


def _complete_login(args):
    global _pending, _last_refresh
    if _pending is None:
        raise LoginError('登录过程已结束，请重新输入账号密码')
    client, username, password = _pending
    try:
        session = client.login(username, password, captcha=str(args.get('captcha', '')).strip() or None)
    except CaptchaRequired as exc:
        return _captcha(exc)
    save_session(_store, session)
    _bridge.put('auth_needed', False)
    _bridge.put('login_ok', True)
    _bridge.put('licensed_' + username, True)
    _bridge.put('error', '')
    _pending = None
    _last_refresh = 0.0
    _bridge.log('学校登录成功')
    return {'ok': True, 'message': '登录成功，请返回首页刷新课程'}


def _attendance_views(chosen):
    account = _account()
    path = 'cache/mobile_attendance.json'
    saved = _store.load_json(path, {})
    changed = account not in saved
    ledger = saved.setdefault(account, {})
    journal = _store.load_json('cache/action_journal.json', {})
    result = {}
    changes = []
    for course in chosen:
        key = course_key(course)
        evidence = attendance(course, account, journal, ledger.get(key))
        flags = dict(ledger.get(key, {}), sign=evidence['sign'], signout=evidence['signout'])
        code = {'completed': 1, 'failed': 4}.get(evidence['outcome'])
        if code in (1, 4) and not evidence['school_record_missing']:
            # These are normalized counting outcomes, not the raw school code.
            # Migrate the prior 1/4 ledger without duplicating change notices.
            previous = flags.get('last_counted_attendance', flags.get('last_confirmed_checkin'))
            if previous in (1, 4) and previous != code:
                changes.append((course, previous, code, evidence))
            flags['last_counted_attendance'] = code
        flags['school_checked_at'] = evidence['school_checked_at']
        changed |= ledger.get(key) != flags
        ledger[key] = flags
        result[key] = evidence
    if changed:
        _store.save_json(path, saved)
    for course, previous, code, evidence in changes:
        before, after = ('通过' if previous == 1 else '按缺勤计'), ('通过' if code == 1 else '按缺勤计')
        message = f"{course.name}：考勤计次 {before} → {after}（学校：{evidence['school_attendance']}），分类进度已重新计算"
        _bridge.log(message)
        _bridge.emit('attention', '学校考勤已修改', message, course.id)
        history_path = 'cache/mobile_attendance_changes.json'
        history = _store.load_json(history_path, {})
        entries = history.setdefault(account, [])
        entries.append({'course_id': course.id, 'course_start': course.course_start,
                        'before': previous, 'after': code,
                        'school_checkin': evidence['school_checkin'],
                        'school_attendance': evidence['school_attendance'],
                        'detected_at': int(time.time()*1000)})
        history[account] = entries[-200:]
        _store.save_json(history_path, history)
    return result


def _remember_selection(course):
    path = 'cache/mobile_selections.json'
    pending = _store.load_json(path, {})
    original_pending = json.dumps(pending, sort_keys=True)
    raw = dict(serialize_course(course))
    raw['_mobile_scope'] = _store.load_json('cache/mobile_scopes.json', {}).get(_account(), '')
    pending.setdefault(_account(), {})[str(course.id)] = raw
    if json.dumps(pending, sort_keys=True) != original_pending:
        _store.save_json(path, pending)


def _chosen_courses():
    chosen = [parse_course(x) for x in _runner.cache.load_selected(_account())]
    path = 'cache/mobile_selections.json'
    pending = _store.load_json(path, {})
    original_pending = json.dumps(pending, sort_keys=True)
    tickets = pending.setdefault(_account(), {})
    scope = _store.load_json('cache/mobile_scopes.json', {}).get(_account(), '')
    ids = {str(c.id) for c in chosen}
    for key, raw in list(tickets.items()):
        if key in ids or raw.get('_mobile_scope', '') != scope:
            del tickets[key]
        else:
            chosen.append(parse_course(raw))
    if json.dumps(pending, sort_keys=True) != original_pending:
        _store.save_json(path, pending)
    # Retain history when school rows disappear, but mark missing attendance
    # unverified. A new semester starts a new roster.
    path = 'cache/mobile_rosters.json'
    rosters = _store.load_json(path, {})
    original_rosters = json.dumps(rosters, sort_keys=True)
    roster = rosters.setdefault(_account(), {'scope': scope, 'courses': {}})
    if roster['scope'] != scope:
        roster = rosters[_account()] = {'scope': scope, 'courses': {}}
    active = {course_key(c): c for c in chosen}
    from autoboya.rules import parse_dt
    for key, raw in list(roster['courses'].items()):
        old = parse_course(raw)
        start = parse_dt(old.course_start)
        if key not in active and (start is None or start <= datetime.now()):
            old.raw['_mobile_attendance_missing'] = True
            active[key] = old
    roster['courses'] = {key: serialize_course(c) for key, c in active.items()}
    if json.dumps(rosters, sort_keys=True) != original_rosters:
        _store.save_json(path, rosters)
    return list(active.values())


def _category_summary():
    chosen = _chosen_courses()
    evidence = _attendance_views(chosen)
    views = [dict(id=c.id, category=c.category, course_start=c.course_start or '',
                  **evidence[course_key(c)]) for c in chosen]
    summary = category_statistics(_runner.cache.load_statistics(_account()), views)
    if str(_bridge.text('statistics_error', '')):
        for row in summary['rows']:
            row.update(known=False, met=False, remaining=None, status='学校考勤刷新失败，暂缓报名')
    return summary


def _view(course, statistics, evidence=None):
    now = datetime.now()
    journal = _store.load_json('cache/action_journal.json', {})
    result = {
        'id': course.id, 'name': course.name, 'location': course.location,
        'category': course.category, 'course_start': course.course_start or '',
        'course_end': course.course_end or '', 'select_start': course.select_start or '',
        'select_end': course.select_end or '', 'current_count': course.current_count,
        'max_count': course.max_count, 'selected': course.selected,
        'sign_method': course.sign_method, 'sign_config': course.sign_config,
        'autonomous_sign': has_autonomous_sign(course),
        'intent': str(_bridge.intent(course.id)), 'status': str(_bridge.state(course.id)),
        'failure_count': 0,
    }
    if evidence is not None:
        result.update(evidence)
    from autoboya.rules import auto_select_exclusion_reason
    result['exclusion'] = auto_select_exclusion_reason(course, now, ignore_selected=True) or ''
    result['quota_exclusion'] = enrollment_exclusion(course.category, statistics) or ''
    if isinstance(_runner, MobileRunner):
        retry = _runner.gate(_account()).item(course)
        result['retry_note'] = ('学校限制：' + retry.get('reason', '') if retry.get('blocked')
                               else '报名结果待确认' if retry.get('uncertain') else '')
    return result


def snapshot():
    courses = _runner.cache.parsed_courses()
    chosen = _chosen_courses()
    statistics = _runner.cache.load_statistics(_account())
    evidence = _attendance_views(chosen)
    categories = _category_summary()
    categories['username'] = _account()
    categories['error'] = str(_bridge.text('statistics_error', ''))
    now = datetime.now()
    return {'ok': True, 'courses': [_view(c, categories) for c in courses
            if not parse_dt(c.course_end) or now < parse_dt(c.course_end)],
            'selected': [_view(c, categories, evidence[course_key(c)]) for c in chosen],
            'statistics': statistics, 'category_statistics': categories, 'core_version': '0.1.5'}


def allowed_decisions(decisions, wanted, auto_select):
    """Only select is gated: sign/signout must survive a paused enrollment queue."""
    return [d for d in decisions if d.action != 'select' or (auto_select and d.course_id in wanted)]


def _publish():
    data = snapshot()
    _bridge.put('courses', json.dumps(data['courses'], ensure_ascii=False))
    _bridge.put('selected', json.dumps(data['selected'], ensure_ascii=False))
    _bridge.put('statistics', json.dumps(data['statistics'], ensure_ascii=False))
    _bridge.put('category_statistics', json.dumps(data['category_statistics'], ensure_ascii=False))
    _bridge.scheduleReminders(json.dumps(data['selected'], ensure_ascii=False))
    return data


def _statistics_refreshed():
    _bridge.put('statistics_at', int(time.time() * 1000))
    _bridge.put('statistics_error', '')


def _refresh_statistics():
    """Only the new enrollment gate needs this read-only pre-round refresh.

    If statistics fail, block enrollment but keep sign/signout decisions alive.
    """
    try:
        # Attendance and totals must cover the same fresh selected-course list.
        _runner._refresh_user_cache(_account())
        _statistics_refreshed()
        return True
    except Exception as exc:
        _bridge.put('statistics_error', network_error_message(exc))
        if not isinstance(exc, RefreshDeferred):
            _bridge.log('考勤核对失败，暂缓报名：' + network_error_message(exc))
        if isinstance(exc, (LoginError, SessionExpired)):
            _bridge.put('auth_needed', True)
        return False


def _detect_external_drop(previous):
    """Only compare successful complete refreshes for upcoming courses.

    A request failure never implies withdrawal. Past courses disappearing at a
    semester boundary are not treated as manual cancellation.
    """
    current = {c.id for c in [parse_course(x) for x in _runner.cache.load_selected(_account())]}
    from autoboya.rules import parse_dt
    now = datetime.now()
    for old in previous:
        start = parse_dt(old.get('course_start'))
        pending = _store.load_json('cache/mobile_selections.json', {}).get(_account(), {})
        if str(old.get('id')) in pending:
            continue
        if int(old.get('id', 0)) not in current and start is not None and start > now:
            course_id = int(old['id'])
            _bridge.ignore(course_id)
            _bridge.state(course_id, '已从已选列表移除，不再自动报名')
            _bridge.log(f'检测到已选课程移除 #{course_id}，已禁止自动重报')


def tick(force=False):
    global _last_refresh
    if not _flag('login_ok') or _flag('auth_needed'):
        return {'ok': False, 'message': '请打开登录页完成学校登录'}
    now = time.monotonic()
    refresh_attempted = False
    refresh_ready = not bool(str(_bridge.text('refresh_error', '')))
    # Same core refresh interval as the desktop runner. UI refresh is explicit.
    if force or not refresh_ready or _last_refresh == 0.0 or now - _last_refresh >= 3600:
        refresh_attempted = True
        previous = json.loads(str(_bridge.text('selected', '[]')))
        try:
            _runner.refresh_once()
        except Exception as exc:
            if not isinstance(exc, RefreshDeferred) and not is_transient_error(exc):
                raise
            refresh_ready = False
            _bridge.put('refresh_error', network_error_message(exc))
            _bridge.put('statistics_error', '本次刷新未完成，暂缓报名；保留上次已选与考勤记录')
        else:
            refresh_ready = True
            _bridge.put('refresh_error', '')
            _statistics_refreshed()
            _detect_external_drop(previous)
            _last_refresh = time.monotonic()
            _bridge.put('refresh_at', int(time.time() * 1000))
            courses = _runner.cache.parsed_courses()
            seen = set(json.loads(str(_bridge.text('seen_' + _account(), '[]'))))
            fresh = [c for c in courses if c.id not in seen]
            if fresh:
                _bridge.emit('discovery', '发现 ' + str(len(fresh)) + ' 门课程', '默认按原规则自动报名；不想报的课程请设为“不再报”', 0)
            seen.update(c.id for c in courses)
            _bridge.put('seen_' + _account(), json.dumps(sorted(seen)))
    # Revisit ALL selected courses, including previously passed courses, even
    # when every quota is met or automatic enrollment is paused.
    stats_attempted = refresh_attempted
    stats_ready = refresh_ready
    if not stats_attempted and isinstance(_runner, MobileRunner) and time.monotonic() - _runner.last_attendance_sync >= 300:
        stats_attempted = True
        stats_ready = _refresh_statistics()
    decisions = _runner.scan_once()
    wanted = {c.id for c in _runner.cache.parsed_courses() if str(_bridge.intent(c.id)) == 'want'
              and (not parse_dt(c.course_end) or datetime.now() < parse_dt(c.course_end))}
    decisions = allowed_decisions(decisions, wanted, _flag('auto_select', True))
    decisions.sort(key=lambda d: d.action == 'select')
    if not stats_attempted and any(d.action == 'select' for d in decisions):
        stats_ready = _refresh_statistics()
    stats_ready = stats_ready and refresh_ready
    # Reserve successes within this round even if school statistics lag behind.
    # Re-read the original cache before EVERY submission, because the unchanged
    # core refreshes selected courses/statistics after each successful selection.
    reserved = {}
    initial = _category_summary()
    for row in initial['rows']:
        if row['known']:
            reserved[row['category']] = row['projected']
    _runner.log_heartbeat(decisions)
    results = []
    for decision in decisions:
        if not _flag('monitor_enabled'):
            break
        if isinstance(_runner, MobileRunner) and _runner.gate(_account()).state.get('server_until', 0) > time.time():
            break
        # Re-check user choice immediately before entering the unchanged core executor.
        if decision.action == 'select' and (not _flag('auto_select', True) or str(_bridge.intent(decision.course_id)) != 'want'):
            continue
        category = ''
        count_before = 0
        if decision.action == 'select':
            course = next((c for c in _runner.cache.parsed_courses() if c.id == decision.course_id), None)
            if not stats_ready or course is None:
                continue
            category = course.category.strip()
            current = _category_summary()
            if enrollment_exclusion(category, current, reserved.get(category)):
                continue
            row = next(row for row in current['rows'] if row['category'] == category)
            count_before = max(row['projected'], reserved.get(category, row['projected']))
        action_results = _runner.execute_decisions([decision])
        results.extend(action_results)
        if decision.action == 'select' and any(r.ok for r in action_results):
            _remember_selection(course)
            reserved[category] = count_before + 1
            if str(_bridge.text('statistics_error', '')):
                stats_ready = False
    _report_results(results)
    _bridge.put('heartbeat', int(time.time() * 1000))
    _bridge.put('error', str(_bridge.text('refresh_error', '')) or str(_bridge.text('statistics_error', '')))
    return _publish()


def _report_results(results):
    for result in results:
        message = redact(result.message)
        _bridge.state(result.course_id, ('接口返回成功：' if result.ok else '失败：') + message)
        _bridge.log(f'{result.action} #{result.course_id}: {message}')
        if result.ok:
            course = next((c for c in _runner.cache.parsed_courses() if c.id == result.course_id), None)
            name = course.name if course else f'课程 #{result.course_id}'
            when = course.course_start if course else '请查看已选列表'
            title = '已自动报名：' + name if result.action == 'select' else '签到/签退接口返回成功：' + name
            _bridge.emit('result', title, f'{name}\n上课：{when}\n{result.action} 接口返回成功，请以学校记录为准', result.course_id)
        elif 'CAPTCHA' in result.message or '验证码' in result.message or 'No stored password' in result.message:
            _bridge.put('auth_needed', True)
            _bridge.emit('attention', '需要重新登录', '请打开 App 处理验证码，签到监测服务仍保留，但请求暂无法完成', result.course_id)


def _rush_candidates():
    if not _flag('auto_select', True) or str(_bridge.text('refresh_error', '')):
        return []
    user = _store.get_user(_account())
    chosen = {c.id for c in _chosen_courses()}
    summary = _category_summary()
    return [c for c in _runner.cache.parsed_courses()
            if user and c.id not in chosen and str(_bridge.intent(c.id)) == 'want'
            and (not parse_dt(c.course_end) or datetime.now() < parse_dt(c.course_end))
            and opening(c) and rush_eligible(c) and course_matches_user_campus(c, user)
            and not enrollment_exclusion(c.category, summary)
            and not _runner.gate(user.username).item(c).get('done')
            and not _runner.gate(user.username).item(c).get('blocked')]


def _rush_key(course):
    return (_account(), course.id, course.select_start)


def _pulse_delay():
    now, mono = datetime.now(), time.monotonic()
    delay = 60.0 if _opening_priority() else min(60.0, max(0.001, _next_normal - mono))
    gate = _runner.gate(_account())
    cooldown = gate.state.get('global_until', 0) - time.time()
    if cooldown > 0:
        return max(1, math.ceil(min(60.0, max(0.001, cooldown)) * 1000))
    for course in _rush_candidates():
        phase = rush_phase(course, now)
        until_open = (opening(course) - now).total_seconds()
        if phase:
            prepared = _prepared.get(_rush_key(course), {})
            if not prepared.get('ready'):
                candidate = max(0.001, prepared.get('retry_at', 0) - mono)
            elif phase == 'prepare':
                candidate = max(0.001, until_open)
            else:
                candidate = max(0.001, gate.wait(course))
            delay = min(delay, candidate)
        elif until_open > 60:
            delay = min(delay, until_open - 60)
    # Disk/cache work above consumes part of the wait; do not add it to the
    # scheduled opening. ceil avoids waking early from integer truncation.
    return max(1, math.ceil((delay - (time.monotonic()-mono)) * 1000))


def _opening_priority(lead=5):
    if not _flag('auto_select', True) or not _flag('monitor_enabled'):
        return False
    wall = time.time()
    return any(k[0] == _account() and value.get('ready') and
               value['expires']-60-lead <= wall < value['expires'] and
               not value.get('attempted') and str(_bridge.intent(k[1])) == 'want'
               for k, value in _prepared.items())


def _pulse_response(result=None, minimum=1):
    result = {'ok': True} if result is None else result
    delay = max(minimum, _pulse_delay())
    result.update(next_delay_ms=delay, next_wake_at_ms=math.ceil(time.time()*1000)+delay)
    return result


def pulse():
    """One short service turn. Android schedules the next turn, never a busy loop."""
    global _next_normal, _pulse_account, _prepared, _last_refresh
    if not _flag('monitor_enabled') or not _flag('login_ok') or _flag('auth_needed'):
        return {'ok': False, 'next_delay_ms': 60000, 'message': '请登录并开启监测'}
    if _pulse_account != _account():
        _next_normal, _prepared, _pulse_account = 0.0, {}, _account()
    gate = _runner.gate(_account())
    if gate.state.get('global_until', 0) > time.time():
        _bridge.put('enrollment_mode', '等待下一次允许请求')
        return _pulse_response()
    now = datetime.now()
    # Initial startup needs a fresh catalog before opening times can be known.
    if not _runner.cache.parsed_courses() or _last_refresh == 0:
        result = {'ok': True}
        if time.monotonic() >= _next_normal:
            result = tick()
            _next_normal = time.monotonic() + 60
        return _pulse_response(result)
    targets = [c for c in _rush_candidates() if rush_phase(c, now)]
    if not targets:
        _bridge.put('enrollment_mode', '普通监测 · 每轮后等待 60 秒')
        # Bound memory and permit a later course schedule to prepare afresh.
        _prepared = {k: v for k, v in _prepared.items()
                     if v.get('expires', 0) > time.time()}
        result = {'ok': True}
        if time.monotonic() >= _next_normal:
            result = tick()
            _next_normal = time.monotonic() + 60
        return _pulse_response(result)

    pending = [c for c in targets if not _prepared.get(_rush_key(c), {}).get('ready')
               and _prepared.get(_rush_key(c), {}).get('retry_at', 0) <= time.monotonic()]
    if pending:
        _bridge.put('enrollment_mode', '开抢前准备 · 检查登录与名额')
        try:
            previous = json.loads(str(_bridge.text('selected', '[]')))
            _runner.refresh_once()
            _detect_external_drop(previous)
            _bridge.put('refresh_error', '')
            _bridge.put('error', '')
            _last_refresh = time.monotonic()
            _bridge.put('refresh_at', int(time.time() * 1000))
            _publish()
            # The refresh also prepares other courses opening in this window.
            for c in _rush_candidates():
                if rush_phase(c, datetime.now()):
                    _prepared[_rush_key(c)] = {'ready': True, 'expires': opening(c).timestamp()+60}
        except Exception as exc:
            _bridge.put('statistics_error', '开抢准备失败，稍后重试：' + network_error_message(exc))
            _bridge.put('refresh_error', network_error_message(exc))
            _bridge.put('error', network_error_message(exc))
            for c in pending:
                _prepared[_rush_key(c)] = {'ready': False, 'retry_at': time.monotonic()+10,
                                           'expires': opening(c).timestamp()+60}
            if isinstance(exc, (LoginError, SessionExpired)):
                _bridge.put('auth_needed', True)
            # A read outage must not skip due attendance work. Respect an
            # explicit server cooldown and preserve successful action journals.
            if not _flag('auth_needed') and gate.state.get('server_until', 0) <= time.time() and time.monotonic() >= _next_normal:
                _runner.defer_refresh = True
                try:
                    actions = [d for d in _runner.scan_once() if d.action != 'select']
                    _report_results(_runner.execute_decisions(actions))
                    _bridge.put('heartbeat', int(time.time()*1000))
                    _publish()
                finally:
                    _runner.defer_refresh = False
                _next_normal = time.monotonic() + 60
            return _pulse_response({'ok': False}, minimum=1000)

    results = []
    priority = _opening_priority()
    _runner.defer_refresh = True
    try:
        active = [c for c in _rush_candidates() if rush_phase(c, datetime.now()) == 'rush'
                  and _prepared.get(_rush_key(c), {}).get('ready')]
        _bridge.put('enrollment_mode', '开抢加速 · 最小间隔 1000 毫秒' if active else '已准备 · 等待报名开放')
        # Round-robin by last actual attempt; all courses share one POST budget.
        active.sort(key=lambda c: (gate.item(c).get('last', 0), opening(c), c.id))
        for c in active:
            if not _flag('monitor_enabled') or not _flag('auto_select', True):
                break
            if gate.wait(c) > 0 or str(_bridge.intent(c.id)) != 'want':
                continue
            results.extend(_runner.execute_decisions([AutomationDecision('select', c.id)]))
            if gate.item(c).get('last'):
                _prepared[_rush_key(c)]['attempted'] = True
            break
        # An opening-time first request goes ahead of other network work.
        # Resume normal attendance after that protected turn, not before POST.
        if not priority and time.monotonic() >= _next_normal:
            attendance_actions = [d for d in _runner.scan_once() if d.action != 'select']
            results.extend(_runner.execute_decisions(attendance_actions))
            _next_normal = time.monotonic() + 60
    finally:
        _runner.defer_refresh = False
    _report_results(results)
    _bridge.put('heartbeat', int(time.time()*1000))
    if results:
        _publish()
    return _pulse_response()


def _manual(action, course_id):
    if action == 'select':
        user = _store.get_user(_account())
        result = _runner._select_for_user(user, course_id)
    elif action in {'sign', 'signout'}:
        course = _runner._with_reauth(_account(), lambda client: client.query_course_detail(course_id))
        result = _runner._sign_for_user(_account(), course, action)
    elif action == 'drop':
        # User withdrawal is also a durable opt-out, even if the drop request fails.
        _bridge.ignore(course_id)
        _bridge.state(course_id, '已取消自动报名；正在提交退课')
        courses = [parse_course(x) for x in _runner.cache.load_selected(_account())]
        chosen = next((c for c in courses if c.id == course_id), None)
        if chosen is None:
            raise ValueError('请先刷新已选课程')
        chosen_id = chosen.raw.get('chosenCourseId') or course_id
        _runner._with_reauth(_account(), lambda client: client.drop_course(chosen_id))
        path = 'cache/mobile_selections.json'
        pending = _store.load_json(path, {})
        pending.get(_account(), {}).pop(str(course_id), None)
        _store.save_json(path, pending)
        path = 'cache/mobile_rosters.json'
        rosters = _store.load_json(path, {})
        rosters.get(_account(), {}).get('courses', {}).pop(course_key(chosen), None)
        _store.save_json(path, rosters)
        _runner._refresh_user_cache(_account())
        _statistics_refreshed()
        _bridge.state(course_id, '退课接口返回成功，后续不再自动报名')
        _bridge.log(f'退课接口返回成功 #{course_id}')
        _publish()
        return {'ok': True, 'message': '退课接口返回成功，请核对已选列表'}
    else:
        raise ValueError('未知操作')
    if result.ok and action in {'sign', 'signout'}:
        journal = _store.load_json('cache/action_journal.json', {})
        journal[journal_key(_account(), action, course_id)] = result.message
        _store.save_json('cache/action_journal.json', journal)
    _bridge.log(f'{action} #{course_id}: {redact(result.message)}')
    if result.ok and action == 'select':
        course = next((c for c in _runner.cache.parsed_courses() if c.id == course_id), None)
        if course:
            _remember_selection(course)
    if result.ok and action == 'select':
        course = next((c for c in _runner.cache.parsed_courses() if c.id == course_id), None)
        name = course.name if course else f'课程 #{course_id}'
        _bridge.emit('result', '报名接口返回成功：' + name, name + '\n请查看已选课程和开课时间', course_id)
    _publish()
    return {'ok': result.ok, 'message': ('接口返回成功：' if result.ok else '操作失败：') + redact(result.message)}


def dispatch(command, arguments='{}'):
    global _last_refresh, _prepared
    with _lock:
        try:
            args = json.loads(str(arguments))
            if command not in ('pulse', 'license') and _opening_priority(5 if command == 'snapshot' else 60):
                return json.dumps({'ok': False, 'message': '临近报名开放，正在优先抢课，请稍后再操作'}, ensure_ascii=False)
            if command == 'license':
                valid = verify_code(args.get('code', ''))
                result = {'ok': valid, 'message': '可以更改学号' if valid else '许可码错误或已过期，请获取当前小时的码'}
            elif command == 'login':
                result = _begin_login(args)
            elif command == 'captcha':
                result = _complete_login(args)
            elif command == 'tick':
                result = tick()
            elif command == 'pulse':
                result = pulse()
            elif command in {'refresh_selected', 'reconnect'}:
                if command == 'reconnect':
                    mode = args.get('mode', str(_bridge.text('network_mode', 'auto')))
                    if mode not in {'auto', 'direct', 'vpn'}:
                        raise ValueError('无效的连接方式')
                    _bridge.put('network_mode', mode)
                    _runner.close_clients()
                    _last_refresh, _prepared = 0.0, {}
                    _bridge.log('重新建立连接并核对已选记录；学校限流等待仍生效')
                if isinstance(_runner, MobileRunner):
                    # Explicit manual retry can bypass only local read backoff.
                    _runner.read_failures.pop((_account(), '已选与考勤刷新'), None)
                previous = json.loads(str(_bridge.text('selected', '[]')))
                _runner._refresh_user_cache(_account())
                _detect_external_drop(previous)
                _bridge.put('error', str(_bridge.text('refresh_error', '')))
                result = _publish()
                result['message'] = '已选与考勤已刷新。' + str(_bridge.text('network_status', ''))
            elif command == 'refresh':
                # Refresh explicitly without doing any enrollment/sign mutation.
                previous = json.loads(str(_bridge.text('selected', '[]')))
                _runner.refresh_once()
                _statistics_refreshed()
                _detect_external_drop(previous)
                _last_refresh = time.monotonic()
                _bridge.put('refresh_at', int(time.time() * 1000))
                _bridge.put('refresh_error', '')
                _bridge.put('error', '')
                result = _publish()
            elif command == 'snapshot':
                result = _publish()
            else:
                result = _manual(command, int(args['id']))
            return json.dumps(result, ensure_ascii=False)
        except Exception as exc:
            message = network_error_message(exc)
            _bridge.put('error', message)
            if command == 'refresh':
                _bridge.put('refresh_error', message)
                _bridge.put('statistics_error', '本次刷新未完成，暂缓报名；保留上次已选与考勤记录')
            elif command in {'refresh_selected', 'reconnect'}:
                _bridge.put('statistics_error', message)
                _publish()
            if not isinstance(exc, RefreshDeferred):
                _bridge.log('暂时无法连接学校：' + message if is_transient_error(exc) else '任务异常：' + message)
            if isinstance(exc, (LoginError, SessionExpired)):
                _bridge.put('auth_needed', True)
                _bridge.emit('attention', '学校登录需要处理', '请打开登录页处理密码或验证码', 0)
            return json.dumps({'ok': False, 'message': message, 'license_required': isinstance(exc, LicenseRequired)}, ensure_ascii=False)
