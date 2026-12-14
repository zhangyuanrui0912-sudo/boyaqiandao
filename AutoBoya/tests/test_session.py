from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
import json
from threading import Barrier
from urllib.parse import parse_qs

import httpx
import pytest

from autoboya import bykc
from autoboya.auth import AuthSession
from autoboya.cookies import restore_cookies, serialize_cookies, use_scoped_cookies
from autoboya.crypto import EncryptedRequest
from autoboya.exceptions import (
    AuthenticationRequired, CaptchaRequired, CooldownActive, WriteOutcomeUnknown,
)
from autoboya.http import ServerDelay
from autoboya.session import SessionManager, save_session
from autoboya.storage import AutoBoyaStore

USER = "fixture-user"
FORM = """<html><form id="loginForm">
<input name="username"><input name="password"><input name="execution" value="exe">
</form></html>"""
CAPTCHA = FORM + """<script>config.captcha = { type: 'image', id: 'test-cap' };</script>"""


class JsonCrypto:
    def encrypt_request(self, payload):
        return EncryptedRequest(body=json.dumps(payload).encode(), headers={})

    def decrypt_response(self, body):
        return json.loads(body)


def ok(data=None, headers=None):
    return httpx.Response(200, json={"status": "0", "data": data or {}}, headers=headers)


def issue_token(token):
    return httpx.Response(302, headers={"Location": "https://bykc.buaa.edu.cn/cas-login?token=" + token})


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(bykc, "BykcCrypto", JsonCrypto)
    result = AutoBoyaStore(tmp_path)
    result.init()
    return result


def manager_for(store, handler, now=lambda: 10000):
    return SessionManager(store, http_factory=lambda: httpx.Client(transport=httpx.MockTransport(handler)), now=now)


def cache(store, token="cached", username=USER, vpn=False, cookies=None):
    if cookies is None:
        cookies = [{"name": "CASTGC", "value": username, "domain": "sso.buaa.edu.cn",
                    "path": "/", "secure": True, "expires": None}]
    save_session(store, AuthSession(username, token, cookies, vpn))


def test_legacy_session_is_reused_across_restart(store):
    store.save_json(f"sessions/{USER}.json", {
        "bykc_token": "legacy", "cookies": [{"name": "vpn", "value": "old", "domain": "d.buaa.edu.cn",
                                            "path": "/", "secure": True, "expires": None}]})
    seen = []

    def handler(request):
        assert request.url.host == "d.buaa.edu.cn"
        seen.append((request.headers["authtoken"], request.headers["cookie"]))
        return ok({"count": 3}, {"Set-Cookie": "vpn=next; Path=/; Secure"})

    manager = manager_for(store, handler)
    assert manager.run(USER, lambda client: client.query_statistics()) == {"count": 3}
    manager.close()
    restarted = manager_for(store, handler)
    assert restarted.run(USER, lambda client: client.query_statistics()) == {"count": 3}
    assert seen == [("legacy", "vpn=old"), ("legacy", "vpn=next")]


def test_cookie_round_trip_preserves_scope_and_flags():
    seen = []
    expiry = 4102444800
    future = formatdate(expiry, usegmt=True)

    def handler(request):
        seen.append(request.headers.get("cookie", ""))
        if len(seen) == 1:
            return ok(headers=[
                ("Set-Cookie", f"Host=one; Path=/account; Secure; HttpOnly; SameSite=Strict; Expires={future}"),
                ("Set-Cookie", "Shared=two; Domain=.buaa.edu.cn; Path=/; Secure"),
                ("Set-Cookie", "Port=local; Path=/account"),
                ("Set-Cookie", "TooBroad=no; Domain=.edu.cn; Path=/"),
            ])
        return ok()

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as first, httpx.Client(transport=transport) as restored:
        use_scoped_cookies(first)
        first.get("https://bykc.buaa.edu.cn/account/index")
        records = serialize_cookies(first)
        restore_cookies(restored, records + [{"name": "global", "value": "no", "domain": "", "path": "/"}])
        assert records == serialize_cookies(restored)
        host = next(record for record in records if record["name"] == "Host")
        assert host["domain_specified"] is False and host["secure"] and host["expires"] == expiry
        assert host["rest"] == {"HttpOnly": None, "SameSite": "Strict"} and not host["discard"]
        restored.get("https://bykc.buaa.edu.cn/account/index")
        restored.get("https://sub.bykc.buaa.edu.cn/account/index")
        restored.get("https://bykc.buaa.edu.cn/accounting")
        restored.get("http://bykc.buaa.edu.cn/account/index")
        restored.get("https://other.test/account/index")
    assert [set(item.split("; ")) for item in seen] == [
        {""}, {"Host=one", "Shared=two", "Port=local"}, {"Shared=two"}, {"Shared=two"}, {"Port=local"}, {""},
    ]


