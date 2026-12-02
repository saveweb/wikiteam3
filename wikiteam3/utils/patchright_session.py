"""Optional Patchright (Google Chrome) HTTP session backend."""

from contextlib import ExitStack, contextmanager
from email.utils import parsedate_to_datetime
import io
import time
from typing import Callable, Optional
from urllib.parse import urlsplit

import requests
from requests.hooks import dispatch_hook
from requests.structures import CaseInsensitiveDict
from requests.utils import get_encoding_from_headers

PATCHRIGHT_INSTALL_HINT = (
    "Patchright backend requires the optional 'patchright' dependency and Google Chrome.\n"
    "Install it with:\n"
    "  pip install 'wikiteam3[patchright]' && python -m patchright install chrome\n"
    "or with uv:\n"
    "  uv tool install 'wikiteam3[patchright]' && \"$(uv tool dir)/wikiteam3/bin/patchright\" install chrome"
)

_RETRYABLE_STATUS_CODES = (429, 500, 502, 503, 504)
_STRIPPED_REQUEST_HEADERS = frozenset({"connection", "content-length", "cookie", "host", "transfer-encoding"})


def _load_patchright():
    try:
        from patchright.sync_api import (
            Error as PatchrightError,
            TimeoutError as PatchrightTimeout,
            sync_playwright,
        )
    except ImportError as exc:
        raise ImportError(PATCHRIGHT_INSTALL_HINT) from exc
    return sync_playwright, PatchrightError, PatchrightTimeout


def _timeout_to_ms(timeout) -> int:
    if timeout is None:
        return 0
    if isinstance(timeout, tuple):
        values = [value for value in timeout if value is not None]
        if not values:
            return 0
        seconds = max(values)
    else:
        seconds = timeout
    return max(1, int(float(seconds) * 1000))


def _cookies_to_patchright(cookiejar) -> list[dict]:
    cookies = []
    for cookie in cookiejar or []:
        if not cookie.domain:
            continue
        cookies.append(
            {
                "name": cookie.name,
                "value": cookie.value or "",
                "domain": cookie.domain,
                "path": cookie.path or "/",
                "expires": -1 if cookie.expires is None else cookie.expires,
                "httpOnly": cookie.has_nonstandard_attr("HTTPOnly"),
                "secure": bool(cookie.secure),
                "sameSite": "Lax",
            }
        )
    return cookies


def _retry_delay(attempt: int, response: Optional[requests.Response] = None) -> None:
    if response is not None and (retry_after := response.headers.get("retry-after")):
        try:
            seconds = (
                int(retry_after)
                if retry_after.isdecimal()
                else parsedate_to_datetime(retry_after).timestamp() - time.time()
            )
            time.sleep(max(0.0, seconds))
            return
        except (ValueError, OverflowError):
            pass
    if attempt:
        time.sleep(2**attempt + 5)


def _proxy_config(proxies: dict) -> Optional[dict]:
    proxy_url = proxies.get("https") or proxies.get("http") or proxies.get("all")
    if not proxy_url:
        return None
    parsed = urlsplit(proxy_url)
    if not parsed.scheme or not parsed.hostname:
        return {"server": proxy_url}
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port else ""
    config = {"server": f"{parsed.scheme}://{host}{port}"}
    if parsed.username:
        config["username"] = parsed.username
    if parsed.password:
        config["password"] = parsed.password
    return config


