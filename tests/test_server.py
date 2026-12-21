"""Tests for the DHU Lesson Selection FastMCP server and Cookie bridge."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx2
import pytest
from fastmcp import Client

from dhu_lesson_mcp.cookie_bridge import CookieReceiverServer, parse_session_cookies
from dhu_lesson_mcp.openapi_loader import load_openapi_spec
from dhu_lesson_mcp.server import COOKIE_STATUS_RESOURCE_URI, create_server

EXPECTED_TOOLS = {
    "get_student_info",
    "get_selected_courses",
    "get_training_plan_courses",
    "list_category_courses",
    "list_course_classes",
    "check_course_conflict",
    "select_course",
    "drop_course",
    "retry_tool",
}


def _collect_refs(node: object) -> list[str]:
    refs: list[str] = []
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            refs.append(ref)
        for v in node.values():
            refs.extend(_collect_refs(v))
    elif isinstance(node, list):
        for item in node:
            refs.extend(_collect_refs(item))
    return refs


def _read_resource_json(contents: list[object]) -> dict[str, object]:
    assert contents, "Expected non-empty resource contents"
    text = getattr(contents[0], "text", None)
    assert isinstance(text, str)
    return json.loads(text)


def test_load_openapi_spec_resolves_all_external_refs() -> None:
    spec = load_openapi_spec()

    assert spec["openapi"] == "3.0.3"
    assert len(spec["paths"]) == 8
    assert "XRequestedWithHeader" in spec["components"]["parameters"]
    assert "StudentBasisInfo" in spec["components"]["schemas"]
    assert "SelectedCourse" in spec["components"]["schemas"]
    assert "CourseDetail" in spec["components"]["schemas"]

    refs = _collect_refs(spec)
    assert refs, "Expected internal $ref entries in bundled spec"
    for ref in refs:
        assert ref.startswith("#/components/"), f"Unresolved external ref: {ref}"


def test_parse_session_cookies() -> None:
    assert parse_session_cookies("ABC123") == {"JSESSIONID": "ABC123"}
    assert parse_session_cookies("ABC123", cookie_name="CUSTOM") == {"CUSTOM": "ABC123"}
    assert parse_session_cookies("JSESSIONID=ABC123; newjwgl=newjwgl_03") == {
        "JSESSIONID": "ABC123",
        "newjwgl": "newjwgl_03",
    }

    with pytest.raises(ValueError):
        parse_session_cookies("   ")


def test_server_instructions_explain_two_round_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("JSESSION", raising=False)
    monkeypatch.delenv("JSESSIONID", raising=False)
    monkeypatch.setattr("dhu_lesson_mcp.server.load_dotenv", lambda *a, **kw: False)

    mcp = create_server(enable_cookie_server=False, cache_path=None)
    instructions = mcp.instructions or ""
    assert "第一轮" in instructions
    assert "随机" in instructions
    assert "第二轮" in instructions
    assert "先到先得" in instructions
    assert "applyCnt" in instructions
    assert COOKIE_STATUS_RESOURCE_URI in instructions


def test_cookie_receiver_bridge_and_resource_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("JSESSION", raising=False)
    monkeypatch.delenv("JSESSIONID", raising=False)
    monkeypatch.setattr("dhu_lesson_mcp.server.load_dotenv", lambda *a, **kw: False)

    seen_cookies: list[str] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_cookies.append(request.headers.get("cookie", ""))
        return httpx2.Response(200, json={"success": True})

    cache_file = tmp_path / "cookie.json"
    mcp = create_server(
        enable_cookie_server=True,
        cookie_server_port=0,
        cache_path=cache_file,
        transport=httpx2.MockTransport(handler),
    )
    receiver: CookieReceiverServer = mcp._cookie_receiver  # type: ignore[attr-defined]
    assert receiver is not None and receiver.running

    try:
        async def exercise() -> None:
            async with Client(mcp) as client:
                # Resource is registered and initially reports not ready
                resources = await client.list_resources()
                uris = {str(r.uri) for r in resources}
                assert COOKIE_STATUS_RESOURCE_URI in uris

                initial = _read_resource_json(
                    await client.read_resource(COOKIE_STATUS_RESOURCE_URI)
                )
                assert initial["ready"] is False
                assert initial["status"] == "missing"
                assert initial["cookie_names"] == []

                # Calling a tool before Cookie sync returns a clear error
                with pytest.raises(Exception, match="Cookie|dhu://cookie/status"):
                    await client.call_tool("get_selected_courses", {})

                # Web origins are blocked by CSRF origin guard
                with httpx2.Client(trust_env=False) as http:
                    blocked = http.post(
                        receiver.cookie_url,
                        headers={"Origin": "https://evil.example.com"},
                        json={"cookies": {"JSESSIONID": "bad"}},
                    )
                    assert blocked.status_code == 403

                    # Chrome extension pushes cookies
                    synced = http.post(
                        receiver.cookie_url,
                        headers={"Origin": "chrome-extension://abcdefghijklmnop"},
                        json={
                            "cookies": {
                                "JSESSIONID": "secret-session-42",
                                "newjwgl": "newjwgl_03",
                            }
                        },
                    )
                    assert synced.status_code == 200
                    assert synced.json()["ready"] is True
                    assert (
                        synced.headers.get("access-control-allow-origin")
                        == "chrome-extension://abcdefghijklmnop"
                    )

                # Resource now reports ready without leaking raw Cookie values
                raw_contents = await client.read_resource(COOKIE_STATUS_RESOURCE_URI)
                assert "secret-session-42" not in getattr(raw_contents[0], "text", "")
                ready_state = _read_resource_json(raw_contents)
                assert ready_state["ready"] is True
                assert ready_state["status"] == "ready"
                assert ready_state["source"] == "chrome-extension"
                assert ready_state["has_jsessionid"] is True
                assert ready_state["has_node_cookie"] is True
                assert ready_state["cookie_names"] == ["JSESSIONID", "newjwgl"]
                assert "receiver_url" not in ready_state
                assert cache_file.is_file()

                # Tool call now succeeds with the dynamically synced cookies
                res = await client.call_tool("get_selected_courses", {})
                assert res.structured_content == {"success": True}
                assert len(seen_cookies) == 1
                assert "JSESSIONID=secret-session-42" in seen_cookies[0]
                assert "newjwgl=newjwgl_03" in seen_cookies[0]

                # Clearing remote cookies resets readiness
                with httpx2.Client(trust_env=False) as http:
                    cleared = http.delete(
                        receiver.cookie_url,
                        headers={"Origin": "chrome-extension://abcdefghijklmnop"},
                    )
                    assert cleared.status_code == 200
                    assert cleared.json()["ready"] is False

                after_clear = _read_resource_json(
                    await client.read_resource(COOKIE_STATUS_RESOURCE_URI)
                )
                assert after_clear["ready"] is False
                assert after_clear["status"] == "missing"

        asyncio.run(exercise())
    finally:
        receiver.stop()


def test_mcp_tools_registration_and_requests() -> None:
    captured: list[tuple[httpx2.Request, bytes]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        # Read directly from request.stream to verify what is actually sent on the wire
        wire_bytes = b"".join(chunk for chunk in request.stream)
        captured.append((request, wire_bytes))
        return httpx2.Response(200, json={"success": True})

    transport = httpx2.MockTransport(handler)
    mcp = create_server(
        jsession="test-session-token-999",
        enable_cookie_server=False,
        cache_path=None,
        transport=transport,
    )

    async def exercise() -> None:
        async with Client(mcp) as client:
            tools = await client.list_tools()
            tool_names = {tool.name for tool in tools}
            assert tool_names == EXPECTED_TOOLS

            # 0. get_student_info: get student ID and basic profile
            res0 = await client.call_tool("get_student_info", {})
            assert res0.structured_content == {"success": True}

            # 1. get_selected_courses: Cookie + X-Requested-With header
            res1 = await client.call_tool("get_selected_courses", {})
            assert res1.structured_content == {"success": True}

            # 2. get_training_plan_courses: studNo + scSemester + type
            res2 = await client.call_tool(
                "get_training_plan_courses",
                {"studNo": "250000001", "scSemester": "20262027s", "type": "selectCourse"},
            )
            assert res2.structured_content == {"success": True}

            # 3. list_category_courses: smallSort (UTF-8 URL-encoded)
            res3 = await client.call_tool(
                "list_category_courses", {"smallSort": "思想政治理论课选修类"}
            )
            assert res3.structured_content == {"success": True}

            # 4. list_course_classes: auto-fills DataTables defaults and passes courseCode
            res4 = await client.call_tool("list_course_classes", {"courseCode": "016033"})
            assert res4.structured_content == {"success": True}

            # 5. check_course_conflict: cttId
            res5 = await client.call_tool("check_course_conflict", {"cttId": 292318})
            assert res5.structured_content == {"success": True}

            # 6. select_course: boolean serialized as lowercase `false`
            res6 = await client.call_tool(
                "select_course", {"cttId": 292318, "needMaterial": False}
            )
            assert res6.structured_content == {"success": True}

            # 7. drop_course: form fields encoded cleanly
            res7 = await client.call_tool(
                "drop_course", {"courseCode": "016033", "classNo": 7, "cancelType": 2}
            )
            assert res7.structured_content == {"success": True}

    asyncio.run(exercise())

    assert len(captured) == 8

    # Verify request 0: initStudInfo
    req0, _ = captured[0]
    assert req0.method == "POST"
    assert str(req0.url) == "https://jwgl.dhu.edu.cn/dhu/studentui/initstudinfo"
    assert "JSESSIONID=test-session-token-999" in req0.headers.get("cookie", "")
    assert req0.headers.get("x-requested-with") == "XMLHttpRequest"

    # Verify request 1: initSelCourses
    req1, _ = captured[1]
    assert req1.method == "POST"
    assert str(req1.url) == "https://jwgl.dhu.edu.cn/dhu/selectcourse/initSelCourses"
    assert "JSESSIONID=test-session-token-999" in req1.headers.get("cookie", "")
    assert req1.headers.get("x-requested-with") == "XMLHttpRequest"

    # Verify request 2: initTSCourses
    req2, body2 = captured[2]
    assert str(req2.url) == "https://jwgl.dhu.edu.cn/dhu/selectcourse/initTSCourses"
    form2 = parse_qs(body2.decode("utf-8"))
    assert form2 == {
        "studNo": ["250000001"],
        "scSemester": ["20262027s"],
        "type": ["selectCourse"],
    }

    # Verify request 3: initSCC
    req3, body3 = captured[3]
    assert str(req3.url) == "https://jwgl.dhu.edu.cn/dhu/selectcourse/initSCC"
    form3 = parse_qs(body3.decode("utf-8"))
    assert form3 == {"smallSort": ["思想政治理论课选修类"]}

    # Verify request 4: initACC
    req4, body4 = captured[4]
    assert str(req4.url) == "https://jwgl.dhu.edu.cn/dhu/selectcourse/initACC"
    assert "application/x-www-form-urlencoded" in req4.headers.get("content-type", "")
    assert int(req4.headers["content-length"]) == len(body4)
    form4 = parse_qs(body4.decode("utf-8"), keep_blank_values=True)
    assert form4["courseCode"] == ["016033"]
    assert form4["iDisplayLength"] == ["-1"]
    assert form4["iColumns"] == ["10"]
    assert form4["bSortable_0"] == ["false"]

    # Verify request 5: scConflictCheck
    req5, body5 = captured[5]
    assert str(req5.url) == "https://jwgl.dhu.edu.cn/dhu/selectcourse/scConflictCheck"
    assert parse_qs(body5.decode("utf-8")) == {"cttId": ["292318"]}

    # Verify request 6: scSubmit
    req6, body6 = captured[6]
    assert str(req6.url) == "https://jwgl.dhu.edu.cn/dhu/selectcourse/scSubmit"
    assert "JSESSIONID=test-session-token-999" in req6.headers.get("cookie", "")
    form6 = parse_qs(body6.decode("utf-8"))
    assert form6["cttId"] == ["292318"]
    assert form6["needMaterial"] == ["false"]

    # Verify request 7: cancelSC
    req7, body7 = captured[7]
    assert str(req7.url) == "https://jwgl.dhu.edu.cn/dhu/selectcourse/cancelSC"
    form7 = parse_qs(body7.decode("utf-8"))
    assert form7["courseCode"] == ["016033"]
    assert form7["classNo"] == ["7"]
    assert form7["cancelType"] == ["2"]


def test_cas_login_response_surfaces_clear_auth_error_and_marks_expired() -> None:
    transport = httpx2.MockTransport(
        lambda request: httpx2.Response(200, text="/dhu/casLogin")
    )
    mcp = create_server(
        jsession="expired-token",
        enable_cookie_server=False,
        cache_path=None,
        transport=transport,
    )

    async def exercise() -> None:
        async with Client(mcp) as client:
            with pytest.raises(Exception, match="401.*Cookie|401.*JSESSION"):
                await client.call_tool("get_selected_courses", {})

            status = _read_resource_json(
                await client.read_resource(COOKIE_STATUS_RESOURCE_URI)
            )
            assert status["ready"] is False
            assert status["status"] == "expired"

    asyncio.run(exercise())


def test_response_compaction_strips_noise_and_preserves_key_fields() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.endswith("/studentui/initstudinfo"):
            return httpx2.Response(
                200,
                json={
                    "success": True,
                    "studBasis": {
                        "basisNo": "250000001",
                        "basisName": "张三",
                        "basisClass": "电信类2609",
                        "basisPhoto": "/student/enrollPhoto/2025a/250000001.jpg",
                        "warnFlag": "PASS",
                        "warnLvl": "无",
                        "regStatus": "已注册",
                        "regFlag": "PASS",
                        "basisLoginTime": "2026/12/09 17:18",
                    },
                },
            )
        if path.endswith("/selectcourse/initACC"):
            return httpx2.Response(
                200,
                json={
                    "success": True,
                    "curCourse": {
                        "kcbh": "016033",
                        "courseId": 32410,
                        "kcmc": "高等数学（3）（强化）",
                        "xf": 3.0,
                        "sfjrjd": "是",
                        "sfjxf": "是",
                        "jxdg_url": "/data/dhu_jw/very/long/path.docx",
                        "jxrl_url": "/data/dhu_jw/very/long/path2.docx",
                        "cjsj": "2025-04-25 11:30:41",
                    },
                    "aaData": [
                        {
                            "cttId": 292312,
                            "classNo": 1,
                            "crCode": "016033",
                            "crName": "高等数学（3）（强化）",
                            "techName": "高剑明",
                            "techNo": "10142503",
                            "technicalTitle": "副教授",
                            "sex": "男",
                            "office": "2号楼447",
                            "email": "test@dhu.edu.cn",
                            "phone": "123456",
                            "homepage": "https://example.com",
                            "extend1": "",
                            "extend2": "很长的教师寄语",
                            "priorMajors": "松江校区",
                            "onlyPrior": 0,
                            "inPriorScope": 0,
                            "maxCnt": 140,
                            "applyCnt": 154,
                            "enrollCnt": 0,
                            "classTime1": "周一.1.2节",
                            "classTime4": None,
                            "roomcode1": "松1229",
                            "roomcode4": "",
                            "useWeek1": "1-8周",
                            "useWeek4": "",
                        }
                    ],
                },
            )
        if path.endswith("/selectcourse/initTSCourses"):
            return httpx2.Response(
                200,
                json={
                    "success": True,
                    "tsCourses": {
                        "crScores": {
                            "016021": [["20262027a", 84.0, 2.5, 0]],
                            "016033": [["20262027s", None, 3.0, 0]],
                        }
                    },
                },
            )
        return httpx2.Response(200, json={"success": False, "msg": "课程时间冲突"})

    # Default compact_response=True
    mcp = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        transport=httpx2.MockTransport(handler),
    )

    async def exercise_compact() -> None:
        async with Client(mcp) as client:
            stud = (await client.call_tool("get_student_info", {})).structured_content
            assert stud == {
                "success": True,
                "studBasis": {"basisNo": "250000001", "basisName": "张三"},
            }

            acc = (
                await client.call_tool("list_course_classes", {"courseCode": "016033"})
            ).structured_content
            assert acc["curCourse"] == {
                "kcbh": "016033",
                "kcmc": "高等数学（3）（强化）",
                "xf": 3.0,
                "sfjrjd": "是",
                "sfjxf": "是",
            }
            cls = acc["aaData"][0]
            assert cls["cttId"] == 292312
            assert cls["techName"] == "高剑明"
            assert cls["classTime1"] == "周一.1.2节"
            assert "crCode" not in cls
            assert "crName" not in cls
            assert "technicalTitle" not in cls
            assert "office" not in cls
            assert "email" not in cls
            assert "extend2" not in cls
            assert "classTime4" not in cls
            assert "roomcode4" not in cls
            assert "useWeek4" not in cls

            ts = (
                await client.call_tool(
                    "get_training_plan_courses",
                    {"studNo": "250000001", "scSemester": "20262027s", "type": "selectCourse"},
                )
            ).structured_content
            assert ts["tsCourses"]["crScores"] == {
                "016021": ["20262027a"],
                "016033": ["20262027s"],
            }

            # Error responses with success=False are kept intact
            err = (
                await client.call_tool("check_course_conflict", {"cttId": 292312})
            ).structured_content
            assert err == {"success": False, "msg": "课程时间冲突"}

    asyncio.run(exercise_compact())

    # Escape hatch: compact_response=False keeps raw fields
    mcp_raw = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        compact_response=False,
        cache_path=None,
        transport=httpx2.MockTransport(handler),
    )

    async def exercise_raw() -> None:
        async with Client(mcp_raw) as client:
            stud = (await client.call_tool("get_student_info", {})).structured_content
            assert "basisPhoto" in stud["studBasis"]

    asyncio.run(exercise_raw())


def test_timeout_env_default_and_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dhu_lesson_mcp.server.load_dotenv", lambda *a, **kw: False)
    monkeypatch.delenv("DHU_HTTP_TIMEOUT", raising=False)
    monkeypatch.delenv("DHU_HTTP_MAX_RETRIES", raising=False)
    monkeypatch.delenv("DHU_HTTP_RETRY_BACKOFF", raising=False)

    mcp_default = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
    )
    provider_default = mcp_default.providers[-1]
    assert provider_default._client.timeout == httpx2.Timeout(10.0)  # type: ignore[attr-defined]

    monkeypatch.setenv("DHU_HTTP_TIMEOUT", "5.5")
    mcp_custom = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
    )
    provider_custom = mcp_custom.providers[-1]
    assert provider_custom._client.timeout == httpx2.Timeout(5.5)  # type: ignore[attr-defined]

    with pytest.raises(ValueError, match="timeout"):
        create_server(
            jsession="test-token",
            timeout=0,
            enable_cookie_server=False,
            cache_path=None,
        )

    with pytest.raises(ValueError, match="max_retries"):
        create_server(
            jsession="test-token",
            max_retries=-1,
            enable_cookie_server=False,
            cache_path=None,
        )


def test_retry_on_timeout_and_preserves_request_body() -> None:
    attempts = 0
    seen_bodies: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        body = b"".join(chunk for chunk in request.stream)
        seen_bodies.append(body)
        if attempts <= 2:
            raise httpx2.ReadTimeout("timed out", request=request)
        return httpx2.Response(200, json={"success": True})

    mcp = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=2,
        retry_backoff=0.0,
        transport=httpx2.MockTransport(handler),
    )

    async def exercise() -> None:
        async with Client(mcp) as client:
            res = await client.call_tool("list_course_classes", {"courseCode": "016033"})
            assert res.structured_content == {"success": True}

    asyncio.run(exercise())

    assert attempts == 3
    assert len(seen_bodies) == 3
    final_form = parse_qs(seen_bodies[-1].decode("utf-8"), keep_blank_values=True)
    assert final_form["courseCode"] == ["016033"]
    assert final_form["iDisplayLength"] == ["-1"]
    assert final_form["iColumns"] == ["10"]
    assert final_form["bSortable_0"] == ["false"]


def test_retry_exhaustion_and_disable_via_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("dhu_lesson_mcp.server.load_dotenv", lambda *a, **kw: False)
    attempts = 0

    def always_timeout(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        raise httpx2.ReadTimeout("still timing out", request=request)

    mcp = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=1,
        retry_backoff=0.0,
        transport=httpx2.MockTransport(always_timeout),
    )

    async def exercise(server: object) -> None:
        async with Client(server) as client:  # type: ignore[arg-type]
            with pytest.raises(Exception, match="[Tt]im"):
                await client.call_tool("get_selected_courses", {})

    asyncio.run(exercise(mcp))
    assert attempts == 2

    # Disable retries via env var
    attempts = 0
    monkeypatch.setenv("DHU_HTTP_MAX_RETRIES", "0")
    monkeypatch.setenv("DHU_HTTP_RETRY_BACKOFF", "0")
    mcp_no_retry = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        transport=httpx2.MockTransport(always_timeout),
    )

    asyncio.run(exercise(mcp_no_retry))
    assert attempts == 1


def test_retry_on_transient_5xx_and_no_retry_on_4xx() -> None:
    attempts_5xx = 0

    def flaky_503(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts_5xx
        attempts_5xx += 1
        if attempts_5xx == 1:
            return httpx2.Response(503, text="Service Unavailable")
        return httpx2.Response(200, json={"success": True})

    mcp_503 = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=2,
        retry_backoff=0.0,
        transport=httpx2.MockTransport(flaky_503),
    )

    async def exercise_503() -> None:
        async with Client(mcp_503) as client:
            res = await client.call_tool("get_selected_courses", {})
            assert res.structured_content == {"success": True}

    asyncio.run(exercise_503())
    assert attempts_5xx == 2

    attempts_4xx = 0

    def bad_request(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts_4xx
        attempts_4xx += 1
        return httpx2.Response(400, json={"success": False, "error": "bad request"})

    mcp_400 = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=2,
        retry_backoff=0.0,
        transport=httpx2.MockTransport(bad_request),
    )

    async def exercise_400() -> None:
        async with Client(mcp_400) as client:
            with pytest.raises(Exception, match="400"):
                await client.call_tool("get_selected_courses", {})

    asyncio.run(exercise_400())
    assert attempts_4xx == 1


def test_retry_tool_retries_on_timeout_and_returns_result() -> None:
    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise httpx2.ReadTimeout("timed out", request=request)
        return httpx2.Response(
            200,
            json={
                "success": True,
                "studBasis": {
                    "basisNo": "250000001",
                    "basisName": "张三",
                    "basisClass": "电信类2609",
                },
            },
        )

    mcp = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=0,
        transport=httpx2.MockTransport(handler),
    )

    async def exercise() -> None:
        async with Client(mcp) as client:
            res = await client.call_tool(
                "retry_tool",
                {
                    "tool_name": "get_student_info",
                    "arguments": {},
                    "max_retries": 3,
                    "retry_interval": 0.0,
                },
            )
            assert res.structured_content == {
                "success": True,
                "studBasis": {"basisNo": "250000001", "basisName": "张三"},
            }

    asyncio.run(exercise())
    assert attempts == 3


def test_retry_tool_stops_at_max_retries_on_timeout() -> None:
    attempts = 0

    def always_timeout(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        raise httpx2.ReadTimeout("timed out", request=request)

    mcp = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=0,
        transport=httpx2.MockTransport(always_timeout),
    )

    async def exercise() -> None:
        async with Client(mcp) as client:
            with pytest.raises(Exception, match="[Tt]im"):
                await client.call_tool(
                    "retry_tool",
                    {
                        "tool_name": "get_selected_courses",
                        "arguments": {},
                        "max_retries": 2,
                        "retry_interval": 0.0,
                    },
                )

    asyncio.run(exercise())
    assert attempts == 3


def test_retry_tool_raises_on_unknown_tool_and_invalid_params() -> None:
    mcp = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=0,
        transport=httpx2.MockTransport(
            lambda request: httpx2.Response(200, json={"success": True})
        ),
    )

    async def exercise() -> None:
        async with Client(mcp) as client:
            with pytest.raises(Exception, match="工具不存在|Unknown"):
                await client.call_tool(
                    "retry_tool", {"tool_name": "non_existent_tool"}
                )
            with pytest.raises(Exception, match="递归"):
                await client.call_tool("retry_tool", {"tool_name": "retry_tool"})
            with pytest.raises(Exception, match="max_retries"):
                await client.call_tool(
                    "retry_tool",
                    {"tool_name": "get_student_info", "max_retries": -1},
                )
            with pytest.raises(Exception, match="retry_interval"):
                await client.call_tool(
                    "retry_tool",
                    {"tool_name": "get_student_info", "retry_interval": -0.5},
                )

    asyncio.run(exercise())


def test_retry_tool_does_not_retry_non_timeout_errors() -> None:
    attempts = 0

    def bad_request(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        return httpx2.Response(400, json={"success": False, "error": "bad request"})

    mcp = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=0,
        transport=httpx2.MockTransport(bad_request),
    )

    async def exercise() -> None:
        async with Client(mcp) as client:
            with pytest.raises(Exception, match="400"):
                await client.call_tool(
                    "retry_tool",
                    {
                        "tool_name": "get_selected_courses",
                        "arguments": {},
                        "max_retries": 3,
                        "retry_interval": 0.0,
                    },
                )

    asyncio.run(exercise())
    assert attempts == 1


def test_retry_tool_respects_retry_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr("dhu_lesson_mcp.server.asyncio.sleep", fake_sleep)

    attempts = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise httpx2.ReadTimeout("timed out", request=request)
        return httpx2.Response(200, json={"success": True})

    mcp = create_server(
        jsession="test-token",
        enable_cookie_server=False,
        cache_path=None,
        max_retries=0,
        transport=httpx2.MockTransport(handler),
    )

    async def exercise() -> None:
        async with Client(mcp) as client:
            res = await client.call_tool(
                "retry_tool",
                {
                    "tool_name": "get_selected_courses",
                    "arguments": {},
                    "max_retries": 3,
                    "retry_interval": 0.25,
                },
            )
            assert res.structured_content == {"success": True}

    asyncio.run(exercise())
    assert attempts == 3
    assert sleeps == [0.25, 0.25]


def test_custom_and_missing_instructions_file(tmp_path: Path) -> None:
    custom_file = tmp_path / "custom_instructions.md"
    custom_file.write_text("\n  自定义 Agent 提示词内容  \n", encoding="utf-8")

    mcp = create_server(
        jsession="test-token",
        instructions_path=custom_file,
        enable_cookie_server=False,
        cache_path=None,
    )
    assert mcp.instructions == "自定义 Agent 提示词内容"

    missing_file = tmp_path / "does_not_exist.md"
    with pytest.raises(FileNotFoundError, match="does_not_exist.md"):
        create_server(
            jsession="test-token",
            instructions_path=missing_file,
            enable_cookie_server=False,
            cache_path=None,
        )