def test_server_cookie_replacement_deletion_and_expiry_survive_restart(store):
    cache(store, cookies=[{"name": "ticket", "value": "old", "domain": "bykc.buaa.edu.cn", "path": "/sscv"}])
    outcomes = iter([
        ok(headers={"Set-Cookie": "ticket=new; Domain=bykc.buaa.edu.cn; Path=/sscv; Secure"}),
        ok(headers=[("Set-Cookie", "ticket=gone; Path=/sscv; Max-Age=0"),
                    ("Set-Cookie", "expired=no; Path=/; Expires=Thu, 01 Jan 1970 00:00:00 GMT")]),
        ok(),
    ])
    seen = []

    def handler(request):
        seen.append(request.headers.get("cookie"))
        return next(outcomes)

    for _ in range(3):
        manager = manager_for(store, handler)
        manager.run(USER, lambda client: client.query_statistics())
        manager.close()
    assert seen == ["ticket=old", "ticket=new", None]
    assert store.load_json(f"sessions/{USER}.json")["cookies"] == []


@pytest.mark.parametrize("status", [None, 502, 503])
def test_transient_failure_does_not_invalidate_session(store, status):
    cache(store)
    seen = []

    def handler(request):
        seen.append(request)
        if status is None:
            raise httpx.ReadTimeout("offline fixture", request=request)
        return httpx.Response(status, text=CAPTCHA)

    manager = manager_for(store, handler)
    with pytest.raises(httpx.ReadTimeout if status is None else httpx.HTTPStatusError):
        manager.run(USER, lambda client: client.query_statistics())
    assert len(seen) == 1 and seen[0].url.path.endswith("queryStatisticByUserId")
    assert store.load_json(f"sessions/{USER}.json")["bykc_token"] == "cached"


@pytest.mark.parametrize("status,header,seconds", [
    (429, None, 60), (429, "12", 12), (503, formatdate(10030, usegmt=True), 30), (302, "20", 20),
])
def test_http_retry_after_blocks_all_account_requests_across_restart(store, status, header, seconds):
    cache(store)
    now = 10000.0
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(status, headers={"Retry-After": header} if header else {}) if len(sent) == 1 else ok()

    manager = manager_for(store, handler, now=lambda: now)
    with pytest.raises(ServerDelay):
        manager.run(USER, lambda client: client.query_statistics())
    manager.close()
    manager = manager_for(store, handler, now=lambda: now)
    now += seconds - 0.01
    with pytest.raises(CooldownActive):
        manager.run(USER, lambda client: client.query_statistics())
    with pytest.raises(CooldownActive):
        manager.start_login(USER, "dummy")
    assert len(sent) == 1
    now += 0.01
    assert manager.run(USER, lambda client: client.query_statistics()) == {}
    assert len(sent) == 2


def test_single_flight_renews_expired_bykc_token_without_password(store):
    cache(store)
    seen = []
    simultaneous = Barrier(6)

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("/cas/login"):
            return httpx.Response(302, headers={"Location": "https://sso.buaa.edu.cn/login?service=fixture"})
        if request.url.host == "sso.buaa.edu.cn":
            assert request.headers["cookie"] == f"CASTGC={USER}"
            assert request.method == "GET"
            return issue_token("fresh")
        if request.headers["authtoken"] == "cached":
            return httpx.Response(200, json={"status": 98005399})
        assert request.headers["authtoken"] == "fresh"
        return ok({"count": 3})

    def query(_):
        manager = manager_for(store, handler)
        simultaneous.wait(timeout=10)
        try:
            return manager.run(USER, lambda client: client.query_statistics())
        finally:
            manager.close()

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert list(pool.map(query, range(6))) == [{"count": 3}] * 6
    assert sum(request.url.path.endswith("/cas/login") for request in seen) == 1
    assert sum(request.url.host == "sso.buaa.edu.cn" for request in seen) == 1
    assert sum(request.headers.get("authtoken") == "cached" for request in seen) == 1


def test_routes_keep_independent_tokens(store):
    cache(store, token="vpn", vpn=True)
    seen = []

    def handler(request):
        seen.append((request.url.host, request.headers.get("authtoken")))
        if request.method == "GET":
            assert request.url.host == "bykc.buaa.edu.cn"
            return issue_token("direct")
        return ok()

    manager = manager_for(store, handler)

    def query(client):
        client.use_vpn = False
        client.query_statistics()
        client.use_vpn = True
        return client.query_statistics()

    manager.run(USER, query)
    assert seen == [("bykc.buaa.edu.cn", None), ("bykc.buaa.edu.cn", "direct"), ("d.buaa.edu.cn", "vpn")]


def test_safe_read_recovery_only_retries_the_expired_request(store):
    cache(store)
    sent = []

    def handler(request):
        sent.append(request.url.path)
        if request.url.path.endswith("/cas/login"):
            return issue_token("fresh")
        if request.url.path.endswith("queryStatisticByUserId") and request.headers["authtoken"] == "cached":
            return httpx.Response(302, headers={"Location": "https://sso.buaa.edu.cn/login?service=fixture"})
        return ok()

    manager = manager_for(store, handler)
    assert manager.run(USER, lambda client: (client.get_all_config(), client.query_statistics())) == (
        {"status": "0", "data": {}}, {},
    )
    assert sent == ["/sscv/getAllConfig", "/sscv/queryStatisticByUserId", "/sscv/cas/login",
                    "/sscv/queryStatisticByUserId"]


