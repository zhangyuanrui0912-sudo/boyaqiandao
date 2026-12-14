from __future__ import annotations

from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy, request_host

import httpx


class SchoolCookiePolicy(DefaultCookiePolicy):
    def set_ok_domain(self, cookie, request):
        host = request_host(request)
        domain = cookie.domain.lstrip(".")
        if host.endswith(".buaa.edu.cn") and domain != "buaa.edu.cn" and not domain.endswith(".buaa.edu.cn"):
            return False
        return super().set_ok_domain(cookie, request)

    def set_ok(self, cookie, request):
        if cookie.secure and request.type != "https":
            return False
        return super().set_ok(cookie, request)


class SchoolCookieJar(CookieJar):
    def __init__(self) -> None:
        super().__init__(SchoolCookiePolicy(strict_ns_domain=DefaultCookiePolicy.DomainStrictNonDomain))

    def set_cookie(self, cookie):
        # RFC 6265 identifies a cookie by domain, path and name, regardless of the leading dot.
        cookie.domain = cookie.domain.lstrip(".")
        if cookie.domain:
            super().set_cookie(cookie)

    def clear(self, domain=None, path=None, name=None):
        return super().clear(domain.lstrip(".") if domain is not None else None, path, name)


def use_scoped_cookies(client: httpx.Client) -> None:
    if isinstance(client.cookies.jar, SchoolCookieJar):
        return
    jar = SchoolCookieJar()
    for cookie in client.cookies.jar:
        jar.set_cookie(cookie)
    client.cookies = jar

    def apply_cookie_scope(request: httpx.Request) -> None:
        # HTTPX builds each request with a copy using its default CookiePolicy.
        request.headers.pop("Cookie", None)
        client.cookies.set_cookie_header(request)

    client.event_hooks["request"].append(apply_cookie_scope)


def serialize_cookies(client: httpx.Client) -> list[dict[str, object]]:
    client.cookies.jar.clear_expired_cookies()
    return [
        {
            "version": cookie.version, "name": cookie.name, "value": cookie.value,
            "port": cookie.port, "port_specified": cookie.port_specified,
            "domain": cookie.domain.lstrip("."), "domain_specified": cookie.domain_specified,
            "domain_initial_dot": cookie.domain_initial_dot,
            "path": cookie.path, "path_specified": cookie.path_specified,
            "secure": cookie.secure, "expires": cookie.expires, "discard": cookie.discard,
            "comment": cookie.comment, "comment_url": cookie.comment_url,
            "rest": dict(cookie.__dict__.get("_rest", {})), "rfc2109": cookie.rfc2109,
        }
        for cookie in client.cookies.jar if cookie.domain
    ]


def restore_cookies(client: httpx.Client, records: list[dict[str, object]]) -> None:
    use_scoped_cookies(client)
    for record in records:
        if not isinstance(record, dict):
            continue
        name, value, domain = (record.get(key) for key in ("name", "value", "domain"))
        path, expires = record.get("path", "/"), record.get("expires")
        if not isinstance(name, str) or not name or not isinstance(value, str):
            continue
        if not isinstance(domain, str) or not domain.lstrip(".") or not isinstance(path, str) or not path.startswith("/"):
            continue
        if expires is not None and not isinstance(expires, int):
            continue
        initial_dot = domain.startswith(".")
        cookie = Cookie(
            version=record.get("version", 0), name=name, value=value,
            port=record.get("port"), port_specified=bool(record.get("port_specified")),
            domain=domain, domain_specified=bool(record.get("domain_specified", initial_dot)),
            domain_initial_dot=bool(record.get("domain_initial_dot", initial_dot)),
            path=path, path_specified=bool(record.get("path_specified", True)),
            secure=bool(record.get("secure")), expires=expires,
            discard=bool(record.get("discard", expires is None)),
            comment=record.get("comment"), comment_url=record.get("comment_url"),
            rest=record["rest"] if isinstance(record.get("rest"), dict) else {},
            rfc2109=bool(record.get("rfc2109")),
        )
        if not cookie.is_expired():
            client.cookies.jar.set_cookie(cookie)
