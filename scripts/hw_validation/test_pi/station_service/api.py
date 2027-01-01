# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 OpenFollow Project
# Copyright (C) 2026 Paul Hermann and Michel Honold
"""The server, for the local network only: JSON under ``/api/v1``, MCP under ``/mcp``, and the web interface."""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .access import Access, Caller, Locked, is_local
from .jobs import Refused
from .mcp import Protocol
from .redact import clean
from .service import NotFound, Service, Wrong, told
from .versions import MAIN
from .web import HEADERS, Request, Web

PORT = 8863
MAX_BODY = 64 * 1024
TIMEOUT_S = 30.0

Handler = Callable[..., dict[str, Any] | bytes]


def _routes(service: Service) -> list[tuple[str, re.Pattern[str], Handler]]:
    """Method, path and what answers it, called with the caller, the query, the body and the groups of the path."""
    return [
        ("GET", re.compile(r"/checks"), lambda _c, query, _b: service.checks(query.get("branch", MAIN))),
        ("GET", re.compile(r"/testbench"), lambda _c, _q, _b: service.testbench()),
        ("GET", re.compile(r"/runs"), lambda _c, _q, _b: service.runs()),
        ("POST", re.compile(r"/runs"), lambda caller, _q, body: service.start(caller, body)),
        ("GET", re.compile(r"/runs/(\d{1,9})"), lambda _c, _q, _b, number: service.run(int(number))),
        ("DELETE", re.compile(r"/runs/(\d{1,9})"), lambda caller, _q, _b, number: service.stop(caller, int(number))),
        (
            "POST",
            re.compile(r"/plugs/(station|camera)"),
            lambda caller, _q, body, plug: service.switch(caller, plug, body),
        ),
        ("POST", re.compile(r"/picos/([12])"), lambda caller, _q, body, n: service.use_device(caller, int(n), body)),
        ("GET", re.compile(r"/movements"), lambda _c, _q, _b: service.movements()),
        ("POST", re.compile(r"/picos/([12])/movement"), lambda caller, _q, body, n: service.play(caller, int(n), body)),
        ("DELETE", re.compile(r"/movement"), lambda caller, _q, _b: service.stop_movement(caller)),
        ("GET", re.compile(r"/video"), lambda _c, _q, _b: service.video()),
        ("POST", re.compile(r"/video"), lambda caller, _q, body: service.show_video(caller, body)),
        ("DELETE", re.compile(r"/video"), lambda caller, _q, _b: service.stop_video(caller)),
        ("POST", re.compile(r"/video/cut"), lambda caller, _q, _b: service.cut_video(caller)),
        ("POST", re.compile(r"/restart"), lambda caller, _q, body: service.restart(caller, body)),
        ("POST", re.compile(r"/restore"), lambda caller, _q, _b: service.restore(caller)),
        ("GET", re.compile(r"/reports"), lambda _c, _q, _b: service.reports()),
        ("GET", re.compile(r"/reports/([\d-]+)"), lambda _c, query, _b, name: service.report(name, query.get("than"))),
        (
            "GET",
            re.compile(r"/reports/([\d-]+)/([\w.-]+\.log)"),
            lambda _c, _q, _b, name, file: service.log(name, file),
        ),
        (
            "GET",
            re.compile(r"/reports/([\d-]+)/([\w.-]+\.png)"),
            lambda caller, _q, _b, name, file: service.picture(caller, name, file),
        ),
        (
            "POST",
            re.compile(r"/reports/([\d-]+)/pictures"),
            lambda caller, _q, body, name: service.allow_pictures(caller, name, body),
        ),
    ]


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], service: Service, access: Access, log: Callable[[str], None]) -> None:
        self.routes, self.access, self.log = _routes(service), access, log
        self.mcp, self.web = Protocol(service, log), Web(service, access, log)
        super().__init__(address, _Request)

    def handle_error(self, request: Any, client_address: Any) -> None:
        self.log("A request ended early.")