class PatchrightSession(requests.Session):
    """requests.Session backed by a Patchright Chrome context and shared cookies."""

    is_patchright = True

    def __init__(
        self,
        *,
        retries: int = 5,
        verbose: bool = False,
        random_user_agent: Optional[Callable[[], str]] = None,
    ):
        super().__init__()
        self._sync_playwright, self._patchright_error, self._patchright_timeout = _load_patchright()
        self.retries = max(0, int(retries))
        self.verbose = verbose
        self.random_user_agent = random_user_agent
        self._retry_enabled = True
        self._resources = ExitStack()
        self._playwright = None
        self._browser_ctx = None
        self._bg_page = None

    def close(self):
        self._resources.close()
        self._playwright = None
        self._browser_ctx = None
        self._bg_page = None
        super().close()

    def _ensure_browser_context(self):
        if self._browser_ctx is not None:
            return self._browser_ctx

        if self._playwright is None:
            self._playwright = self._resources.enter_context(self._sync_playwright())

        launch_kwargs = {"channel": "chrome", "headless": False}
        if proxy := _proxy_config(self.proxies):
            launch_kwargs["proxy"] = proxy

        browser = self._playwright.chromium.launch(**launch_kwargs)
        self._resources.callback(browser.close)

        user_agent = self.random_user_agent() if self.random_user_agent else self.headers.get("User-Agent")
        if isinstance(user_agent, bytes):
            user_agent = user_agent.decode("latin-1")

        extra_headers = {
            k: v.decode("latin-1") if isinstance(v, bytes) else str(v)
            for k, v in self.headers.items()
            if k.lower() not in {"user-agent", "accept-encoding", "connection"}
        }

        context_kwargs = {
            "ignore_https_errors": not bool(self.verify),
            "user_agent": user_agent,
            "extra_http_headers": extra_headers,
        }
        if isinstance(self.auth, tuple) and len(self.auth) == 2:
            context_kwargs["http_credentials"] = {
                "username": str(self.auth[0]),
                "password": str(self.auth[1]),
            }

        context = browser.new_context(**context_kwargs)
        self._resources.callback(context.close)

        cookies = _cookies_to_patchright(self.cookies)
        if cookies:
            context.add_cookies(cookies)

        self._browser_ctx = context
        return context

    def _ensure_page(self):
        if self._bg_page is not None:
            return self._bg_page

        context = self._ensure_browser_context()
        cdp = context.browser.new_browser_cdp_session()
        try:
            # This Chrome instance owns exactly one ephemeral browser context.
            [context_id] = cdp.send("Target.getBrowserContexts")["browserContextIds"]
            with context.expect_page() as pending:
                cdp.send(
                    "Target.createTarget",
                    {
                        "url": "about:blank",
                        "browserContextId": context_id,
                        "background": True,
                    },
                )
            self._bg_page = pending.value
            return self._bg_page
        finally:
            cdp.detach()

    def render_html(self, url: str, *, timeout: float = 30) -> Optional[str]:
        """Navigate the reused background tab to solve JS/Cloudflare challenges."""
        # Initialize browser/page outside the error handler so launch/install errors surface directly.
        page = self._ensure_page()
        if self.random_user_agent:
            page.set_extra_http_headers({"User-Agent": self.random_user_agent()})
        deadline = time.monotonic() + timeout
        try:
            response = page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
            while response is not None:
                if self.verbose:
                    print(f"Resp: {response.status} {response.status_text} {response.url}")
                if response.ok:
                    return page.content()
                remaining = deadline - time.monotonic()
                if response.headers.get("cf-mitigated") != "challenge" or remaining <= 0:
                    break
                # Let Chrome finish the site's interstitial and load the original document.
                with page.expect_navigation(wait_until="domcontentloaded", timeout=remaining * 1000) as navigation:
                    pass
                # A history update can finish without loading a new document.
                if navigation.value is not None:
                    response = navigation.value
        except self._patchright_error:
            return None
        return None

    @contextmanager
    def _without_retries(self):
        previous = self._retry_enabled
        self._retry_enabled = False
        try:
            yield
        finally:
            self._retry_enabled = previous

    def get_no_retry(self, url: str, **kwargs) -> requests.Response:
        with self._without_retries():
            return self.get(url, **kwargs)

    def _fetch(
        self,
        request: requests.PreparedRequest,
        *,
        headers: dict[str, str],
        body: Optional[bytes],
        timeout_ms: int,
        max_redirects: int,
    ) -> requests.Response:
        # Initialize outside the request error handler so browser installation errors report directly.
        context = self._ensure_browser_context().request
        try:
            fetch_kwargs = {
                "method": request.method,
                "headers": headers,
                "timeout": timeout_ms,
                "max_redirects": max_redirects,
            }
            if body is not None:
                fetch_kwargs["data"] = body
            pw_response = context.fetch(request.url, **fetch_kwargs)
            try:
                content = pw_response.body()
                if self.verbose:
                    print(f"Reqs: {request.method} {request.url}")
                    print(f"Resp: {pw_response.status} {pw_response.status_text} {pw_response.url}")
                resp = requests.Response()
                resp.status_code = pw_response.status
                resp.reason = pw_response.status_text
                resp.url = pw_response.url
                resp.headers = CaseInsensitiveDict(pw_response.headers)
                resp._content = content
                resp._content_consumed = True
                resp.raw = io.BytesIO(content)
                resp.request = request
                resp.encoding = get_encoding_from_headers(resp.headers)
                return resp
            finally:
                pw_response.dispose()
        except self._patchright_error as error:
            # Request failure logs can include authorization and cookie headers.
            message = error.message.split("\nCall log:", 1)[0]
            if isinstance(error, self._patchright_timeout):
                raise requests.exceptions.ReadTimeout(message, request=request) from None
            if "Max redirect count exceeded" in message:
                raise requests.exceptions.TooManyRedirects(message, request=request) from None
            if "failed to decompress" in message:
                raise requests.exceptions.ContentDecodingError(message, request=request) from None
            raise requests.exceptions.ConnectionError(message, request=request) from None

    def send(self, request: requests.PreparedRequest, **kwargs) -> requests.Response:
        allow_redirects = kwargs.get("allow_redirects", True)
        timeout_ms = _timeout_to_ms(kwargs.get("timeout"))
        max_redirects = 30 if allow_redirects else 0

        headers = {
            k: v.decode("latin-1") if isinstance(v, bytes) else str(v)
            for k, v in request.headers.items()
            if k.lower() not in _STRIPPED_REQUEST_HEADERS
        }

        body = request.body
        if isinstance(body, str):
            body = body.encode("utf-8")
        elif body is not None and not isinstance(body, (bytes, bytearray)):
            body = body.read()

        retries = self.retries if self._retry_enabled else 0
        attempt = 0
        while True:
            try:
                response = self._fetch(
                    request,
                    headers=headers,
                    body=body,
                    timeout_ms=timeout_ms,
                    max_redirects=max_redirects,
                )
            except (requests.exceptions.ContentDecodingError, requests.exceptions.TooManyRedirects):
                raise
            except (requests.exceptions.ConnectionError, requests.exceptions.ReadTimeout) as error:
                response = None
                failure = error
                if "aborted" in str(error) or "ECONNRESET" in str(error):
                    headers["Accept-Encoding"] = "identity"
            else:
                if not self._retry_enabled or response.status_code not in _RETRYABLE_STATUS_CODES:
                    return dispatch_hook("response", request.hooks, response, **kwargs)
                failure = requests.exceptions.RetryError(
                    f"HTTP {response.status_code} {response.reason} for {response.url}",
                    response=response,
                    request=request,
                )

            if attempt < retries:
                _retry_delay(attempt, response)
                attempt += 1
                continue
            raise failure
