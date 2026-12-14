from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx

from .auth import cas_service_redirect, detect_captcha, login_wall
from .cookies import restore_cookies, use_scoped_cookies
from .crypto import BykcCrypto
from .exceptions import (
    AlreadySelected, AuthenticationRequired, BoyaApiError, BusinessRateLimited, CaptchaRequired, CourseFull, CourseNotOpen,
    SelectionLimitReached, SessionExpired, SignWindowClosed, WriteOutcomeUnknown, map_boya_error,
)
from .http import check_response, new_http_client, response_delay, school_redirect
from .models import BoyaCourse
from .webvpn import to_webvpn_url

BYKC_BASE = "https://bykc.buaa.edu.cn/sscv"
BYKC_REFERER = "https://bykc.buaa.edu.cn/system/course-select"
BYKC_ORIGIN = "https://bykc.buaa.edu.cn"
READ_APIS = frozenset({
    "getAllConfig", "queryStudentSemesterCourseByPage", "queryCourseById",
    "queryChosenCourse", "queryStatisticByUserId",
})


class BykcClient:
    def __init__(
        self,
        token: str,
        http_client: httpx.Client | None = None,
        use_vpn: bool = True,
        cookies: list[dict[str, Any]] | None = None,
    ) -> None:
        self.token = token
        self.client = http_client or new_http_client()
        self.use_vpn = use_vpn
        self.ensure_route = None
        self.invalidate_route = None
        self.recover_read = None
        self.before_write = None
        self.after_write = None
        use_scoped_cookies(self.client)
        if cookies:
            restore_cookies(self.client, cookies)

    def endpoint(self, api: str) -> str:
        url = f"{BYKC_BASE}/{api}"
        return to_webvpn_url(url) if self.use_vpn else url

    def upstream(self, url: str) -> str:
        return to_webvpn_url(url) if self.use_vpn else url

    def call(self, api: str, payload: dict[str, Any] | str | None = None) -> dict[str, Any]:
        if self.ensure_route:
            self.ensure_route(self.use_vpn)
        if api in READ_APIS:
            try:
                return self._call(api, payload)
            except SessionExpired:
                if self.recover_read is None:
                    raise
                return self.recover_read(self.use_vpn, lambda: self._call(api, payload))
        # Coordinates can vary between attendance attempts. The course and action identify the write.
        identity = ({key: payload.get(key) for key in ("courseId", "signType")}
                    if api == "signCourseByUser" and isinstance(payload, dict) else payload)
        key = hashlib.sha256(json.dumps([api, identity], sort_keys=True).encode()).hexdigest()
        if self.before_write:
            self.before_write(key)
        try:
            result = self._call(api, payload)
        except SessionExpired as exc:
            if self.invalidate_route:
                self.invalidate_route(self.use_vpn)
            raise WriteOutcomeUnknown() from exc
        except (AuthenticationRequired, CaptchaRequired):
            # Preserve any account handoff and leave the write pending if authentication interrupted it.
            raise
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 429:
                if self.after_write:
                    self.after_write(key)
                raise
            raise WriteOutcomeUnknown() from exc
        except httpx.TransportError as exc:
            raise WriteOutcomeUnknown() from exc
        except BoyaApiError as exc:
            if exc.status == "decode_error":
                raise WriteOutcomeUnknown() from exc
            if self.after_write:
                self.after_write(key)
            raise
        except (BusinessRateLimited, CourseFull, CourseNotOpen, SelectionLimitReached, AlreadySelected, SignWindowClosed):
            if self.after_write:
                self.after_write(key)
            raise
        if self.after_write:
            self.after_write(key)
        return result

    def _call(self, api: str, payload: dict[str, Any] | str | None) -> dict[str, Any]:
        crypto = BykcCrypto()
        request = crypto.encrypt_request(payload or {})
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Referer": self.upstream(BYKC_REFERER),
            "Origin": self.upstream(BYKC_ORIGIN),
            "auth_token": self.token,
            "authtoken": self.token,
            **request.headers,
        }
        # HTTP redirects may change the POST method or replay its body. They must never carry the token.
        response = self.client.post(self.endpoint(api), content=request.body, headers=headers, follow_redirects=False)
        if response.status_code not in (401, 403) or response_delay(response):
            check_response(response)
        if response.has_redirect_location:
            target = school_redirect(str(response.url), response.headers["location"])
            if layer := login_wall(target):
                if layer == "cas" and cas_service_redirect(target):
                    raise SessionExpired("博雅需要现有 CAS 会话签发服务票据", use_vpn=self.use_vpn)
                raise AuthenticationRequired(layer=layer)
            raise BoyaApiError("decode_error", "学校博雅接口返回了意外跳转")
        if detect_captcha(response.text):
            raise CaptchaRequired(None)
        if layer := login_wall(str(response.url), response.text):
            raise AuthenticationRequired(layer=layer)
        if response.status_code == 401 and "retry-after" not in response.headers:
            raise SessionExpired("博雅业务凭证已失效", use_vpn=self.use_vpn)
        check_response(response)
        try:
            decoded = crypto.decrypt_response(response.content)
        except Exception as exc:
            raise BoyaApiError("decode_error", "无法解析学校博雅接口响应") from exc
        if not isinstance(decoded, dict):
            raise BoyaApiError("decode_error", "学校博雅接口响应格式无效")
        status = decoded.get("status")
        errmsg = decoded.get("errmsg") or decoded.get("msg") or ""
        if api not in READ_APIS and (isinstance(status, bool) or not isinstance(status, (int, str)) or status == ""):
            raise BoyaApiError("decode_error", "学校博雅写入响应缺少有效状态")
        if status not in ("0", 0, "200", 200, None):
            error = map_boya_error(str(errmsg), status)
            if isinstance(error, SessionExpired):
                error.use_vpn = self.use_vpn
            raise error
        return decoded

    def get_all_config(self) -> dict[str, Any]:
        return self.call("getAllConfig", {})

    def query_course_page(self, page_number: int = 1, page_size: int = 100) -> dict[str, Any]:
        return self.call("queryStudentSemesterCourseByPage", {"pageNumber": page_number, "pageSize": page_size})

    def query_courses(self, page_number: int = 1, page_size: int = 100) -> list[BoyaCourse]:
        courses: list[BoyaCourse] = []
        current_page = page_number
        while True:
            data = self.query_course_page(current_page, page_size)
            page_data = (data.get("data") or {}) if isinstance(data, dict) else {}
            content = page_data.get("content") or []
            courses.extend(parse_course(item) for item in content)
            total_pages = parse_int(page_data.get("totalPages"))
            total_elements = parse_int(page_data.get("totalElements"))
            if page_data.get("last") is True:
                break
            if total_elements is not None and len(courses) >= total_elements:
                break
            if total_pages is not None and current_page >= total_pages:
                break
            if not content:
                break
            if total_pages is None and total_elements is None and len(content) < page_size:
                break
            current_page += 1
        return courses

    def query_course_detail(self, course_id: int) -> BoyaCourse:
        data = self.call("queryCourseById", {"id": course_id})
        return parse_course((data.get("data") or {}) if isinstance(data, dict) else {})

    def query_chosen_courses(self, start_date: str, end_date: str) -> list[BoyaCourse]:
        data = self.call("queryChosenCourse", {"startDate": start_date, "endDate": end_date})
        items = (((data.get("data") or {}).get("courseList") or []) if isinstance(data, dict) else [])
        return [parse_chosen_course(item) for item in items]

    def query_statistics(self) -> dict[str, Any]:
        data = self.call("queryStatisticByUserId", {})
        return (data.get("data") or {}) if isinstance(data, dict) else {}

    def select_course(self, course_id: int) -> dict[str, Any]:
        return self.call("choseCourse", {"courseId": course_id})

    def drop_course(self, chosen_or_course_id: int) -> dict[str, Any]:
        return self.call("delChosenCourse", {"id": chosen_or_course_id})

    def sign_course(self, course_id: int, lat: float, lng: float, sign_type: int) -> dict[str, Any]:
        return self.call(
            "signCourseByUser",
            {"courseId": course_id, "signLat": lat, "signLng": lng, "signType": sign_type},
        )


