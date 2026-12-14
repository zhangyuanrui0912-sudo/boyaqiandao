"""Bounded read recovery for the mobile shell, without changing upstream code.

The school uses POST for both queries and mutations. Retries are therefore
allowlisted by API name, never by HTTP method. Mutation errors retain their
original type so enrollment can reconcile an uncertain result before resending.
"""
from __future__ import annotations

import time

import httpx

from autoboya.bykc import BykcClient
from autoboya.logging import redact
from autoboya.exceptions import SessionExpired, BoyaApiError


READ_APIS = frozenset({
    'getAllConfig',
    'queryStudentSemesterCourseByPage',
    'queryCourseById',
    'queryChosenCourse',
    'queryStatisticByUserId',
})
TRANSIENT_STATUSES = frozenset({408, 429, 500, 502, 503, 504})
READ_RETRY_SECONDS = 0.5


def is_transient_error(exc):
    """Only transport/temporary HTTP errors, not auth or application errors."""
    return isinstance(exc, httpx.TransportError) or (
        isinstance(exc, httpx.HTTPStatusError)
        and exc.response.status_code in TRANSIENT_STATUSES
    )


def network_error_message(exc):
    """Concise user-facing errors; never expose the WebVPN URL or response body."""
    if isinstance(exc, httpx.TimeoutException):
        return '连接学校服务超时，请检查网络或稍后重试'
    if isinstance(exc, httpx.NetworkError):
        return '无法连接学校服务，请检查网络后重试'
    if isinstance(exc, httpx.TransportError):
        return '与学校服务的连接中断，请稍后重试'
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status == 429:
            return '学校请求频率限制，请等待后重试（HTTP 429）'
        if status == 408:
            return '学校请求超时，请稍后重试（HTTP 408）'
        if status >= 500:
            return f'学校服务暂时不可用，请稍后重试（HTTP {status}）'
        if status in (401, 403):
            return f'学校访问被拒绝，请检查登录状态（HTTP {status}）'
        return f'学校请求失败（HTTP {status}）'
    return redact(exc)


class MobileBykcClient(BykcClient):
    def __init__(self, source, *, can_retry=None, sleep=None, route_mode='fixed', report=None):
        # Retain cookies, connection pooling, event hooks, timeout and VPN route.
        super().__init__(source.token, http_client=source.client, use_vpn=source.use_vpn)
        self.can_retry = can_retry or (lambda: True)
        self.sleep = sleep or time.sleep
        self.route_mode = route_mode
        self.read_route = self.verified_route = (False if route_mode == 'direct' else
                                                True if route_mode == 'vpn' else source.use_vpn)
        self.report = report or (lambda message: None)
        self.reported_route = None

    def _attempt(self, api, payload, route):
        self.use_vpn = route
        started = time.monotonic()
        name = '学校VPN' if route else '学校直连'
        try:
            result = super().call(api, payload)
            if api in READ_APIS and self.route_mode == 'auto':
                # A homepage or login HTML is never evidence of a usable route.
                if not isinstance(result, dict) or not isinstance(result.get('data'), (dict, list)):
                    raise BoyaApiError('decode_error', '学校查询未返回有效数据')
                self.read_route = route
                # Only a personal read can authorize routing future mutations.
                if api in {'queryChosenCourse', 'queryStatisticByUserId'}:
                    self.verified_route = route
                    if self.reported_route != route:
                        self.report(f'{name}：个人查询已验证可用')
                        self.reported_route = route
            return result
        except Exception as exc:
            self.report(f'{name} / {api} / {round(time.monotonic()-started, 1)}秒：{network_error_message(exc)}')
            raise
        finally:
            self.use_vpn = self.verified_route

    def call(self, api, payload=None):
        route = self.read_route if api in READ_APIS else self.verified_route
        try:
            return self._attempt(api, payload, route)
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            if api not in READ_APIS or not is_transient_error(exc) or not self.can_retry():
                raise
            if isinstance(exc, httpx.HTTPStatusError):
                # A server delay belongs to the nonblocking outer scheduler.
                # Never sleep through a rate limit (including Retry-After dates).
                if exc.response.status_code == 429 or exc.response.headers.get('Retry-After'):
                    raise
            self.sleep(READ_RETRY_SECONDS)
            if not self.can_retry():
                raise
            # Exactly one second attempt, with fresh request encryption. Errors
            # propagate unchanged; there is no recursive or whole-task replay.
            if self.route_mode == 'auto':
                self.report('当前连接失败，正在用另一条学校连接核对查询')
                try:
                    return self._attempt(api, payload, not route)
                except (SessionExpired, BoyaApiError):
                    # Failure of an unvalidated alternative must not invalidate
                    # the original login or permit a write on that route.
                    raise exc
            return self._attempt(api, payload, route)


def configure_client(client, *, can_retry=None, sleep=None, route_mode='fixed', report=None):
    """Wrap a newly authenticated client, keeping the existing HTTP connection."""
    if isinstance(client, MobileBykcClient) and client.route_mode == route_mode:
        if can_retry is not None:
            client.can_retry = can_retry
        if sleep is not None:
            client.sleep = sleep
        if report is not None:
            client.report = report
        return client
    if not isinstance(client, BykcClient):
        # Test/custom clients may implement only the application-level protocol.
        return client
    return MobileBykcClient(client, can_retry=can_retry, sleep=sleep, route_mode=route_mode, report=report)
