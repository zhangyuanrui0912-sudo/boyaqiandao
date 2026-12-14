from __future__ import annotations

from email.utils import parsedate_to_datetime
from urllib.parse import urljoin, urlsplit

import httpx

from .exceptions import AuthenticationRequired

SCHOOL_HOSTS = frozenset({"bykc.buaa.edu.cn", "sso.buaa.edu.cn", "uc.buaa.edu.cn", "d.buaa.edu.cn"})


class ServerDelay(httpx.HTTPStatusError):
    """The server supplied a retry deadline, or returned HTTP 429."""


def retry_delay(value: str | None, now: float) -> float:
    if value is not None:
        value = value.strip()
        if value.isascii() and value.isdecimal() and len(value) <= 18:
            return int(value)
        try:
            return max(0, parsedate_to_datetime(value).timestamp() - now)
        except (TypeError, ValueError, OverflowError, OSError):
            pass
    return 60


def response_delay(response: httpx.Response) -> bool:
    return response.status_code == 429 or "retry-after" in response.headers


def check_response(response: httpx.Response) -> None:
    if response.status_code == 429 or (not response.is_success and response_delay(response)):
        raise ServerDelay(f"学校要求暂缓请求（HTTP {response.status_code}）",
                          request=response.request, response=response)
    if response.is_error:
        raise httpx.HTTPStatusError(f"学校请求失败（HTTP {response.status_code}）",
                                    request=response.request, response=response)


def school_redirect(base: str, location: str) -> str:
    try:
        target = urljoin(base, location)
        parsed = urlsplit(target)
        if (parsed.scheme == "https" and parsed.hostname in SCHOOL_HOSTS
                and parsed.username is None and parsed.password is None and parsed.port in (None, 443)):
            return target
    except ValueError:
        pass
    raise AuthenticationRequired("学校登录跳转地址无效，请重新认证")


def new_http_client(follow_redirects: bool = False) -> httpx.Client:
    return httpx.Client(
        timeout=25,
        follow_redirects=follow_redirects,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
            )
        },
    )
