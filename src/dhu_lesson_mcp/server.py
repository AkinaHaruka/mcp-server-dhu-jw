"""FastMCP server exposing DHU course selection OpenAPI endpoints."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx2
from dotenv import load_dotenv
from fastmcp import FastMCP

from dhu_lesson_mcp.cookie_bridge import (
    DEFAULT_COOKIE_CACHE_PATH,
    DEFAULT_COOKIE_NAME,
    DEFAULT_COOKIE_SERVER_HOST,
    DEFAULT_COOKIE_SERVER_PORT,
    CookieReceiverServer,
    CookieStore,
    parse_session_cookies,
)
from dhu_lesson_mcp.openapi_loader import DEFAULT_OPENAPI_PATH, load_openapi_spec
from dhu_lesson_mcp.response_filter import filter_response_payload

DEFAULT_TIMEOUT = 30.0
DEFAULT_REFERER = "https://jwgl.dhu.edu.cn/dhu/selectcourse/toSH"
COOKIE_STATUS_RESOURCE_URI = "dhu://cookie/status"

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

SERVER_INSTRUCTIONS = """
东华大学教务系统选课 MCP 服务器（基于 OpenAPI 规范封装）。

## 选课机制说明（重要）
东华大学本科生选课分为两轮：
1. **第一轮选课（预选/抽签轮）**：不分提交先后顺序，选课结束后由系统随机分配是否录取。
   - 因此在第一轮中出现「已报名/申请人数（`applyCnt`）大于课程容量上限（`maxCnt`）」属于**完全正常现象**，请不要对此感到困惑，也不要误判为“已满无法报名”，学生依然可以正常报名该教学班参与抽签；此阶段已录取人数（`enrollCnt`）通常为 `0`。
2. **第二轮选课（正选/补退选轮）**：采用**先到先得**机制，选上即直接录取，此时应关注剩余名额（`maxCnt - enrollCnt`）。

## Cookie 鉴权与状态检查
- 本服务器内置本地 Cookie 接收服务，配合项目 `chrome-extension/` 浏览器扩展自动从 Chrome 同步教务系统 Cookie，**无需在环境变量中手动配置 `JSESSION`**（如配置了环境变量 `JSESSION` 也可作为兜底）。
- 在调用任何教务接口前，或遇到鉴权失败提示时，请先读取 MCP Resource `dhu://cookie/status` 确认 Cookie 是否已就绪；若未就绪或已过期，请引导用户在 Chrome 登录 `https://jwgl.dhu.edu.cn/dhu/` 并通过扩展同步。

## 推荐调用流程
1. 读取资源 `dhu://cookie/status`，确认 Cookie 状态为 `ready`。
2. 调用 `get_student_info` 获取当前登录学生的学号（`studBasis.basisNo`）和姓名（`studBasis.basisName`）。
3. 调用 `get_selected_courses` 获取当前已选/已录取课程、学分统计与当前选课学期编号（`sct.selectSemester.semesterNo`）。
4. 调用 `get_training_plan_courses`（传入学号 `studNo`、学期编号 `scSemester`、`type="selectCourse"`）获取培养方案课程列表（提取 `courseCode`）与通识/选修小类列表。
5. 如需查询选修/选择性必修类课程，调用 `list_category_courses`（传入小类名称 `smallSort`）获取可选课程及 `courseCode`。
6. 调用 `list_course_classes`（传入 `courseCode`）查询该课程详情及所有可选教学班/教师（提取教学班 `cttId`）。
7. 选课前调用 `check_course_conflict`（传入 `cttId`）进行冲突检测。
8. 调用 `select_course`（传入 `cttId` 和 `needMaterial`）提交选课。
9. 如需退选，调用 `drop_course`（传入 `courseCode`、`classNo`、`cancelType`）。
""".strip()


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


def create_http_client(
    *,
    base_url: str,
    cookie_store: CookieStore,
    timeout: float = DEFAULT_TIMEOUT,
    trust_env: bool = False,
    compact_response: bool = True,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> httpx2.AsyncClient:
    """Create an `httpx2.AsyncClient` that dynamically injects active DHU cookies."""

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
    return httpx2.AsyncClient(
        base_url=base_url,
        headers=headers,
        timeout=timeout,
        follow_redirects=False,
        trust_env=trust_env,
        event_hooks={"request": [_on_request], "response": [_on_response]},
        transport=transport,
    )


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
    timeout: float | None = None,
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
    receiver_url: str | None = None
    if enable_cookie_server:
        cookie_receiver = CookieReceiverServer(
            cookie_store,
            host=DEFAULT_COOKIE_SERVER_HOST,
            port=cookie_server_port,
            cookie_name=resolved_cookie_name,
            sync_token=resolved_sync_token,
        )
        cookie_receiver.start()
        receiver_url = cookie_receiver.cookie_url

    client = create_http_client(
        base_url=base_url,
        cookie_store=cookie_store,
        timeout=timeout,
        trust_env=trust_env,
        compact_response=compact_response,
        transport=transport,
    )

    mcp = FastMCP.from_openapi(
        openapi_spec=spec,
        client=client,
        name=spec.get("info", {}).get("title", "DHU Lesson Selection MCP"),
        instructions=SERVER_INSTRUCTIONS,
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
            cookie_store.status(receiver_url=receiver_url),
            ensure_ascii=False,
            indent=2,
        )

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


if __name__ == "__main__":
    main()