def parse_course(raw: dict[str, Any]) -> BoyaCourse:
    sign_config = parse_sign_config(raw.get("courseSignConfig"))
    return BoyaCourse(
        id=int(raw.get("id") or 0),
        name=raw.get("courseName") or raw.get("name") or "",
        location=raw.get("coursePosition") or "",
        category=parse_category(raw),
        selected=bool(raw.get("selected", raw.get("isSelected", False))),
        course_start=raw.get("courseStartDate"),
        course_end=raw.get("courseEndDate"),
        select_start=raw.get("courseSelectStartDate"),
        select_end=raw.get("courseSelectEndDate"),
        cancel_end=raw.get("courseCancelEndDate"),
        current_count=parse_int(raw.get("courseCurrentCount")),
        max_count=parse_int(raw.get("courseMaxCount")),
        campus=raw.get("courseCampusList"),
        sign_config=sign_config,
        sign_type=parse_int(raw.get("courseSignType")),
        raw=raw,
    )


def parse_chosen_course(raw: dict[str, Any]) -> BoyaCourse:
    course_info = raw.get("courseInfo") if isinstance(raw, dict) else None
    if isinstance(course_info, dict):
        merged = dict(course_info)
        merged["selected"] = True
        merged["chosenCourseId"] = raw.get("id")
        for key in ["selectDate", "checkin", "score", "pass", "signInfo"]:
            if key in raw:
                merged[key] = raw[key]
        return parse_course(merged)
    return parse_course(raw)


def parse_category(raw: dict[str, Any]) -> str:
    kind = raw.get("courseNewKind2")
    if isinstance(kind, dict):
        return kind.get("kindName") or ""
    return raw.get("courseKind") or raw.get("kindName") or ""


def parse_sign_config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    text = raw.replace('\\"', '"')
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def parse_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except Exception:
        return None
