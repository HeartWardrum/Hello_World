"""Simple HTTP backend server with 4 POST endpoints for Postman testing."""

from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse


HOST = "127.0.0.1"
PORT = 8000

_USERS_LOCK = threading.Lock()
_USERS: List[Dict[str, Any]] = []
_NEXT_USER_ID = 1


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _error_response(
    status: HTTPStatus, code: str, message: str
) -> Tuple[HTTPStatus, Dict[str, Any]]:
    return status, {
        "success": False,
        "error": {
            "code": code,
            "message": message,
        },
        "timestamp": _utc_now_iso(),
    }


def _ok_response(
    data: Any, message: str = "ok", status: HTTPStatus = HTTPStatus.OK
) -> Tuple[HTTPStatus, Dict[str, Any]]:
    return status, {
        "success": True,
        "message": message,
        "data": data,
        "timestamp": _utc_now_iso(),
    }


def handle_login(payload: Dict[str, Any]) -> Tuple[HTTPStatus, Dict[str, Any]]:
    """POST /api/login: 模拟用户登录，校验账号密码并返回模拟 token。"""
    username = payload.get("username")
    password = payload.get("password")
    if not isinstance(username, str) or not username.strip():
        return _error_response(
            HTTPStatus.BAD_REQUEST, "INVALID_PARAMS", "username 不能为空"
        )
    if not isinstance(password, str) or not password:
        return _error_response(
            HTTPStatus.BAD_REQUEST, "INVALID_PARAMS", "password 不能为空"
        )

    return _ok_response(
        {
            "token": f"mock-token-{username.strip()}",
            "user": {
                "username": username.strip(),
                "role": "tester",
            },
        },
        message="登录成功",
    )


def handle_create_user(payload: Dict[str, Any]) -> Tuple[HTTPStatus, Dict[str, Any]]:
    """POST /api/users: 创建用户并保存到内存列表。"""
    global _NEXT_USER_ID

    name = payload.get("name")
    email = payload.get("email")
    role = payload.get("role", "member")

    if not isinstance(name, str) or not name.strip():
        return _error_response(
            HTTPStatus.BAD_REQUEST, "INVALID_PARAMS", "name 不能为空"
        )
    if not isinstance(email, str) or "@" not in email:
        return _error_response(
            HTTPStatus.BAD_REQUEST, "INVALID_PARAMS", "email 格式不正确"
        )
    if not isinstance(role, str) or not role.strip():
        return _error_response(
            HTTPStatus.BAD_REQUEST, "INVALID_PARAMS", "role 必须为非空字符串"
        )

    with _USERS_LOCK:
        user = {
            "id": _NEXT_USER_ID,
            "name": name.strip(),
            "email": email.strip(),
            "role": role.strip(),
            "created_at": _utc_now_iso(),
        }
        _NEXT_USER_ID += 1
        _USERS.append(user)

    return _ok_response(user, message="用户创建成功", status=HTTPStatus.CREATED)


def handle_echo(
    payload: Dict[str, Any], headers: Dict[str, str]
) -> Tuple[HTTPStatus, Dict[str, Any]]:
    """POST /api/echo: 原样返回请求 JSON 与部分请求头，方便 Postman 联调。"""
    return _ok_response(
        {
            "received_body": payload,
            "headers": {
                "content_type": headers.get("Content-Type"),
                "user_agent": headers.get("User-Agent"),
            },
        },
        message="echo",
    )


def handle_calculate(payload: Dict[str, Any]) -> Tuple[HTTPStatus, Dict[str, Any]]:
    """POST /api/calculate: 简单四则运算 (add, sub, mul, div)。"""
    a = payload.get("a")
    b = payload.get("b")
    op = payload.get("op")

    if isinstance(a, bool) or not isinstance(a, (int, float)):
        return _error_response(
            HTTPStatus.BAD_REQUEST, "INVALID_PARAMS", "a 必须为数字"
        )
    if isinstance(b, bool) or not isinstance(b, (int, float)):
        return _error_response(
            HTTPStatus.BAD_REQUEST, "INVALID_PARAMS", "b 必须为数字"
        )

    operations = {
        "add": lambda x, y: x + y,
        "sub": lambda x, y: x - y,
        "mul": lambda x, y: x * y,
        "div": lambda x, y: x / y,
    }
    if op not in operations:
        return _error_response(
            HTTPStatus.BAD_REQUEST,
            "INVALID_OP",
            "op 仅支持 add / sub / mul / div",
        )
    if op == "div" and b == 0:
        return _error_response(
            HTTPStatus.BAD_REQUEST, "DIVISION_BY_ZERO", "除数 b 不能为 0"
        )

    result = operations[op](a, b)
    return _ok_response({"a": a, "b": b, "op": op, "result": result})


class SimpleAPIHandler(BaseHTTPRequestHandler):
    """HTTP request handler exposing 4 JSON POST endpoints."""

    server_version = "SimplePostmanMock/1.0"

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/health":
            self._write_json(
                *_ok_response(
                    {
                        "status": "up",
                        "endpoints": [
                            "POST /api/login",
                            "POST /api/users",
                            "POST /api/echo",
                            "POST /api/calculate",
                        ],
                    }
                )
            )
            return
        self._write_json(
            *_error_response(HTTPStatus.NOT_FOUND, "NOT_FOUND", f"路径不存在: {path}")
        )

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        payload, parse_error = self._read_json_body()
        if parse_error is not None:
            self._write_json(*parse_error)
            return

        assert payload is not None
        if path == "/api/login":
            status, body = handle_login(payload)
        elif path == "/api/users":
            status, body = handle_create_user(payload)
        elif path == "/api/echo":
            status, body = handle_echo(payload, dict(self.headers.items()))
        elif path == "/api/calculate":
            status, body = handle_calculate(payload)
        else:
            status, body = _error_response(
                HTTPStatus.NOT_FOUND, "NOT_FOUND", f"接口不存在: POST {path}"
            )

        self._write_json(status, body)

    def _read_json_body(
        self,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Tuple[HTTPStatus, Dict[str, Any]]]]:
        content_length_raw = self.headers.get("Content-Length")
        if not content_length_raw:
            return {}, None

        try:
            content_length = int(content_length_raw)
        except ValueError:
            return None, _error_response(
                HTTPStatus.BAD_REQUEST, "INVALID_HEADER", "Content-Length 非法"
            )

        if content_length == 0:
            return {}, None

        raw_bytes = self.rfile.read(content_length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, _error_response(
                HTTPStatus.BAD_REQUEST, "INVALID_JSON", f"JSON 解析失败: {exc}"
            )

        if not isinstance(parsed, dict):
            return None, _error_response(
                HTTPStatus.BAD_REQUEST,
                "INVALID_JSON_TYPE",
                "请求体必须是 JSON 对象 ({...})",
            )

        return parsed, None

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

    def _write_json(self, status: HTTPStatus, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[{self.log_date_time_string()}] {self.address_string()} - {format % args}")


def run_server(host: str = HOST, port: int = PORT) -> None:
    server = ThreadingHTTPServer((host, port), SimpleAPIHandler)
    print(f"Server running at http://{host}:{port}")
    print("Available POST endpoints:")
    print(f"  POST http://{host}:{port}/api/login")
    print(f"  POST http://{host}:{port}/api/users")
    print(f"  POST http://{host}:{port}/api/echo")
    print(f"  POST http://{host}:{port}/api/calculate")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    run_server()