class _Request(BaseHTTPRequestHandler):
    server: Server
    server_version, sys_version = "station-service", ""
    timeout = TIMEOUT_S

    def log_message(self, *_args: Any) -> None:
        pass

    def _answer(self, status: int, content: dict[str, Any], **headers: str) -> None:
        self._send(status, clean(content), **headers)

    def _send(self, status: int, content: dict[str, Any] | None, **headers: str) -> None:
        body = b"" if content is None else json.dumps(content, ensure_ascii=False).encode()
        self._write(status, "application/json; charset=utf-8", body, **headers)

    def _write(self, status: int, kind: str, body: bytes, **headers: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in ({"Cache-Control": "no-store"} | headers).items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def _caller(self) -> Caller | None:
        """Who asks; ``None`` when the request has been refused."""
        address = self.client_address[0]
        origin = self.headers.get("Origin")
        if origin is not None and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host"):
            self._answer(403, {"error": "not from a page of another site"})
        else:
            try:
                caller = self.server.access.caller(self.headers.get("Authorization", ""), address)
            except Locked:
                self._answer(429, {"error": "too many wrong tries, wait a minute"}, Retry_After="60")
                return None
            if caller is None:
                self._answer(401, {"error": "a key or the PIN is needed"}, WWW_Authenticate="Bearer")
            return caller
        return None

    def _text(self) -> bytes:
        length = self.headers.get("Content-Length", "0")
        if not length.isdecimal() or int(length) > MAX_BODY:
            raise Wrong("the body is too long")
        return self.rfile.read(int(length))

    def _json(self) -> Any:
        text = self._text()
        if not text.strip():
            return {}
        try:
            return json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise Wrong("the body is not JSON") from exc

    def _body(self) -> dict[str, Any]:
        body = self._json()
        if not isinstance(body, dict):
            raise Wrong("the body is not a JSON object")
        return body

    def _serve(self) -> None:
        url = urllib.parse.urlsplit(self.path)
        if not is_local(self.client_address[0]):
            self._answer(403, {"error": "only from the local network"})
            return
        if url.path != "/mcp" and not url.path.startswith("/api/"):
            self._web(url)
            return
        if (caller := self._caller()) is None:
            return
        if url.path == "/mcp":
            self._mcp(caller)
            return
        path = url.path.removeprefix("/api/v1")
        found = [
            (method, handler, match) for method, form, handler in self.server.routes if (match := form.fullmatch(path))
        ]
        if path == url.path or not found:
            self._answer(404, {"error": "no such address"})
            return
        fitting = [(handler, match) for method, handler, match in found if method == self.command]
        if not fitting:
            self._answer(405, {"error": "not with this method"}, Allow=", ".join(method for method, _, _ in found))
            return
        ((handler, match),) = fitting
        try:
            body = self._body()
            answer = handler(caller, dict(urllib.parse.parse_qsl(url.query)), body, *match.groups())
        except NotFound as exc:
            self._answer(404, {"error": str(exc)})
        except Wrong as exc:
            self._answer(400, {"error": str(exc)})
        except Refused as exc:
            self._answer(409, {"error": str(exc)})
        except Exception as exc:  # the caller has to hear of it, and the service goes on
            self.server.log(f"{self.command} {url.path} failed: {type(exc).__name__}: {exc}")
            self._answer(500, {"error": "the service failed, its log says why"})
        else:
            if isinstance(answer, bytes):
                self.server.log(f"{caller.name}: saw {path}")
                self._write(200, "image/png", answer)
                return
            if self.command != "GET":
                self.server.log(f"{caller.name}: {self.command} {path}, {told(answer)}")
            self._answer(202 if self.command == "POST" and "id" in answer else 200, answer)

    def _web(self, url: urllib.parse.SplitResult) -> None:
        path = url.path
        try:
            form = urllib.parse.parse_qs(
                self._text().decode() if self.command == "POST" else url.query, keep_blank_values=True
            )
            answer = self.server.web.answer(Request(self.command, path, form, self.headers, self.client_address[0]))
        except (Wrong, UnicodeDecodeError) as exc:
            self._write(400, "text/plain; charset=utf-8", str(exc).encode())
        except Exception as exc:
            self.server.log(f"{self.command} {path} failed: {type(exc).__name__}: {exc}")
            self._write(500, "text/plain; charset=utf-8", b"The service failed, its log says why.")
        else:
            self._write(answer.status, f"{answer.kind}; charset=utf-8", answer.body, **HEADERS | dict(answer.headers))

    def _mcp(self, caller: Caller) -> None:
        if self.command != "POST":
            self._answer(405, {"error": "not with this method"}, Allow="POST")
            return
        try:
            status, content = self.server.mcp.answer(caller, self.headers, self._json())
        except Wrong as exc:
            status, content = 400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
        except Exception as exc:
            self.server.log(f"{self.command} /mcp failed: {type(exc).__name__}: {exc}")
            error = {"code": -32603, "message": "the service failed, its log says why"}
            status, content = 500, {"jsonrpc": "2.0", "id": None, "error": error}
        self._send(status, content)

    do_GET = do_POST = do_DELETE = _serve
