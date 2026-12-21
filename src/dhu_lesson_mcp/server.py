"""FastMCP server exposing DHU course selection OpenAPI endpoints."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx2
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError, ToolError
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.exceptions import is_timeout_error

from dhu_lesson_mcp.cookie_bridge import (
    DEFAULT_COOKIE_CACHE_PATH,
    DEFAULT_COOKIE_NAME,
    DEFAULT_COOKIE_SERVER_HOST,
    DEFAULT_COOKIE_SERVER_PORT,
    CookieReceiverServer,
    CookieStore,
    parse_session_cookies,
)
from dhu_lesson_mcp.http_client import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF,
    DEFAULT_TIMEOUT,
    RetryingAsyncTransport,
    create_http_client,
)
from dhu_lesson_mcp.openapi_loader import DEFAULT_OPENAPI_PATH, load_openapi_spec

COOKIE_STATUS_RESOURCE_URI = "dhu://cookie/status"

logger = logging.getLogger(__name__)


def _resolve_default_instructions_path() -> Path:
    """Locate `prompts/agent_instructions.md` in repo checkout or installed wheel."""
    repo_candidate = (
        Path(__file__).resolve().parents[2] / "prompts" / "agent_instructions.md"
    )
    if repo_candidate.is_file():
        return repo_candidate
    bundled_candidate = (
        Path(__file__).resolve().parent / "prompts" / "agent_instructions.md"
    )
    if bundled_candidate.is_file():
        return bundled_candidate
    return repo_candidate


DEFAULT_INSTRUCTIONS_PATH = _resolve_default_instructions_path()


def load_server_instructions(instructions_path: Path | str | None = None) -> str:
    """Load Agent instructions text from a Markdown file."""
    target = Path(instructions_path or DEFAULT_INSTRUCTIONS_PATH).resolve()
    if not target.is_file():
        raise FileNotFoundError(f"Agent instructions file not found: {target}")
    return target.read_text(encoding="utf-8").strip()


def _is_timeout_exception(exc: BaseException) -> bool:
    """Return True if exc or any chained cause/context represents a timeout."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (httpx2.TimeoutException, TimeoutError)) or is_timeout_error(cur):
            return True
        if isinstance(cur, ToolError) and "timed out" in str(cur).lower():
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _resolve_cache_path(cache_path: Path | str | None | object) -> Path | None:
    if cache_path is None:
        return None
    if isinstance(cache_path, Path):
        return cache_path
    if isinstance(cache_path, str):
        return Path(cache_path) if cache_path.strip() else None

    env_val = os.getenv("DHU_COOKIE_CACHE_PATH")
    if env_val is not None:
        return Path(env_val) if env_val.strip() else None
    return DEFAULT_COOKIE_CACHE_PATH


_UNSET = object()


