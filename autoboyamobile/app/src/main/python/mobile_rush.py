"""Pure timing and retry rules for a bounded opening-time enrollment window."""
from datetime import datetime
from email.utils import parsedate_to_datetime
import math

import httpx
from autoboya.exceptions import CourseFull, CourseNotOpen, SelectionLimitReached, BoyaApiError, CooldownActive, WriteOutcomeUnknown
from autoboya.rules import parse_dt, has_autonomous_sign

PREPARE_SECONDS = 60
RUSH_SECONDS = 60
MIN_REQUEST_SECONDS = 1.0


def semester_window(config, now=None):
    now = now or datetime.now()
    terms = (config.get('data') or {}).get('semester') or []
    matches = []
    for term in terms:
        start, end = term.get('semesterStartDate'), term.get('semesterEndDate')
        lo, hi = parse_dt(start), parse_dt(end)
        if lo and hi and lo <= now <= hi:
            matches.append((lo, start, end))
    if not matches:
        raise ValueError('学校未返回当前学期，请刷新后重试')
    _, start, end = max(matches)
    return start, end


def opening(course):
    return parse_dt(course.select_start)


def rush_phase(course, now):
    start, end = opening(course), parse_dt(course.select_end)
    if not start or not end or end < start:
        return None
    seconds = (now - start).total_seconds()
    if -PREPARE_SECONDS <= seconds < 0:
        return 'prepare'
    if 0 <= seconds < RUSH_SECONDS and now <= end:
        return 'rush'
    return None


def rush_eligible(course):
    return has_autonomous_sign(course) and course.category.strip() != '其他方面'


def retry_after(value, wall):
    try:
        delay = float(value)
        return max(1.0, delay) if math.isfinite(delay) else 60.0
    except (TypeError, ValueError):
        try:
            return max(1.0, parsedate_to_datetime(value).timestamp() - wall)
        except (TypeError, ValueError, OverflowError):
            return 60.0


def retry_policy(exc, wall):
    """delay, permanently blocked, reconcile before another POST, account cooldown."""
    if isinstance(exc, CourseNotOpen):
        return 1.0, False, False, False
    if isinstance(exc, CourseFull):
        return 10.0, False, False, False
    if isinstance(exc, SelectionLimitReached):
        return 0.0, True, False, False
    if isinstance(exc, WriteOutcomeUnknown):
        return 0.0, True, True, False
    if isinstance(exc, CooldownActive):
        return exc.remaining, False, False, False
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 429:
            return retry_after(exc.response.headers.get('Retry-After'), wall), False, False, True
        if status >= 500 or status == 408:
            return 5.0, False, True, True
        return 0.0, True, False, False
    if isinstance(exc, (httpx.TransportError, OSError)):
        return 2.0, False, True, False
    if isinstance(exc, BoyaApiError) and exc.status == 'decode_error':
        return 2.0, False, True, False
    if isinstance(exc, BoyaApiError):
        if str(exc.status) == '429' or any(s in str(exc).lower() for s in ('频繁', '限流', 'too many', 'rate limit')):
            return 60.0, False, False, True
        return 0.0, True, False, False
    return 30.0, False, True, False


class RetryGate:
    """Persistent per-account request results; one global start per second.

    State is flushed before sending a request, so a process death requires a
    read-side reconciliation after restart. Timers never generate parallel POSTs.
    """
    def __init__(self, store, username, wall, mono):
        self.store, self.username = store, username
        self.wall, self.mono = wall, mono
        self.path = 'cache/mobile_enrollment_retry.json'
        self.data = store.load_json(self.path, {})
        self.state = self.data.setdefault(username, {'global_until': 0, 'courses': {}})
        self.next_start = 0.0

    def key(self, course):
        return f'{course.id}|{course.select_start or ""}'

    def item(self, course):
        return self.state['courses'].setdefault(self.key(course), {})

    def save(self):
        self.store.save_json(self.path, self.data)

    def wait(self, course):
        item = self.item(course)
        if item.get('done') or item.get('blocked'):
            return float('inf')
        return max(0.0, self.next_start - self.mono(),
                   self.state.get('global_until', 0) - self.wall(), item.get('until', 0) - self.wall())

    def begin(self, course):
        self.next_start = self.mono() + MIN_REQUEST_SECONDS
        item = self.item(course)
        item.update(uncertain=True, last=self.wall(), until=self.wall()+MIN_REQUEST_SECONDS)
        self.state['global_until'] = max(self.state.get('global_until', 0), self.wall()+MIN_REQUEST_SECONDS)
        self.save()

    def success(self, course):
        self.item(course).update(done=True, uncertain=False, until=0)
        self.save()

    def failure(self, course, exc):
        delay, blocked, uncertain, account = retry_policy(exc, self.wall())
        item = self.item(course)
        failures = item.get('transient_failures', 0) + 1 if uncertain else 0
        if uncertain:
            delay = max(delay, min(30.0, 2.0 ** min(failures, 5)))
        item.update(until=self.wall()+delay, blocked=blocked, uncertain=uncertain,
                    transient_failures=failures, reason=str(exc)[:240])
        if account:
            self.state['global_until'] = max(self.state.get('global_until', 0), item['until'])
            self.state['server_until'] = max(self.state.get('server_until', 0), item['until'])
        self.save()

    def checked_absent(self, course):
        self.item(course)['uncertain'] = False
        self.save()