def test_explicit_cas_renew_redirect_pauses_without_a_follow_up(store):
    cache(store)
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(302, headers={"Location": "https://sso.buaa.edu.cn/login?service=fixture&renew=true"})

    manager = manager_for(store, handler)
    with pytest.raises(AuthenticationRequired):
        manager.run(USER, lambda client: client.query_statistics())
    assert len(sent) == 1


def test_business_rate_limit_blocks_reads_and_writes(store):
    cache(store)
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"status": "429", "msg": "请求过于频繁"})

    manager = manager_for(store, handler)
    with pytest.raises(CooldownActive):
        manager.run(USER, lambda client: client.query_statistics())
    with pytest.raises(CooldownActive):
        manager.run(USER, lambda client: client.select_course(42))
    assert len(sent) == 1
    assert manager.retry_until(USER) == 10060


def test_school_captcha_handoff_reuses_live_form_and_resumes_reads(store):
    cache(store)
    seen = []

    def handler(request):
        seen.append(request)
        if request.url.path.endswith("queryStatisticByUserId"):
            return (ok({"count": 5}) if request.headers["authtoken"] == "fresh"
                    else httpx.Response(401))
        if request.url.path == "/sscv/cas/login" and not any(r.method == "POST" and r.url.path == "/login" for r in seen):
            return httpx.Response(302, headers={"Location": "https://sso.buaa.edu.cn/login?service=fixture"})
        if request.url.path == "/login" and request.method == "GET":
            return httpx.Response(200, text=CAPTCHA, headers={"Set-Cookie": "flow=same; Secure; Path=/"})
        if request.url.path == "/captcha":
            assert "flow=same" in request.headers["cookie"]
            return httpx.Response(200, content=b"offline image")
        if request.url.path == "/login":
            assert "flow=same" in request.headers["cookie"]
            assert parse_qs(request.content.decode())["captcha"] == ["manual"]
            return httpx.Response(200, text="OK")
        return issue_token("fresh") if request.url.path == "/sscv/cas/login" else ok()

    manager = manager_for(store, handler)
    with pytest.raises(CaptchaRequired) as required:
        manager.run(USER, lambda client: client.query_statistics())
    assert required.value.challenge is None
    assert len(seen) == 3
    with pytest.raises(CaptchaRequired):
        manager_for(store, handler).run(USER, lambda client: client.query_statistics())
    assert len(seen) == 3
    with pytest.raises(CaptchaRequired) as challenge:
        manager.start_login(USER, "dummy", use_vpn=False)
    assert challenge.value.challenge.image_path.read_bytes() == b"offline image"
    assert len([r for r in seen if r.method == "GET" and r.url.path == "/login"]) == 1
    manager.complete_login(USER, "manual")
    assert manager.run(USER, lambda client: client.query_statistics()) == {"count": 5}


def test_missing_session_and_explicit_relogin_pause_without_submitting_credentials(store):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json={"status": "98005399", "msg": "学校要求重新登录"})

    manager = manager_for(store, handler)
    with pytest.raises(AuthenticationRequired):
        manager.run("missing", lambda client: client.query_statistics())
    assert sent == []
    cache(store)
    with pytest.raises(AuthenticationRequired):
        manager.run(USER, lambda client: client.query_statistics())
    with pytest.raises(AuthenticationRequired):
        manager.run(USER, lambda client: client.query_statistics())
    assert len(sent) == 1


def test_account_tokens_and_cookies_are_isolated(store):
    for account in ("student-a", "student-b"):
        cache(store, account, username=account, cookies=[
            {"name": "account", "value": account, "domain": "bykc.buaa.edu.cn", "path": "/sscv"},
        ])

    def handler(request):
        token = request.headers["authtoken"]
        assert request.headers["cookie"] == "account=" + token
        return ok({"owner": token})

    manager = manager_for(store, handler)
    for account in ("student-a", "student-b", "student-a"):
        assert manager.run(account, lambda client: client.query_statistics()) == {"owner": account}


@pytest.mark.parametrize("failure", ["timeout", "bad-envelope", "redirect", "503"])
def test_unknown_write_is_not_resubmitted_even_after_restart(store, failure):
    cache(store)
    sent = []

    def handler(request):
        sent.append(request)
        if "queryStatisticByUserId" in request.url.path:
            return ok()
        if failure == "timeout":
            raise httpx.ReadTimeout("lost response", request=request)
        if failure == "bad-envelope":
            return httpx.Response(200, json={"data": {}})
        if failure == "redirect":
            return httpx.Response(307, headers={"Location": "https://bykc.buaa.edu.cn/cas-login"})
        return httpx.Response(503)

    for coordinates in [(1.0, 2.0), (3.0, 4.0)]:
        manager = manager_for(store, handler)
        with pytest.raises(WriteOutcomeUnknown):
            manager.run(USER, lambda client: client.sign_course(42, *coordinates, 1))
        assert manager.run(USER, lambda client: client.query_statistics()) == {}
        manager.close()
    assert sum(request.url.path.endswith("signCourseByUser") for request in sent) == 1
