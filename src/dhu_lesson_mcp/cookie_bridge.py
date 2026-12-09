"""Thread-safe DHU Cookie store and local HTTP receiver for the Chrome extension."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_COOKIE_NAME = "JSESSIONID"
DEFAULT_COOKIE_SERVER_HOST = "127.0.0.1"
DEFAULT_COOKIE_SERVER_PORT = 18765
DEFAULT_COOKIE_CACHE_PATH = Path.home() / ".dhu-lesson-mcp" / "cookie.json"


def parse_session_cookies(
    raw_jsession: str,
    cookie_name: str = DEFAULT_COOKIE_NAME,
) -> dict[str, str]:
    """Parse a raw Cookie value or full Cookie header string into a dict.

    Supports both:
    - Raw session value: `ABCDEF123456` -> `{cookie_name: "ABCDEF123456"}`
    - Full cookie string: `JSESSIONID=ABCDEF123456; newjwgl=newjwgl_03`
      -> `{"JSESSIONID": "ABCDEF123456", "newjwgl": "newjwgl_03"}`
    """
    value = raw_jsession.strip()
    if not value:
        raise ValueError("Cookie 内容为空，请提供有效的教务系统会话值。")

    if "=" in value:
        cookies: dict[str, str] = {}
        for part in value.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            k, v = part.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                cookies[k] = v
        if cookies:
            return cookies

    return {cookie_name: value}


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class CookieStore:
    """Thread-safe runtime Cookie store with optional local file persistence."""

    def __init__(
        self,
        *,
        initial_cookies: dict[str, str] | None = None,
        initial_source: str | None = None,
        cookie_name: str = DEFAULT_COOKIE_NAME,
        cache_path: Path | None = DEFAULT_COOKIE_CACHE_PATH,
    ) -> None:
        self._lock = threading.RLock()
        self._cookie_name = cookie_name
        self._cache_path = cache_path
        self._cache_mtime: float | None = None
        self._cookies: dict[str, str] = {}
        self._source: str | None = None
        self._updated_at: str | None = None
        self._expired: bool = False

        if initial_cookies:
            self._cookies = dict(initial_cookies)
            self._source = initial_source or "env"
            self._updated_at = _now_iso()
            if self._cache_path is not None and self._cache_path.is_file():
                try:
                    self._cache_mtime = self._cache_path.stat().st_mtime
                except OSError:
                    pass
        else:
            self._load_from_cache_locked()

    def _load_from_cache_locked(self) -> None:
        if self._cache_path is None or not self._cache_path.is_file():
            return
        try:
            stat = self._cache_path.stat()
            if self._cache_mtime is not None and stat.st_mtime <= self._cache_mtime:
                return
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            cookies = data.get("cookies")
            if isinstance(cookies, dict) and cookies:
                self._cookies = {
                    str(k): str(v) for k, v in cookies.items() if str(k).strip() and str(v).strip()
                }
                self._source = str(data.get("source") or "cache-file")
                self._updated_at = data.get("updated_at")
                self._expired = bool(data.get("expired", False))
                self._cache_mtime = stat.st_mtime
        except Exception as exc:
            logger.debug("Failed to load cached cookies from %s: %s", self._cache_path, exc)

    def _save_to_cache_locked(self) -> None:
        if self._cache_path is None:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "cookies": self._cookies,
                "source": self._source,
                "updated_at": self._updated_at,
                "expired": self._expired,
            }
            self._cache_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self._cache_mtime = self._cache_path.stat().st_mtime
        except Exception as exc:
            logger.warning("Failed to persist cookies to %s: %s", self._cache_path, exc)

    def get_cookies(self) -> dict[str, str]:
        """Return active cookies, reloading from cache if updated by another process."""
        with self._lock:
            self._load_from_cache_locked()
            if self._expired or not self._cookies:
                return {}
            return dict(self._cookies)

    def update(self, cookies: dict[str, str], *, source: str = "chrome-extension") -> None:
        cleaned = {
            str(k).strip(): str(v).strip()
            for k, v in cookies.items()
            if str(k).strip() and str(v).strip()
        }
        if not cleaned:
            raise ValueError("未提供有效的 Cookie 键值对。")
        with self._lock:
            self._cookies = cleaned
            self._source = source
            self._updated_at = _now_iso()
            self._expired = False
            self._save_to_cache_locked()

    def mark_expired(self) -> None:
        with self._lock:
            self._expired = True
            self._save_to_cache_locked()

    def clear(self) -> None:
        with self._lock:
            self._cookies = {}
            self._source = None
            self._updated_at = None
            self._expired = False
            if self._cache_path is not None and self._cache_path.exists():
                try:
                    self._cache_path.unlink()
                except OSError:
                    pass
                self._cache_mtime = None

    def status(self, *, receiver_url: str | None = None) -> dict[str, Any]:
        """Return non-sensitive Cookie readiness status for MCP Resource / health endpoint."""
        with self._lock:
            self._load_from_cache_locked()
            cookie_names = sorted(self._cookies.keys())
            has_jsessionid = self._cookie_name in self._cookies
            has_node_cookie = "newjwgl" in self._cookies

            if not self._cookies:
                ready = False
                state = "missing"
                message = (
                    "Cookie 未就绪。请引导用户在 Chrome 浏览器登录 "
                    "https://jwgl.dhu.edu.cn/dhu/ 后，使用 DHU Lesson MCP 浏览器扩展同步 Cookie"
                    "（或刷新教务页面触发自动同步）。"
                )
            elif self._expired:
                ready = False
                state = "expired"
                message = (
                    "当前 Cookie 已过期（教务系统要求重新登录）。"
                    "请引导用户在 Chrome 重新登录 https://jwgl.dhu.edu.cn/dhu/ 以自动同步新 Cookie。"
                )
            elif not has_jsessionid:
                ready = False
                state = "incomplete"
                message = (
                    f"已同步部分 Cookie（{', '.join(cookie_names)}），但缺少核心会话 Cookie "
                    f"{self._cookie_name}。请确认用户已完成教务系统登录并重新同步。"
                )
            else:
                ready = True
                state = "ready"
                if has_node_cookie:
                    message = (
                        f"Cookie 已就绪（来源：{self._source}，包含 {self._cookie_name} 与节点标识 newjwgl），"
                        "可正常调用选课与查询工具。"
                    )
                else:
                    message = (
                        f"Cookie 已就绪（来源：{self._source}，包含 {self._cookie_name}；"
                        "未检测到 newjwgl 节点 Cookie，如偶发认证失败建议从浏览器重新同步完整 Cookie）。"
                    )

            result: dict[str, Any] = {
                "ready": ready,
                "status": state,
                "source": self._source,
                "has_jsessionid": has_jsessionid,
                "has_node_cookie": has_node_cookie,
                "cookie_names": cookie_names,
                "updated_at": self._updated_at,
                "message": message,
            }
            if receiver_url is not None:
                result["receiver_url"] = receiver_url
            return result


def _is_allowed_origin(origin: str | None) -> bool:
    """Allow browser extensions and non-browser local clients; block arbitrary web pages."""
    if not origin:
        return True
    return origin.startswith(("chrome-extension://", "moz-extension://"))


class CookieReceiverServer:
    """Lightweight localhost HTTP receiver for Chrome extension Cookie pushes."""

    def __init__(
        self,
        store: CookieStore,
        *,
        host: str = DEFAULT_COOKIE_SERVER_HOST,
        port: int = DEFAULT_COOKIE_SERVER_PORT,
        cookie_name: str = DEFAULT_COOKIE_NAME,
        sync_token: str | None = None,
    ) -> None:
        self._store = store
        self._host = host
        self._requested_port = port
        self._cookie_name = cookie_name
        self._sync_token = (sync_token or "").strip() or None
        self._httpd: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_address[1])
        return self._requested_port

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}"

    @property
    def cookie_url(self) -> str:
        return f"{self.base_url}/cookie"

    @property
    def running(self) -> bool:
        return self._httpd is not None and self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        """Start the background HTTP receiver on localhost. Returns True if bound."""
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                logger.debug("CookieReceiver: " + format, *args)

            def _send_json(
                self,
                status: HTTPStatus,
                payload: dict[str, Any],
                origin: str | None = None,
            ) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                if origin and _is_allowed_origin(origin):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _check_access(self) -> tuple[bool, str | None]:
                origin = self.headers.get("Origin")
                if not _is_allowed_origin(origin):
                    self._send_json(
                        HTTPStatus.FORBIDDEN,
                        {"ok": False, "error": "Origin not allowed"},
                    )
                    return False, origin
                if receiver._sync_token:
                    provided = self.headers.get("X-DHU-Token", "").strip()
                    if provided != receiver._sync_token:
                        self._send_json(
                            HTTPStatus.UNAUTHORIZED,
                            {"ok": False, "error": "Invalid or missing X-DHU-Token"},
                            origin=origin,
                        )
                        return False, origin
                return True, origin

            def do_OPTIONS(self) -> None:  # noqa: N802
                origin = self.headers.get("Origin")
                if not _is_allowed_origin(origin):
                    self.send_response(HTTPStatus.FORBIDDEN)
                    self.end_headers()
                    return
                self.send_response(HTTPStatus.NO_CONTENT)
                if origin:
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, X-DHU-Token")
                self.send_header("Access-Control-Max-Age", "600")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                ok, origin = self._check_access()
                if not ok:
                    return
                if self.path.rstrip("/") in {"", "/health", "/cookie", "/cookie/status"}:
                    status_data = receiver._store.status(receiver_url=receiver.cookie_url)
                    self._send_json(
                        HTTPStatus.OK,
                        {"ok": True, **status_data},
                        origin=origin,
                    )
                    return
                self._send_json(
                    HTTPStatus.NOT_FOUND,
                    {"ok": False, "error": "Not found"},
                    origin=origin,
                )

            def do_POST(self) -> None:  # noqa: N802
                ok, origin = self._check_access()
                if not ok:
                    return
                if self.path.rstrip("/") != "/cookie":
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "Not found"},
                        origin=origin,
                    )
                    return

                content_length = int(self.headers.get("Content-Length", "0") or "0")
                if content_length > 64 * 1024:
                    self._send_json(
                        HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                        {"ok": False, "error": "Payload too large"},
                        origin=origin,
                    )
                    return

                raw_body = self.rfile.read(content_length) if content_length > 0 else b""
                try:
                    cookies = self._extract_cookies(raw_body)
                    receiver._store.update(cookies, source="chrome-extension")
                except ValueError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"ok": False, "error": str(exc)},
                        origin=origin,
                    )
                    return

                status_data = receiver._store.status(receiver_url=receiver.cookie_url)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, **status_data},
                    origin=origin,
                )

            def do_DELETE(self) -> None:  # noqa: N802
                ok, origin = self._check_access()
                if not ok:
                    return
                if self.path.rstrip("/") != "/cookie":
                    self._send_json(
                        HTTPStatus.NOT_FOUND,
                        {"ok": False, "error": "Not found"},
                        origin=origin,
                    )
                    return
                receiver._store.clear()
                status_data = receiver._store.status(receiver_url=receiver.cookie_url)
                self._send_json(
                    HTTPStatus.OK,
                    {"ok": True, **status_data},
                    origin=origin,
                )

            def _extract_cookies(self, raw_body: bytes) -> dict[str, str]:
                if raw_body:
                    try:
                        payload = json.loads(raw_body.decode("utf-8"))
                    except json.JSONDecodeError as exc:
                        raise ValueError(f"请求体不是有效的 JSON：{exc}") from exc
                    if not isinstance(payload, dict):
                        raise ValueError("JSON 请求体必须是对象。")
                    if isinstance(payload.get("cookies"), dict):
                        return {
                            str(k): str(v)
                            for k, v in payload["cookies"].items()
                            if str(k).strip() and str(v).strip()
                        }
                    if isinstance(payload.get("cookie"), str):
                        return parse_session_cookies(
                            payload["cookie"], cookie_name=receiver._cookie_name
                        )

                cookie_header = self.headers.get("Cookie", "")
                if cookie_header.strip():
                    return parse_session_cookies(
                        cookie_header, cookie_name=receiver._cookie_name
                    )

                raise ValueError(
                    "请求中未包含 Cookie，请提供 JSON 字段 `cookies` / `cookie` 或 `Cookie` 请求头。"
                )

        try:
            self._httpd = ThreadingHTTPServer((self._host, self._requested_port), Handler)
        except OSError as exc:
            logger.warning(
                "Cookie receiver could not bind %s:%s (%s). "
                "Another MCP instance may already own this port; falling back to shared cookie cache.",
                self._host,
                self._requested_port,
                exc,
            )
            self._httpd = None
            return False

        self._httpd.daemon_threads = True
        self._thread = threading.Thread(
            target=self._httpd.serve_forever,
            name="dhu-cookie-receiver",
            daemon=True,
        )
        self._thread.start()
        return True

    def stop(self) -> None:
        if self._httpd is not None:
            self._httpd.shutdown()
            self._httpd.server_close()
            self._httpd = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
