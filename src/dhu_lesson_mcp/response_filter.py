"""Declarative JSON response projection/compaction for DHU MCP endpoints.

Strips irrelevant fields and empty (`""` / `None`) slots from upstream DHU API
responses inside the shared `httpx2` response hook, keeping LLM context concise
without writing per-tool wrapper functions.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def _pick(
    obj: Any,
    keys: tuple[str, ...],
    *,
    drop_empty: bool = True,
) -> Any:
    """Keep only whitelisted keys from a dict, optionally omitting `None` / `""`."""
    if not isinstance(obj, dict):
        return obj
    result: dict[str, Any] = {}
    for key in keys:
        if key not in obj:
            continue
        val = obj[key]
        if drop_empty and (val is None or val == ""):
            continue
        result[key] = val
    return result


def _pick_list(
    items: Any,
    keys: tuple[str, ...],
    *,
    drop_empty: bool = True,
) -> Any:
    if not isinstance(items, list):
        return items
    return [_pick(item, keys, drop_empty=drop_empty) for item in items]


# ---------------------------------------------------------------------------
# Whitelisted fields per endpoint
# ---------------------------------------------------------------------------

STUD_BASIS_KEYS = ("basisNo", "basisName")

SELECTED_COURSE_KEYS = (
    "courseCode",
    "courseName",
    "classNo",
    "credit",
    "catetory",
    "optimal",
    "teachName",
    "isEnroll",
    "classTime1",
    "classTime2",
    "classTime3",
    "classTime4",
    "classRoom1",
    "classRoom2",
    "classRoom3",
    "classRoom4",
    "useWeek1",
    "useWeek2",
    "useWeek3",
    "useWeek4",
)

CUR_COURSE_KEYS = ("kcbh", "kcmc", "xf", "sfjrjd", "sfjxf")

AVAILABLE_CLASS_KEYS = (
    "cttId",
    "classNo",
    "techName",
    "priorMajors",
    "onlyPrior",
    "inPriorScope",
    "maxCnt",
    "applyCnt",
    "enrollCnt",
    "classTime1",
    "classTime2",
    "classTime3",
    "classTime4",
    "roomcode1",
    "roomcode2",
    "roomcode3",
    "roomcode4",
    "useWeek1",
    "useWeek2",
    "useWeek3",
    "useWeek4",
)

PLAN_COURSE_KEYS = (
    "courseCode",
    "courseName",
    "credit",
    "smallSort",
    "yearTerm",
    "joinScorePoint",
    "joinCredit",
)

CATEGORY_SCG_COURSE_KEYS = (
    "courseCode",
    "courseName",
    "credit",
    "yearTerm",
)

SELECTABLE_CATEGORY_COURSE_KEYS = (
    "courseCode",
    "courseName",
    "credit",
)


def _filter_init_stud_info(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "success" in data:
        out["success"] = data["success"]
    if "studBasis" in data:
        out["studBasis"] = _pick(data["studBasis"], STUD_BASIS_KEYS)
    return out


def _filter_init_sel_courses(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "success" in data:
        out["success"] = data["success"]
    if "credits" in data:
        out["credits"] = data["credits"]
    if isinstance(data.get("sct"), dict):
        sct = data["sct"]
        compact_sct: dict[str, Any] = {}
        if "selectCourseStatus" in sct:
            compact_sct["selectCourseStatus"] = sct["selectCourseStatus"]
        if isinstance(sct.get("selectSemester"), dict):
            compact_sct["selectSemester"] = _pick(
                sct["selectSemester"], ("semesterNo", "semesterName")
            )
        out["sct"] = compact_sct
    if "selectedCourses" in data:
        out["selectedCourses"] = _pick_list(
            data["selectedCourses"], SELECTED_COURSE_KEYS
        )
    if "enrollCourses" in data:
        out["enrollCourses"] = _pick_list(data["enrollCourses"], SELECTED_COURSE_KEYS)
    return out


def _filter_init_acc(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "success" in data:
        out["success"] = data["success"]
    if "curCourse" in data:
        out["curCourse"] = _pick(data["curCourse"], CUR_COURSE_KEYS)
    if "aaData" in data:
        out["aaData"] = _pick_list(data["aaData"], AVAILABLE_CLASS_KEYS)
    return out


def _filter_init_ts_courses(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "success" in data:
        out["success"] = data["success"]

    ts = data.get("tsCourses")
    if isinstance(ts, dict):
        compact_ts: dict[str, Any] = {}
        for direct_key in (
            "bigSortKinds",
            "tsCredits",
            "tsCourseMapWidthCategory",
            "courseCategory",
        ):
            if direct_key in ts:
                compact_ts[direct_key] = ts[direct_key]

        if isinstance(ts.get("crScores"), dict):
            compact_ts["crScores"] = {
                code: [entry[0] for entry in entries if isinstance(entry, list) and entry]
                for code, entries in ts["crScores"].items()
                if isinstance(entries, list)
            }

        if isinstance(ts.get("tsCategoryCourseMap"), dict):
            compact_ts["tsCategoryCourseMap"] = {
                cat: _pick(group, ("scope", "scores", "courses"), drop_empty=False)
                for cat, group in ts["tsCategoryCourseMap"].items()
            }

        if isinstance(ts.get("tsCourseMapNoCagegory"), dict):
            compact_ts["tsCourseMapNoCagegory"] = {
                kind: _pick_list(courses, PLAN_COURSE_KEYS)
                for kind, courses in ts["tsCourseMapNoCagegory"].items()
            }

        if isinstance(ts.get("categorySCGMap"), dict):
            compact_ts["categorySCGMap"] = {
                cat: _pick_list(courses, CATEGORY_SCG_COURSE_KEYS)
                for cat, courses in ts["categorySCGMap"].items()
            }

        out["tsCourses"] = compact_ts
    return out


def _filter_init_scc(data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "success" in data:
        out["success"] = data["success"]
    if data.get("errMsgs"):
        out["errMsgs"] = data["errMsgs"]
    if "sccs" in data:
        out["sccs"] = _pick_list(data["sccs"], SELECTABLE_CATEGORY_COURSE_KEYS)
    return out


ENDPOINT_FILTERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "/studentui/initstudinfo": _filter_init_stud_info,
    "/selectcourse/initSelCourses": _filter_init_sel_courses,
    "/selectcourse/initACC": _filter_init_acc,
    "/selectcourse/initTSCourses": _filter_init_ts_courses,
    "/selectcourse/initSCC": _filter_init_scc,
}


def filter_response_payload(url_path: str, payload: Any) -> Any:
    """Apply endpoint-specific field whitelisting to successful JSON responses."""
    if not isinstance(payload, dict):
        return payload
    # Preserve full payload when upstream reports a failure so error details aren't lost
    if payload.get("success") is False:
        return payload

    normalized_path = url_path.rstrip("/")
    for suffix, fn in ENDPOINT_FILTERS.items():
        if normalized_path.endswith(suffix):
            return fn(payload)
    return payload
