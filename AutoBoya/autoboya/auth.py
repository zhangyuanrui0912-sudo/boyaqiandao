from __future__ import annotations

import html.parser
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .cookies import serialize_cookies, use_scoped_cookies
from .exceptions import AuthenticationRequired, CaptchaRequired, LoginError
from .http import check_response, new_http_client, response_delay, school_redirect
from .storage import AutoBoyaStore
from .webvpn import to_webvpn_url

SSO_LOGIN = "https://sso.buaa.edu.cn/login"
SSO_CAPTCHA = "https://sso.buaa.edu.cn/captcha"
UC_ACTIVATE = "https://uc.buaa.edu.cn/api/login?target=https%3A%2F%2Fuc.buaa.edu.cn%2F%23%2Fuser%2Flogin"
BYKC_CAS = "https://bykc.buaa.edu.cn/sscv/cas/login"
BYKC_CAS_EMPTY_TOKEN = "https://bykc.buaa.edu.cn/cas-login?token="


@dataclass
class CaptchaChallenge:
    captcha_id: str
    captcha_type: str
    image_path: Path
    execution: str


@dataclass
class AuthSession:
    username: str
    bykc_token: str
    cookies: list[dict[str, object]]
    use_vpn: bool = True


class _FormParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.forms: list[dict[str, object]] = []
        self.current: dict[str, object] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_dict = {key: (value or "") for key, value in attrs}
        if tag.lower() == "form":
            self.current = {"attrs": attrs_dict, "inputs": []}
            self.forms.append(self.current)
        elif tag.lower() == "input" and self.current is not None:
            self.current["inputs"].append(attrs_dict)  # type: ignore[index,union-attr]

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "form":
            self.current = None