def create_server(
    *,
    jsession: str | None = None,
    cookie_name: str | None = None,
    base_url: str | None = None,
    openapi_path: Path | str | None = None,
    instructions_path: Path | str | None = None,
    timeout: float | None = None,
    max_retries: int | None = None,
    retry_backoff: float | None = None,
    validate_output: bool | None = None,
    trust_env: bool | None = None,
    compact_response: bool | None = None,
    enable_cookie_server: bool | None = None,
    cookie_server_port: int | None = None,
    cookie_sync_token: str | None = None,
    cache_path: Path | str | None | object = _UNSET,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> FastMCP[Any]:
    """Build the FastMCP server from the modular OpenAPI specification."""
    load_dotenv()

    resolved_openapi_path = (
        openapi_path or os.getenv("DHU_OPENAPI_PATH") or DEFAULT_OPENAPI_PATH
    )
    spec = load_openapi_spec(resolved_openapi_path)

    resolved_instructions_path = (
        instructions_path
        or os.getenv("DHU_INSTRUCTIONS_PATH")
        or DEFAULT_INSTRUCTIONS_PATH
    )
    instructions = load_server_instructions(resolved_instructions_path)

    resolved_cookie_name = cookie_name or os.getenv(
        "DHU_COOKIE_NAME", DEFAULT_COOKIE_NAME
    )

    raw_jsession = (
        jsession
        if jsession is not None
        else (os.getenv("JSESSION") or os.getenv("JSESSIONID") or "")
    )
    initial_cookies: dict[str, str] | None = None
    initial_source: str | None = None
    if raw_jsession.strip():
        initial_cookies = parse_session_cookies(
            raw_jsession, cookie_name=resolved_cookie_name
        )
        initial_source = "env"

    resolved_cache_path = _resolve_cache_path(cache_path)
    cookie_store = CookieStore(
        initial_cookies=initial_cookies,
        initial_source=initial_source,
        cookie_name=resolved_cookie_name,
        cache_path=resolved_cache_path,
    )

    if base_url is None:
        env_base_url = os.getenv("DHU_BASE_URL")
        if env_base_url:
            base_url = env_base_url
        else:
            servers = spec.get("servers", [])
            if not servers or not servers[0].get("url"):
                raise ValueError(
                    "OpenAPI 规范中缺少 servers[0].url，且未提供 DHU_BASE_URL。"
                )
            base_url = servers[0]["url"]

    if timeout is None:
        timeout = float(os.getenv("DHU_HTTP_TIMEOUT", str(DEFAULT_TIMEOUT)))

    if max_retries is None:
        max_retries = int(os.getenv("DHU_HTTP_MAX_RETRIES", str(DEFAULT_MAX_RETRIES)))

    if retry_backoff is None:
        retry_backoff = float(
            os.getenv("DHU_HTTP_RETRY_BACKOFF", str(DEFAULT_RETRY_BACKOFF))
        )

    if validate_output is None:
        validate_output = os.getenv("DHU_VALIDATE_OUTPUT", "false").lower() in {
            "1",
            "true",
            "yes",
        }

    if trust_env is None:
        trust_env = os.getenv("DHU_TRUST_ENV", "false").lower() in {
            "1",
            "true",
            "yes",
        }

    if compact_response is None:
        compact_response = os.getenv("DHU_COMPACT_RESPONSE", "true").lower() in {
            "1",
            "true",
            "yes",
        }

    if enable_cookie_server is None:
        enable_cookie_server = os.getenv("DHU_ENABLE_COOKIE_SERVER", "true").lower() in {
            "1",
            "true",
            "yes",
        }

    if cookie_server_port is None:
        cookie_server_port = int(
            os.getenv("DHU_COOKIE_SERVER_PORT", str(DEFAULT_COOKIE_SERVER_PORT))
        )

    resolved_sync_token = (
        cookie_sync_token
        if cookie_sync_token is not None
        else os.getenv("DHU_COOKIE_SYNC_TOKEN")
    )

    cookie_receiver: CookieReceiverServer | None = None
    if enable_cookie_server:
        cookie_receiver = CookieReceiverServer(
            cookie_store,
            host=DEFAULT_COOKIE_SERVER_HOST,
            port=cookie_server_port,
            cookie_name=resolved_cookie_name,
            sync_token=resolved_sync_token,
        )
        cookie_receiver.start()

    client = create_http_client(
        base_url=base_url,
        cookie_store=cookie_store,
        timeout=timeout,
        max_retries=max_retries,
        retry_backoff=retry_backoff,
        trust_env=trust_env,
        compact_response=compact_response,
        transport=transport,
    )

    mcp = FastMCP.from_openapi(
        openapi_spec=spec,
        client=client,
        name=spec.get("info", {}).get("title", "DHU Lesson Selection MCP"),
        instructions=instructions,
        validate_output=validate_output,
        forward_client_headers=False,
    )

    @mcp.resource(
        COOKIE_STATUS_RESOURCE_URI,
        name="cookie_status",
        description=(
            "查看东华大学教务系统登录 Cookie 是否已就绪（包含是否含有 JSESSIONID 与 newjwgl，"
            "不含敏感 Cookie 原文）。调用选课接口前应先读取此资源确认状态。"
        ),
        mime_type="application/json",
    )
    def cookie_status() -> str:
        return json.dumps(
            cookie_store.status(),
            ensure_ascii=False,
            indent=2,
        )

    @mcp.tool(
        name="retry_tool",
        description=(
            "通用工具重试调用器：按指定工具名与参数调用目标工具，"
            "当遇到超时时按给定间隔重试，直到成功返回或达到最大重试次数。"
            "若指定的工具名不存在，将抛出异常。"
        ),
        output_schema=None,
    )
    async def retry_tool(
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        max_retries: int = 3,
        retry_interval: float = 1.0,
    ) -> ToolResult:
        if max_retries < 0:
            raise ValueError("max_retries 不能小于 0。")
        if retry_interval < 0:
            raise ValueError("retry_interval 不能小于 0。")
        if tool_name == "retry_tool":
            raise ValueError("不能通过 retry_tool 递归调用自身。")
        if await mcp.get_tool(tool_name) is None:
            raise NotFoundError(f"工具不存在: {tool_name!r}")

        for attempt in range(max_retries + 1):
            try:
                return await mcp.call_tool(tool_name, arguments or {})
            except Exception as exc:
                if not _is_timeout_exception(exc) or attempt >= max_retries:
                    raise
                logger.warning(
                    "Tool %r timed out (%s); retrying (%d/%d) in %.2fs",
                    tool_name,
                    exc,
                    attempt + 1,
                    max_retries,
                    retry_interval,
                )
                if retry_interval > 0:
                    await asyncio.sleep(retry_interval)

        raise RuntimeError("Unreachable retry loop termination")  # pragma: no cover

    # Expose handles for programmatic lifecycle management & testing
    mcp._cookie_store = cookie_store  # type: ignore[attr-defined]
    mcp._cookie_receiver = cookie_receiver  # type: ignore[attr-defined]
    return mcp


def main() -> None:
    """Entry point for running the DHU Lesson MCP server."""
    mcp = create_server()
    cookie_receiver: CookieReceiverServer | None = getattr(mcp, "_cookie_receiver", None)
    transport = os.getenv("MCP_TRANSPORT", "stdio").strip().lower()
    try:
        if transport == "stdio":
            mcp.run(transport="stdio", show_banner=False)
        else:
            host = os.getenv("MCP_HOST", "127.0.0.1")
            port = int(os.getenv("MCP_PORT", "8000"))
            mcp.run(transport=transport, host=host, port=port)
    finally:
        if cookie_receiver is not None:
            cookie_receiver.stop()


__all__ = [
    "COOKIE_STATUS_RESOURCE_URI",
    "DEFAULT_INSTRUCTIONS_PATH",
    "DEFAULT_MAX_RETRIES",
    "DEFAULT_RETRY_BACKOFF",
    "DEFAULT_TIMEOUT",
    "RetryingAsyncTransport",
    "create_http_client",
    "create_server",
    "load_server_instructions",
    "main",
]

if __name__ == "__main__":
    main()
