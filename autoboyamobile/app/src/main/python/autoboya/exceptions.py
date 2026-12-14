from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


class AutoBoyaError(Exception):
    """Base exception for AutoBoya."""


class LoginError(AutoBoyaError):
    pass


class SessionExpired(AutoBoyaError):
    def __init__(self, message: str, *, layer: str = "bykc", use_vpn: bool | None = None) -> None:
        super().__init__(message)
        self.layer = layer
        self.use_vpn = use_vpn


class AuthenticationRequired(LoginError):
    def __init__(self, message: str = "学校要求重新登录，请打开登录界面完成认证", *, layer: str = "cas") -> None:
        super().__init__(message)
        self.layer = layer


class CooldownActive(AutoBoyaError):
    def __init__(self, remaining: float) -> None:
        super().__init__(f"学校要求暂缓请求，约 {math.ceil(remaining)} 秒后可重试")
        self.remaining = remaining


class BusinessRateLimited(CooldownActive):
    """The BYKC envelope reported a rate limit."""


class WriteOutcomeUnknown(AutoBoyaError):
    def __init__(self) -> None:
        super().__init__("学校写入结果未知，请先查询确认，不会自动重新提交")


class CourseFull(AutoBoyaError):
    pass


class CourseNotOpen(AutoBoyaError):
    pass


class SelectionLimitReached(AutoBoyaError):
    pass


class AlreadySelected(AutoBoyaError):
    pass


class SignWindowClosed(AutoBoyaError):
    pass


class MissingSignPoint(AutoBoyaError):
    pass


@dataclass
class BoyaApiError(AutoBoyaError):
    status: Any
    errmsg: str

    def __str__(self) -> str:
        return f"Boya API error status={self.status!r}: {self.errmsg}"


class CaptchaRequired(LoginError):
    def __init__(self, challenge: Any, message: str = "需要验证码验证") -> None:
        super().__init__(message)
        self.challenge = challenge
        self.resume_form: tuple[bool, float, str] | None = None


def map_boya_error(errmsg: str, status: str | int | None = None) -> AutoBoyaError:
    text = errmsg or ""
    if str(status) == "429" or any(phrase in text.lower() for phrase in ("请求过于频繁", "限流", "rate limit", "too many requests")):
        return BusinessRateLimited(60)
    if "验证码" in text:
        return CaptchaRequired(None)
    if any(phrase in text for phrase in ("重新登录", "请先登录", "请登录")):
        return AuthenticationRequired(layer="bykc")
    if str(status) == "98005399" or "会话已失效" in text:
        return SessionExpired(text or "博雅业务凭证已失效")
    if "容量已满" in text or "人数已满" in text or "名额已满" in text:
        return CourseFull(text)
    if "未到选课时间" in text or "不在选课时间" in text:
        return CourseNotOpen(text)
    if "选课上限" in text or "达到上限" in text:
        return SelectionLimitReached(text)
    if "已选" in text or "重复选择" in text:
        return AlreadySelected(text)
    if "签到时间" in text or "签退时间" in text:
        return SignWindowClosed(text)
    return BoyaApiError(status, text)
