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
    "initStudInfo",
    "initSelCourses",
    "initTSCourses",
    "initSCC",
    "initACC",
    "scConflictCheck",
    "scSubmit",
    "cancelSC",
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
                    await client.call_tool("initSelCourses", {})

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
                assert cache_file.is_file()

                # Tool call now succeeds with the dynamically synced cookies
                res = await client.call_tool("initSelCourses", {})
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

            # 0. initStudInfo: get student ID and basic profile
            res0 = await client.call_tool("initStudInfo", {})
            assert res0.structured_content == {"success": True}

            # 1. initSelCourses: Cookie + X-Requested-With header
            res1 = await client.call_tool("initSelCourses", {})
            assert res1.structured_content == {"success": True}

            # 2. initTSCourses: studNo + scSemester + type
            res2 = await client.call_tool(
                "initTSCourses",
                {"studNo": "250000001", "scSemester": "20262027s", "type": "selectCourse"},
            )
            assert res2.structured_content == {"success": True}

            # 3. initSCC: smallSort (UTF-8 URL-encoded)
            res3 = await client.call_tool(
                "initSCC", {"smallSort": "思想政治理论课选修类"}
            )
            assert res3.structured_content == {"success": True}

            # 4. initACC: auto-fills DataTables defaults and passes courseCode
            res4 = await client.call_tool("initACC", {"courseCode": "016033"})
            assert res4.structured_content == {"success": True}

            # 5. scConflictCheck: cttId
            res5 = await client.call_tool("scConflictCheck", {"cttId": 292318})
            assert res5.structured_content == {"success": True}

            # 6. scSubmit: boolean serialized as lowercase `false`
            res6 = await client.call_tool(
                "scSubmit", {"cttId": 292318, "needMaterial": False}
            )
            assert res6.structured_content == {"success": True}

            # 7. cancelSC: form fields encoded cleanly
            res7 = await client.call_tool(
                "cancelSC", {"courseCode": "016033", "classNo": 7, "cancelType": 2}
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
                await client.call_tool("initSelCourses", {})

            status = _read_resource_json(
                await client.read_resource(COOKIE_STATUS_RESOURCE_URI)
            )
            assert status["ready"] is False
            assert status["status"] == "expired"

    asyncio.run(exercise())
