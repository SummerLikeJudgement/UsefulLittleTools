from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from playwright.sync_api import APIRequestContext, Error, Page, Response, TimeoutError, sync_playwright

from config import Credentials


SITE_URL = "https://studyroom.ecnu.edu.cn/"
SSO_HOST = "sso.ecnu.edu.cn"
LOAD_TIMEOUT_MS = 30_000
FORM_TIMEOUT_MS = 10_000
MANUAL_TIMEOUT_MS = 120_000


class LoginError(Exception):
    pass


class CachedSessionError(LoginError):
    pass


@dataclass(frozen=True)
class PortalSession:
    account: str | int
    token: str = field(repr=False)
    cookies: list[dict] = field(default_factory=list, repr=False)


def _is_https_host(url: str, host: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == host


def read_portal_session(page: Page) -> PortalSession:
    if not _is_https_host(page.url, urlsplit(SITE_URL).netloc):
        raise LoginError("浏览器未进入华师空间管理系统。")
    try:
        session = page.evaluate(
            """origin => {
                if (location.origin !== origin) return null;
                const user = JSON.parse(sessionStorage.getItem('userInfo'));
                return {token: user?.token, account: user?.accNo};
            }""",
            SITE_URL.rstrip("/"),
        )
        if not isinstance(session, dict):
            raise LoginError("预约系统尚未建立登录会话。")
        token, account = session.get("token"), session.get("account")
        if not isinstance(token, str) or not token.strip() or type(account) not in (str, int) or not account:
            raise LoginError("预约系统尚未建立登录会话。")
        cookies = page.context.cookies([SITE_URL, f"{SITE_URL}ic-web/"])
    except Error:
        raise LoginError("无法读取预约系统的登录状态。") from None
    return PortalSession(account, token, cookies)


@contextmanager
def open_cached_request(session: PortalSession) -> Iterator[APIRequestContext]:
    with ExitStack() as stack:
        try:
            playwright = stack.enter_context(sync_playwright())
            request = playwright.request.new_context(
                storage_state={"cookies": session.cookies, "origins": []}
            )
        except (Error, OSError, TypeError, ValueError):
            raise CachedSessionError("无法使用本地预约会话。") from None
        try:
            yield request
        finally:
            with suppress(Error):
                request.dispose()


def _wait_for_portal_session(page: Page, timeout: int) -> None:
    page.wait_for_function(
        """origin => {
            if (location.origin !== origin) return false;
            try {
                const user = JSON.parse(sessionStorage.getItem('userInfo'));
                return typeof user?.token === 'string' && user.token.length > 0 && Boolean(user.accNo);
            } catch {
                return false;
            }
        }""",
        arg=SITE_URL.rstrip("/"),
        timeout=timeout,
    )


def _login(page: Page, credentials: Credentials, notify: Callable[[str], None]) -> None:
    try:
        page.goto(SITE_URL, wait_until="domcontentloaded", timeout=LOAD_TIMEOUT_MS)
        page.wait_for_url(
            lambda url: _is_https_host(url, SSO_HOST),
            wait_until="domcontentloaded",
            timeout=LOAD_TIMEOUT_MS,
        )
    except TimeoutError:
        raise LoginError("等待华东师大统一登录页超时。") from None

    form = page.locator("#normalLoginForm")
    try:
        form.locator("#nameInput[name=username]").fill(
            credentials.username, timeout=FORM_TIMEOUT_MS
        )
        form.locator("input[type=password]").fill(
            credentials.password, timeout=FORM_TIMEOUT_MS
        )
        form.locator("#submitBtn").click(timeout=FORM_TIMEOUT_MS)
        _wait_for_portal_session(page, FORM_TIMEOUT_MS)
        return
    except TimeoutError:
        notify("请按浏览器提示完成验证，或等待预约系统建立会话。本次最多再等待 2 分钟。")

    try:
        _wait_for_portal_session(page, MANUAL_TIMEOUT_MS)
    except TimeoutError:
        raise LoginError("未在等待时间内建立预约会话。请检查浏览器中的登录提示。") from None


@contextmanager
def open_site(
    credentials: Credentials,
    *,
    notify: Callable[[str], None] = print,
    on_response: Callable[[Response], None] | None = None,
) -> Iterator[Page]:
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(headless=False)
        except Error:
            raise LoginError("无法启动 Chromium。请检查 `uv run playwright install chromium`。") from None

        with browser, browser.new_context(locale="zh-CN", timezone_id="Asia/Shanghai") as context:
            try:
                page = context.new_page()
                if on_response is not None:
                    page.on("response", on_response)
                _login(page, credentials, notify)
            except Error:
                raise LoginError("无法完成登录。请检查网络和浏览器页面。") from None
            yield page