class AuthClient:
    def __init__(
        self,
        store: AutoBoyaStore,
        http_client: httpx.Client | None = None,
        use_vpn: bool = True,
    ) -> None:
        self.store = store
        self.client = http_client or new_http_client()
        self.owns_client = http_client is None
        use_scoped_cookies(self.client)
        self.use_vpn = use_vpn
        self._last_login_html: str | None = None
        self.captcha_form: str | None = None

    def upstream(self, url: str) -> str:
        return to_webvpn_url(url) if self.use_vpn else url

    def close(self) -> None:
        if self.owns_client:
            self.client.close()

    def send(self, method: str, url: str, **kwargs) -> httpx.Response:
        response = self.client.request(method, url, follow_redirects=False, **kwargs)
        if (response.status_code in (401, 403) and not response_delay(response)
                and (login_wall(str(response.url), response.text) or detect_captcha(response.text))):
            return response
        check_response(response)
        return response

    def preflight_login(self) -> str:
        response = self.follow_redirects_and_password_expiry(self.send("GET", self.upstream(SSO_LOGIN)))
        if self._token_target(str(response.url)):
            raise LoginError("学校已存在登录会话，请先恢复已有会话")
        html = response.text
        self._last_login_html = html
        self.require_captcha(html)
        execution = extract_execution(html)
        if not execution:
            raise LoginError("学校未返回有效的统一认证表单")
        return execution

    def require_captcha(self, html: str) -> None:
        captcha = detect_captcha(html)
        if captcha:
            captcha_type, captcha_id = captcha
            if not re.fullmatch(r"[\w-]{1,160}", captcha_id):
                raise LoginError("学校验证码标识无效")
            raise CaptchaRequired(CaptchaChallenge(
                captcha_id, captcha_type, self.fetch_captcha(captcha_id), extract_execution(html),
            ))

    def resume_captcha(self, html: str) -> None:
        self._last_login_html = html
        self.require_captcha(html)

    def fetch_captcha(self, captcha_id: str) -> Path:
        response = self.send("GET", self.upstream(f"{SSO_CAPTCHA}?{urlencode({'captchaId': captcha_id})}"))
        if not response.is_success:
            raise LoginError("学校未返回验证码图片")
        suffix = ".png" if "png" in response.headers.get("content-type", "") else ".jpg"
        path = self.store.path(f"captcha/{captcha_id}{suffix}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(response.content)
        return path

    def login(self, username: str, password: str, captcha: str | None = None) -> AuthSession:
        html = self._last_login_html
        if html is None:
            try:
                self.preflight_login()
                html = self._last_login_html
            except CaptchaRequired as exc:
                if not captcha:
                    raise
                html = self._last_login_html
        if html is None:
            raise LoginError("Unable to load SSO login form")
        params = build_login_params(html, username, password, captcha)
        # A submitted execution value is single-use. Only a fresh server challenge can be continued.
        self._last_login_html = None
        response = self.send(
            "POST",
            self.upstream(SSO_LOGIN),
            data=params,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        final = self.follow_redirects_and_password_expiry(response)
        self._last_login_html = final.text if detect_captcha(final.text) else None
        self.require_captcha(final.text)
        error = find_login_error(final.text)
        if error or looks_like_login_page(final.text):
            raise LoginError(error or "学校要求重新认证")
        self._last_login_html = None
        self.activate_uc()
        return self.reuse_session(username)

    def reuse_session(self, username: str) -> AuthSession:
        token = self.acquire_bykc_token()
        if not token:
            raise AuthenticationRequired("学校未返回博雅业务凭证，请重新认证", layer="bykc")
        return AuthSession(username, token, serialize_cookies(self.client), self.use_vpn)

    def follow_redirects_and_password_expiry(self, response: httpx.Response) -> httpx.Response:
        current = response
        ignored = False
        for _ in range(12):
            if current.has_redirect_location:
                target = school_redirect(str(current.url), current.headers["location"])
                current = self.send("GET", self.upstream(target))
                continue
            if ("continueForm" in current.text or "ignoreAndContinue" in current.text) and not ignored:
                execution = extract_execution(current.text)
                current = self.send(
                    "POST",
                    str(current.url).split("?", 1)[0],
                    data={"execution": execution, "_eventId": "ignoreAndContinue"},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                ignored = True
                continue
            return current
        raise LoginError("学校统一认证跳转次数过多")

    def activate_uc(self) -> None:
        response = self.send("GET", self.upstream(UC_ACTIVATE))
        if response.is_error:
            raise AuthenticationRequired(layer=login_wall(str(response.url), response.text) or "cas")

    def acquire_bykc_token(self) -> str | None:
        primary = self.upstream(BYKC_CAS)
        try:
            token = self._follow_for_token(primary)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (404, 410) or str(exc.request.url) != primary:
                raise
            token = None
        if token:
            return token
        return self._follow_for_token(self.upstream(BYKC_CAS_EMPTY_TOKEN))

    def _follow_for_token(self, url: str, max_redirects: int = 10) -> str | None:
        current_url = url
        for _ in range(max_redirects + 1):
            response = self.send("GET", current_url)
            if response.has_redirect_location:
                target = school_redirect(str(response.url), response.headers["location"])
                if token := self._token_target(target):
                    return token
                if login_wall(target) == "cas" and cas_renew_requested(target):
                    raise AuthenticationRequired()
                current_url = self.upstream(target)
                continue
            if detect_captcha(response.text):
                if login_wall(str(response.url), response.text) == "cas":
                    self.captcha_form = response.text
                raise CaptchaRequired(None)
            layer = login_wall(str(response.url), response.text)
            if layer:
                raise AuthenticationRequired(layer=layer)
            return self._token_target(str(response.url))
        raise AuthenticationRequired("学校博雅认证跳转次数过多", layer="bykc")

    @staticmethod
    def _token_target(url: str) -> str | None:
        for root in ("https://bykc.buaa.edu.cn", to_webvpn_url("https://bykc.buaa.edu.cn")):
            parsed, base = urlparse(url), urlparse(root)
            if (parsed.hostname == base.hostname
                    and parsed.path in {base.path + "/cas-login", base.path + "/sscv/cas-login"}):
                return extract_token(url)
        return None


def detect_captcha(html: str) -> tuple[str, str] | None:
    match = re.search(
        r"config\.captcha\s*=\s*\{\s*type:\s*['\"]([^'\"]+)['\"],\s*id:\s*['\"]([^'\"]+)['\"]",
        html,
    )
    return (match.group(1), match.group(2)) if match else None


def extract_execution(html: str) -> str:
    match = re.search(r'name=["\']execution["\'][^>]*value=["\']([^"\']+)["\']', html)
    if not match:
        match = re.search(r'value=["\']([^"\']+)["\'][^>]*name=["\']execution["\']', html)
    return match.group(1) if match else ""


def build_login_params(html: str, username: str, password: str, captcha: str | None = None) -> dict[str, str]:
    parser = _FormParser()
    parser.feed(html)
    form = parser.forms[0] if parser.forms else {"inputs": []}
    params: dict[str, str] = {}
    present: set[str] = set()
    for attrs in form.get("inputs", []):  # type: ignore[union-attr]
        name = (attrs.get("name") or "").strip()
        if not name:
            continue
        input_type = (attrs.get("type") or "").strip().lower()
        value = attrs.get("value") or ""
        if name in {"username", "password"}:
            present.add(name)
            continue
        if input_type in {"submit", "button", "image"}:
            continue
        if value:
            params[name] = value
        present.add(name)
    params["username"] = username
    params["password"] = password
    params["submit"] = "登录"
    params.setdefault("type", "username_password")
    params.setdefault("execution", extract_execution(html))
    params.setdefault("_eventId", "submit")
    if captcha:
        params["captcha"] = captcha
        params["captchaResponse"] = captcha
    return params


def find_login_error(html: str) -> str | None:
    for pattern in [
        r"Invalid credentials\.",
        r"Access Denied[^<\"]*",
        r"<div class=\"tip-text\">([^<]+)</div>",
        r"<p[^>]*>([^<]*(?:错误|密码|验证码|失败)[^<]*)</p>",
    ]:
        match = re.search(pattern, html, flags=re.IGNORECASE)
        if match:
            return re.sub(r"\s+", " ", match.group(1) if match.groups() else match.group(0)).strip()
    return None


def extract_token(url: str) -> str | None:
    if not url:
        return None
    parsed = urlparse(url)
    token = parse_qs(parsed.query).get("token", [None])[0]
    if token:
        return token
    match = re.search(r"[?&]token=([^&\s]+)", url)
    return match.group(1) if match else None


def looks_like_login_page(text: str) -> bool:
    head = text[:16000].lower()
    return ("<form" in head and ("loginform" in head or "type=\"password\"" in head
                                 or "type='password'" in head)) or (
        "<html" in head and ("cas login" in head or "统一身份认证" in head or "webvpn login" in head)
    )


def login_wall(url: str, html: str = "") -> str | None:
    parsed = urlparse(url)
    cas = urlparse(SSO_LOGIN)
    vpn_cas = urlparse(to_webvpn_url(SSO_LOGIN))
    if (parsed.hostname, parsed.path.rstrip("/")) in {
        (cas.hostname, cas.path), (vpn_cas.hostname, vpn_cas.path),
    }:
        # A redirect to CAS can carry a still usable SSO session. A returned form
        # or an explicit login target from a business API requires user action.
        if not html or looks_like_login_page(html) or extract_execution(html):
            return "cas"
    if parsed.hostname == vpn_cas.hostname and parsed.path.rstrip("/") in {"", "/login", "/wengine-vpn-login", "/portal/login"}:
        return "webvpn"
    if looks_like_login_page(html):
        return "webvpn" if "webvpn" in html[:16000].lower() else "cas"
    return None


def cas_renew_requested(url: str) -> bool:
    params = parse_qs(urlparse(url).query, keep_blank_values=True)
    return any(value.lower() not in {"false", "0"} for value in params.get("renew", []))


def cas_service_redirect(url: str) -> bool:
    return "service" in parse_qs(urlparse(url).query) and not cas_renew_requested(url)
