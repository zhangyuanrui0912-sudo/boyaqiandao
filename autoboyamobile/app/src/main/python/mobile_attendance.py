"""Course-scoped attendance evidence. Never increment a balance on refresh."""
from datetime import datetime
import json

from autoboya.rules import parse_dt


def course_key(course):
    # A reused course ID with a new schedule is a different attendance record.
    return f'{course.id}|{course.course_start or ""}'


def journal_success(course, username, journal, action):
    config = course.sign_config or {}
    prefix = 'sign' if action == 'sign' else 'signOut'
    start = parse_dt(config.get(prefix + 'StartDate'))
    end = parse_dt(config.get(prefix + 'EndDate'))
    if not start or not end or end < start:
        return False
    # Old journals record a date, not a timestamp; include overnight windows.
    return any(value and key.endswith(f':{username}:{action}:{course.id}')
               and start.date().isoformat() <= key.split(':', 1)[0] <= end.date().isoformat()
               for key, value in journal.items())


def school_evidence(course):
    """Only explicit action timestamps count; pass/score alone is insufficient."""
    info = course.raw.get('signInfo')
    if isinstance(info, str):
        try:
            info = json.loads(info)
        except ValueError:
            info = None
    entries = info if isinstance(info, list) else []
    recognized = isinstance(info, list) and all(isinstance(x, dict) and 'signType' in x and 'signTime' in x for x in info)
    if isinstance(info, dict):
        recognized = 'signTime' in info or 'signOutTime' in info
        entries = [{'signType': 1, 'signTime': info.get('signTime'), 'success': info.get('success', True)},
                   {'signType': 2, 'signTime': info.get('signOutTime'), 'success': info.get('success', True)}]
    found = set()
    for item in entries:
        if not isinstance(item, dict) or ('success' in item and item['success'] not in (True, 1, '1', 'true')):
            continue
        kind = str(item.get('signType'))
        if kind not in {'1', '2'}:
            continue
        prefix = 'sign' if kind == '1' else 'signOut'
        start = parse_dt(course.sign_config.get(prefix + 'StartDate'))
        end = parse_dt(course.sign_config.get(prefix + 'EndDate'))
        stamp = item.get('signTime')
        stamp = parse_dt(stamp) if isinstance(stamp, str) else None
        if stamp and start and end and start <= stamp <= end:
            found.add('sign' if kind == '1' else 'signout')
    return found, recognized


def attendance(course, username, journal, saved=None, now=None):
    now = now or datetime.now()
    saved = saved or {}
    school, _ = school_evidence(course)
    signed = bool(saved.get('sign')) or 'sign' in school or journal_success(course, username, journal, 'sign')
    out = bool(saved.get('signout')) or 'signout' in school or journal_success(course, username, journal, 'signout')
    deadline = parse_dt(course.sign_config.get('signOutEndDate'))
    end = parse_dt(course.course_end)
    settlement = max(value for value in (deadline, end) if value) if deadline or end else None
    start = parse_dt(course.course_start)
    code, school_label = school_attendance(course.raw.get('checkin'))
    # checkin is the school's COURSE ATTENDANCE column. pass is a separate
    # assessment column; neither local success nor pass/score overrides it.
    missing = bool(course.raw.get('_mobile_attendance_missing'))
    if missing:
        state, text, credit = 'unknown', '待核对 · 学校本次未返回该课考勤', None
    elif code == 1:
        state, text, credit = 'completed', '学校考勤通过 · +1', 1
    elif code == 4:
        state, text, credit = 'failed', '学校考勤缺勤 · −1', -1
    elif (settlement and now <= settlement) or (start and now < start):
        state, text, credit = 'pending', '待完成 · 学校考勤：' + school_label, 0
    elif settlement and ('checkin' in course.raw or course.raw.get('_mobile_school_checked_at')):
        # User policy: after the course/sign-out window, every returned school
        # status other than pass counts as absence, including pending/null.
        state, text, credit = 'failed', '按缺勤计 · −1（学校考勤：' + school_label + '）', -1
    else:
        state, text, credit = 'unknown', '待核对 · 缺少学校考勤记录或结算时间', None
    return {'sign': signed, 'signout': out, 'outcome': state,
            'outcome_label': text, 'credit': credit,
            'school_checkin': code, 'school_attendance': school_label,
            'school_record_missing': missing,
            'school_checked_at': course.raw.get('_mobile_school_checked_at', 0),
            'deadline': course.sign_config.get('signOutEndDate') or ''}


CHECKIN_LABELS = {1: '通过', 2: '迟到', 3: '早退', 4: '缺勤',
    5: '已签到、未签退', 6: '签到不在指定范围、未签退',
    7: '未签到、已签退', 8: '未签到、签退不在指定范围',
    9: '签到不在指定范围、已签退', 10: '已签到、签退不在指定范围',
    11: '签到和签退均不在指定范围'}


def school_attendance(value):
    """Verified against school's courseCheckinFilter, 2026-10-27.

    Preserve the school's display label; counting policy is applied separately.
    Boolean values are intentionally rejected even though bool subclasses int.
    """
    code = value if type(value) is int else (int(value) if isinstance(value, str)
             and value.strip().isascii() and value.strip().isdigit() else None)
    return (code, CHECKIN_LABELS[code]) if code in CHECKIN_LABELS else (None, '待考勤')
