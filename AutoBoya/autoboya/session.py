from __future__ import annotations

import errno
import os
import re
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TypeVar

import httpx

from .auth import AuthClient, AuthSession, CaptchaChallenge
from .bykc import BykcClient
from .cookies import restore_cookies, serialize_cookies
from .exceptions import (
    AuthenticationRequired, BusinessRateLimited, CaptchaRequired, CooldownActive, LoginError,
    SessionExpired, WriteOutcomeUnknown,
)
from .http import new_http_client, response_delay, retry_delay
from .logging import mask_username
from .storage import AutoBoyaStore, try_get_keyring_password

CaptchaProvider = Callable[[CaptchaChallenge], str | None]
T = TypeVar("T")


def password_for(store: AutoBoyaStore, username: str) -> str:
    password = try_get_keyring_password(username) or store.load_unsafe_password(username)
    if not password:
        raise LoginError(f"No stored password for {mask_username(username)}")
    return password


def _session_path(username: str) -> str:
    if not re.fullmatch(r"[\w@.-]+", username) or username in {".", ".."}:
        raise LoginError("账号格式无效")
    return f"sessions/{username}.json"


@contextmanager
def _account_guard(store: AutoBoyaStore, username: str):
    """Serialize credential use with other threads and desktop processes."""
    path = store.path(_session_path(username) + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    time.sleep(0.05)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        # Closing the handle releases the lock, including on process exit.
        yield


@dataclass
class PendingLogin:
    auth: AuthClient
    password: str
    marker: str
    challenge: CaptchaChallenge | None = None


def _route(use_vpn: bool) -> str:
    return "vpn" if use_vpn else "direct"


class SessionManager:
    """Per-account authentication, cookie persistence and school request embargo."""

    def __init__(
        self,
        store: AutoBoyaStore,
        *,
        configure: Callable[[BykcClient], BykcClient] = lambda client: client,
        http_factory: Callable[[], httpx.Client] = new_http_client,
        now: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.configure = configure
        self.http_factory = http_factory
        self.now = now
        self.clients: dict[str, BykcClient] = {}
        self._pending: dict[str, PendingLogin] = {}
        self._challenges: dict[str, tuple[bool, float, str]] = {}

    def _load(self, username: str) -> dict:
        state = self.store.load_json(_session_path(username), {})
        if not isinstance(state, dict) or state.get("username", username) != username:
            state = {}
        if not isinstance(state.get("cookies"), list):
            state.update(cookies=[], bykc_token=None)
        state.setdefault("cookies", [])
        state.setdefault("uncertain_writes", {})
        state.setdefault("cas", "unknown")
        state.setdefault("webvpn", "unknown")
        state.setdefault("bykc", "cached" if state.get("bykc_token") else "unknown")
        state.setdefault("use_vpn", True)
        if not isinstance(state.get("routes"), dict):
            state["routes"] = {}
            if state.get("bykc_token"):
                state["routes"][_route(state["use_vpn"])] = {"token": state["bykc_token"], "bykc": "cached"}
        return state

    def _save(self, username: str, state: dict) -> None:
        state.update(version=2, username=username)
        self.store.save_json(_session_path(username), state, mode=0o600)

    def _accept(self, session: AuthSession, state: dict, *, interactive: bool = False) -> None:
        if interactive:
            state["routes"].clear()
        state["routes"][_route(session.use_vpn)] = {"token": session.bykc_token, "bykc": "valid", "cas": "valid"}
        if interactive or not state.get("bykc_token"):
            state.update(bykc_token=session.bykc_token, use_vpn=session.use_vpn)
        state.update(cookies=session.cookies, cas="valid", bykc="valid", pause=None, auth_flow=None)
        if session.use_vpn:
            state["webvpn"] = "valid"
        self._save(session.username, state)

    def _pause(self, username: str, state: dict, exc: LoginError) -> None:
        layer = exc.layer if isinstance(exc, AuthenticationRequired) else "cas"
        state[layer] = "captcha" if isinstance(exc, CaptchaRequired) else "expired"
        state.update(pause={"layer": layer, "captcha": isinstance(exc, CaptchaRequired)},
                     bykc_token=None, bykc="expired")
        state["routes"].clear()
        self._save(username, state)

    def check_wait(self, state: dict) -> None:
        remaining = state.get("retry_until", 0) - self.now()
        if remaining > 0:
            raise CooldownActive(remaining)

    def retry_until(self, username: str) -> float:
        return self._load(username).get("retry_until", 0)

    @contextmanager
    def _watch(self, username: str, state: dict, http: httpx.Client, *, cookies: bool):
        def before(_request: httpx.Request) -> None:
            self.check_wait(state)

        def after(response: httpx.Response) -> None:
            changed = False
            if response_delay(response):
                now = self.now()
                until = now + retry_delay(response.headers.get("retry-after"), now)
                if until > state.get("retry_until", 0):
                    state["retry_until"] = until
                    changed = True
            if cookies:
                saved = serialize_cookies(http)
                if saved != state["cookies"]:
                    state["cookies"] = saved
                    changed = True
            if changed:
                self._save(username, state)

        http.event_hooks["request"].insert(0, before)
        http.event_hooks["response"].append(after)
        try:
            yield
        finally:
            http.event_hooks["request"].remove(before)
            http.event_hooks["response"].remove(after)

    def _client(self, username: str, state: dict) -> BykcClient:
        if username not in self.clients:
            self.clients[username] = self.configure(BykcClient(
                state.get("bykc_token") or "", http_client=self.http_factory(), use_vpn=state["use_vpn"],
            ))
        client = self.clients[username]
        client.token = state.get("bykc_token") or ""
        if serialize_cookies(client.client) != state["cookies"]:
            client.client.cookies.jar.clear()
            restore_cookies(client.client, state["cookies"])
        return client

    def _reuse(self, username: str, state: dict, client: BykcClient, route: bool) -> None:
        auth = AuthClient(self.store, client.client, use_vpn=route)
        try:
            session = auth.reuse_session(username)
        except CaptchaRequired as exc:
            exc.resume_form = (route, self.now(), auth.captcha_form) if auth.captcha_form else None
            raise
        self._accept(session, state)
        client.token = session.bykc_token

    def run(self, username: str, operation: Callable[[BykcClient], T]) -> T:
        with _account_guard(self.store, username):
            state = self._load(username)
            self.check_wait(state)
            pause = state.get("pause")
            if pause:
                if pause["captcha"]:
                    raise CaptchaRequired(None)
                raise AuthenticationRequired(layer=pause["layer"])
            client = self._client(username, state)

            def ensure_route(route: bool) -> None:
                credential = state["routes"].get(_route(route), {})
                if token := credential.get("token"):
                    client.token = token
                else:
                    self._reuse(username, state, client, route)

            def invalidate_route(route: bool) -> None:
                state["routes"][_route(route)] = {"bykc": "expired"}
                if route == state["use_vpn"]:
                    state.update(bykc_token=None, bykc="expired")
                self._save(username, state)

            def recover_read(route: bool, request: Callable[[], T]) -> T:
                invalidate_route(route)
                self._reuse(username, state, client, route)
                try:
                    return request()
                except SessionExpired as exc:
                    invalidate_route(route)
                    raise AuthenticationRequired("学校拒绝了新博雅凭证，请重新认证", layer="bykc") from exc

            def begin_write(key: str) -> None:
                self.check_wait(state)
                if key in state["uncertain_writes"]:
                    raise WriteOutcomeUnknown()
                state["uncertain_writes"][key] = self.now()
                self._save(username, state)

            def finish_write(key: str) -> None:
                del state["uncertain_writes"][key]
                self._save(username, state)

            client.ensure_route, client.before_write, client.after_write = ensure_route, begin_write, finish_write
            client.invalidate_route, client.recover_read = invalidate_route, recover_read
            try:
                with self._watch(username, state, client.client, cookies=True):
                    if not state["routes"] and not state["cookies"]:
                        raise AuthenticationRequired()
                    return operation(client)
            except (AuthenticationRequired, CaptchaRequired) as exc:
                if isinstance(exc, CaptchaRequired) and exc.resume_form:
                    self._challenges[username] = exc.resume_form
                self._pause(username, state, exc)
                raise
            except BusinessRateLimited as exc:
                if state.get("retry_until", 0) <= self.now():
                    state["retry_until"] = self.now() + exc.remaining
                    self._save(username, state)
                raise
            finally:
                client.ensure_route = client.invalidate_route = client.recover_read = None
                client.before_write = client.after_write = None

    def start_login(self, username: str, password: str, *, use_vpn: bool = True,
                    expected_token: str | None = None) -> AuthSession:
        before = self._load(username)
        if expected_token is None:
            expected_token = before.get("bykc_token") or ""
        with _account_guard(self.store, username):
            state = self._load(username)
            self.check_wait(state)
            if state.get("bykc_token") and state["bykc_token"] != expected_token:
                return AuthSession(username, state["bykc_token"], state["cookies"], state["use_vpn"])
            current = self._pending.get(username)
            if current and current.marker == state.get("auth_flow") and current.password == password and current.challenge:
                raise CaptchaRequired(current.challenge)
            if state.get("auth_flow") != before.get("auth_flow"):
                raise CaptchaRequired(None)
            if username in self._pending:
                self.cancel_login(username)
            previous_challenge = self._challenges.pop(username, None)
            if previous_challenge and self.now() - previous_challenge[1] <= 300:
                use_vpn = previous_challenge[0]
            else:
                previous_challenge = None
            auth = AuthClient(self.store, self.http_factory(), use_vpn=use_vpn)
            pending = PendingLogin(auth, password, uuid.uuid4().hex)
            self._pending[username] = pending
            state["auth_flow"] = pending.marker
            try:
                with self._watch(username, state, auth.client, cookies=False):
                    if previous_challenge:
                        restore_cookies(auth.client, state["cookies"])
                        auth.resume_captcha(previous_challenge[2])
                    auth.preflight_login()
                    session = auth.login(username, password)
            except CaptchaRequired as exc:
                pending.challenge = exc.challenge
                self._pause(username, state, exc)
                if exc.challenge is None:
                    self.cancel_login(username)
                raise
            except BaseException:
                self.cancel_login(username)
                raise
            self._accept(session, state, interactive=True)
            self.cancel_login(username)
            return session

    def complete_login(self, username: str, captcha: str) -> AuthSession:
        with _account_guard(self.store, username):
            state = self._load(username)
            self.check_wait(state)
            pending = self._pending.get(username)
            if pending is None or state.get("auth_flow") != pending.marker:
                self.cancel_login(username)
                raise LoginError("登录过程已结束，请重新输入账号密码")
            if not captcha.strip():
                raise LoginError("请输入学校验证码")
            try:
                with self._watch(username, state, pending.auth.client, cookies=False):
                    session = pending.auth.login(username, pending.password, captcha=captcha.strip())
            except CaptchaRequired as exc:
                pending.challenge = exc.challenge
                self._pause(username, state, exc)
                if exc.challenge is None:
                    self.cancel_login(username)
                raise
            except BaseException:
                self.cancel_login(username)
                raise
            self._accept(session, state, interactive=True)
            self.cancel_login(username)
            return session

    def cancel_login(self, username: str) -> None:
        if pending := self._pending.pop(username, None):
            pending.auth.client.close()

    def close(self) -> None:
        for username in list(self._pending):
            self.cancel_login(username)
        for client in self.clients.values():
            client.client.close()
        self.clients.clear()


def save_session(store: AutoBoyaStore, session: AuthSession) -> None:
    manager = SessionManager(store)
    with _account_guard(store, session.username):
        manager._accept(session, manager._load(session.username), interactive=True)


def login_and_save(store: AutoBoyaStore, username: str, captcha_provider: CaptchaProvider | None = None) -> AuthSession:
    manager = SessionManager(store)
    expected_token = manager._load(username).get("bykc_token") or ""
    try:
        try:
            return manager.start_login(username, password_for(store, username), expected_token=expected_token)
        except CaptchaRequired as exc:
            while captcha_provider is not None and exc.challenge is not None:
                value = captcha_provider(exc.challenge)
                if not value:
                    break
                try:
                    return manager.complete_login(username, value)
                except CaptchaRequired as next_challenge:
                    exc = next_challenge
            raise CaptchaRequired(None, f"CAPTCHA required; run autoboya login {username} interactively") from exc
    finally:
        manager.close()


def call_with_reauth(
    store: AutoBoyaStore,
    username: str,
    operation: Callable[[BykcClient], T],
    captcha_provider: CaptchaProvider | None = None,
) -> T:
    """Run through the account session. CAPTCHA input belongs to explicit login."""
    manager = SessionManager(store)
    try:
        return manager.run(username, operation)
    finally:
        manager.close()


class AccountBykcClient(BykcClient):
    """Compatibility entry point for callers that use the individual client methods."""

    def __init__(self, manager: SessionManager, username: str, source: BykcClient) -> None:
        super().__init__(source.token, http_client=source.client, use_vpn=source.use_vpn)
        self.manager, self.username = manager, username

    def call(self, api, payload=None):
        def request(client):
            try:
                return client.call(api, payload)
            finally:
                self.token = client.token

        return self.manager.run(self.username, request)


def ensure_bykc_client(
    store: AutoBoyaStore,
    username: str,
    captcha_provider: CaptchaProvider | None = None,
) -> BykcClient:
    manager = SessionManager(store)

    def connect(source: BykcClient) -> BykcClient:
        source.ensure_route(source.use_vpn)
        return AccountBykcClient(manager, username, source)

    try:
        return manager.run(username, connect)
    except BaseException:
        manager.close()
        raise


def force_login_bykc_client(
    store: AutoBoyaStore,
    username: str,
    captcha_provider: CaptchaProvider | None = None,
) -> BykcClient:
    login_and_save(store, username, captcha_provider=captcha_provider)
    return ensure_bykc_client(store, username)
