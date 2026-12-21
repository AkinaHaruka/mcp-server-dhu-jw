"""HTTP client layer for DHU academic affairs API requests.

Provides form-urlencoded normalization, dynamic Cookie injection, session-expiry
detection, response field compaction, and transient timeout/5xx retry transport.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Self
from urllib.parse import parse_qsl, urlencode

import httpx2

from dhu_lesson_mcp.cookie_bridge import CookieStore
from dhu_lesson_mcp.response_filter import filter_response_payload

DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_RETRY_BACKOFF = 0.5
RETRYABLE_EXCEPTIONS = (
    httpx2.TimeoutException,
    httpx2.NetworkError,
    httpx2.RemoteProtocolError,
)
RETRYABLE_STATUS_CODES = frozenset({502, 503, 504})
DEFAULT_REFERER = "https://jwgl.dhu.edu.cn/dhu/selectcourse/toSH"

logger = logging.getLogger(__name__)

# jQuery DataTables default parameters expected by POST /selectcourse/initACC
INIT_ACC_DEFAULT_FORM_FIELDS: dict[str, str] = {
    "sEcho": "1",
    "iColumns": "10",
    "sColumns": "",
    "iDisplayStart": "0",
    "iDisplayLength": "-1",
    "mDataProp_0": "cttId",
    "mDataProp_1": "classNo",
    "mDataProp_2": "maxCnt",
    "mDataProp_3": "applyCnt",
    "mDataProp_4": "enrollCnt",
    "mDataProp_5": "priorMajors",
    "mDataProp_6": "techName",
    "mDataProp_7": "cttId",
    "mDataProp_8": "cttId",
    "mDataProp_9": "cttId",
    "iSortCol_0": "0",
    "sSortDir_0": "asc",
    "iSortingCols": "1",
    "bSortable_0": "false",
    "bSortable_1": "false",
    "bSortable_2": "false",
    "bSortable_3": "false",
    "bSortable_4": "false",
    "bSortable_5": "false",
    "bSortable_6": "false",
    "bSortable_7": "false",
    "bSortable_8": "false",
    "bSortable_9": "false",
}


def _normalize_form_urlencoded_request(request: httpx2.Request) -> None:
    """Normalize form-urlencoded request bodies for DHU Java backend compatibility.

    1. Lowercases Python-style `True`/`False` form values to `true`/`false`.
    2. Fills default jQuery DataTables parameters for `/selectcourse/initACC` when omitted.
    """
    content_type = request.headers.get("content-type", "").lower()
    if "application/x-www-form-urlencoded" not in content_type:
        return

    raw_body = request.read().decode("utf-8")
    pairs = parse_qsl(raw_body, keep_blank_values=True)
    normalized: list[tuple[str, str]] = []
    present_keys: set[str] = set()

    for key, val in pairs:
        present_keys.add(key)
        if val == "True":
            val = "true"
        elif val == "False":
            val = "false"
        normalized.append((key, val))

    if request.url.path.rstrip("/").endswith("/selectcourse/initACC"):
        defaults_to_add = [
            (k, v)
            for k, v in INIT_ACC_DEFAULT_FORM_FIELDS.items()
            if k not in present_keys
        ]
        # Keep DataTables defaults ahead of courseCode, matching browser request order
        normalized = defaults_to_add + normalized

    encoded = urlencode(normalized).encode("utf-8")
    request._content = encoded
    request.stream = httpx2.ByteStream(encoded)
    request.headers["content-length"] = str(len(encoded))
    request.headers["content-type"] = "application/x-www-form-urlencoded;charset=UTF-8"


class RetryingAsyncTransport(httpx2.AsyncBaseTransport):
    """Async transport wrapper that retries transient network failures and 502/503/504."""

    def __init__(
        self,
        wrapped: httpx2.AsyncBaseTransport,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    ) -> None:
        self._wrapped = wrapped
        self._max_retries = max_retries
        self._retry_backoff = retry_backoff

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        body = await request.aread()
        for attempt in range(self._max_retries + 1):
            if attempt > 0:
                request._content = body
                request.stream = httpx2.ByteStream(body)

            delay = self._retry_backoff * (2**attempt)
            try:
                response = await self._wrapped.handle_async_request(request)
            except RETRYABLE_EXCEPTIONS as exc:
                if attempt >= self._max_retries:
                    raise
                logger.warning(
                    "HTTP request failed (%s: %s) for %s %s; retrying (%d/%d) in %.2fs",
                    type(exc).__name__,
                    exc,
                    request.method,
                    request.url,
                    attempt + 1,
                    self._max_retries,
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

            if (
                response.status_code in RETRYABLE_STATUS_CODES
                and attempt < self._max_retries
            ):
                await response.aclose()
                logger.warning(
                    "HTTP %d for %s %s; retrying (%d/%d) in %.2fs",
                    response.status_code,
                    request.method,
                    request.url,
                    attempt + 1,
                    self._max_retries,
                    delay,
                )
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

            return response

        raise RuntimeError("Unreachable retry loop termination")  # pragma: no cover

    async def aclose(self) -> None:
        await self._wrapped.aclose()

    async def __aenter__(self) -> Self:
        await self._wrapped.__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self._wrapped.__aexit__(*args)


def create_http_client(
    *,
    base_url: str,
    cookie_store: CookieStore,
    timeout: float = DEFAULT_TIMEOUT,
    max_retries: int = DEFAULT_MAX_RETRIES,
    retry_backoff: float = DEFAULT_RETRY_BACKOFF,
    trust_env: bool = False,
    compact_response: bool = True,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> httpx2.AsyncClient:
    """Create an `httpx2.AsyncClient` that dynamically injects active DHU cookies."""
    if timeout <= 0:
        raise ValueError(f"请求超时时间（timeout）必须大于 0，当前值为 {timeout}。")
    if max_retries < 0:
        raise ValueError(f"最大重试次数（max_retries）不能为负数，当前值为 {max_retries}。")
    if retry_backoff < 0:
        raise ValueError(
            f"重试退避基准时间（retry_backoff）不能为负数，当前值为 {retry_backoff}。"
        )

    async def _on_request(request: httpx2.Request) -> None:
        cookies = cookie_store.get_cookies()
        if not cookies:
            raise ValueError(
                "教务系统 Cookie 尚未就绪或已过期。请先读取资源 dhu://cookie/status 查看状态，"
                "并引导用户在 Chrome 浏览器登录 https://jwgl.dhu.edu.cn/dhu/ 后通过扩展同步 Cookie。"
            )
        request.headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
        _normalize_form_urlencoded_request(request)

    async def _on_response(response: httpx2.Response) -> None:
        """Detect DHU session-expired 200 responses and compact verbose JSON payloads."""
        if response.status_code != 200:
            return

        raw = await response.aread()
        text = raw.decode("utf-8", errors="replace").strip()
        lower = text.lower()
        if text == "/dhu/casLogin" or lower.startswith(("<!doctype html", "<html")):
            cookie_store.mark_expired()
            payload = json.dumps(
                {
                    "success": False,
                    "error": (
                        "教务系统会话已过期或无效，请在 Chrome 重新登录 "
                        "https://jwgl.dhu.edu.cn/dhu/ 并通过浏览器扩展同步 Cookie（或更新 JSESSION）。"
                    ),
                    "upstream": text[:120],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            response.status_code = 401
            response._content = payload
            response.headers["content-type"] = "application/json; charset=utf-8"
            response.headers["content-length"] = str(len(payload))
            return

        if compact_response and text:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                return
            filtered = filter_response_payload(response.request.url.path, data)
            if filtered is not data:
                encoded = json.dumps(filtered, ensure_ascii=False).encode("utf-8")
                response._content = encoded
                response.headers["content-length"] = str(len(encoded))

    headers = {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": DEFAULT_REFERER,
    }
    client = httpx2.AsyncClient(
        base_url=base_url,
        headers=headers,
        timeout=timeout,
        follow_redirects=False,
        trust_env=trust_env,
        event_hooks={"request": [_on_request], "response": [_on_response]},
        transport=transport,
    )
    if max_retries > 0:
        client._transport = RetryingAsyncTransport(
            client._transport,
            max_retries=max_retries,
            retry_backoff=retry_backoff,
        )
        for pattern, mounted in list(client._mounts.items()):
            if mounted is not None:
                client._mounts[pattern] = RetryingAsyncTransport(
                    mounted,
                    max_retries=max_retries,
                    retry_backoff=retry_backoff,
                )
    return client


__all__ = [
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_REFERER",
    "DEFAULT_RETRY_BACKOFF",
    "DEFAULT_TIMEOUT",
    "INIT_ACC_DEFAULT_FORM_FIELDS",
    "RETRYABLE_EXCEPTIONS",
    "RETRYABLE_STATUS_CODES",
    "RetryingAsyncTransport",
    "create_http_client",
]
