"""WayStation HTTP(S) server: monitoring, workflows, and the web console."""

from __future__ import annotations

import json
import logging
import ssl
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..core.security import AccessDenied, SecurityError
from ..core.signing import CONNECTION_BACKLOG, LOOPBACK_HOSTS
from ..peripherals.fiscal_manager import FiscalManager
from ..peripherals.hal import PeripheralError
from .payments import PaymentHeld
from .services import RegisterServices
from .waystation_state import WayStationState
from .web_api import LoginThrottled, Request, WebApi

logger = logging.getLogger("meridian_pos.waystation")

MAX_BODY_BYTES = 256 * 1024
CONNECTION_TIMEOUT_SEC = 15
LOGIN_PATH = "/api/login"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json; charset=utf-8"),
}
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; manifest-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class _BodyTooLarge(Exception):
    pass


class _UnknownRoute(Exception):
    pass


class _Handler(BaseHTTPRequestHandler):
    server: "_WebServer"
    timeout = CONNECTION_TIMEOUT_SEC
    server_version = "MeridianPOS"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self._respond("GET")

    def do_POST(self) -> None:
        self._respond("POST")

    def _respond(self, method: str) -> None:
        url = urlsplit(self.path)
        if method == "GET" and url.path in STATIC_FILES:
            name, content_type = STATIC_FILES[url.path]
            body = resources.files("meridian_pos.web").joinpath(name).read_bytes()
            self._send(HTTPStatus.OK, content_type, body)
            return
        try:
            code, payload = HTTPStatus.OK, self._dispatch(method, url.path, url.query)
        except _BodyTooLarge:
            code, payload = HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "The request is too large."}
        except LoginThrottled as exc:
            code, payload = HTTPStatus.TOO_MANY_REQUESTS, {"error": str(exc)}
        except AccessDenied as exc:
            code, payload = HTTPStatus.FORBIDDEN, {"error": str(exc)}
        except SecurityError as exc:
            code, payload = HTTPStatus.UNAUTHORIZED, {"error": str(exc)}
        except ValueError as exc:
            code, payload = HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        except (PeripheralError, RuntimeError) as exc:
            # payment_held: the customer has paid, so the browser must repeat exactly the same request.
            code, payload = HTTPStatus.CONFLICT, {"error": str(exc), "payment_held": isinstance(exc, PaymentHeld)}
        except _UnknownRoute:
            code, payload = HTTPStatus.NOT_FOUND, {"error": "Not found"}
        except Exception:
            logger.exception("Request failed: %s %s", method, url.path)
            code, payload = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Internal error. See the log."}
        self._send(code, "application/json", json.dumps(payload).encode("utf-8"))

    def _dispatch(self, method: str, path: str, query: str) -> dict[str, Any]:
        api, state = self.server.api, self.server.state
        # Read the body before any refusal. Closing with unread data can reset the connection,
        # and the client would see a lost connection instead of the answer.
        raw = self._read_body() if method == "POST" else b""
        if (method, path) == ("GET", "/health"):
            return {"status": "ok", "business_date": state.business_date}
        if (method, path) == ("POST", LOGIN_PATH):
            return api.login(self.client_address[0], self._parse_json(raw))
        if not path.startswith("/api/"):
            raise _UnknownRoute(path)
        token = api.token_from_header(self.headers.get("Authorization", ""))
        if (method, path) not in api.routes:
            raise _UnknownRoute(path)
        roles, handler = api.routes[method, path]
        state.services.auth.verify_token(token, required_roles=roles)
        body = self._parse_json(raw)
        parameters = {name: values[-1] for name, values in parse_qs(query).items()}
        return handler(Request(self.client_address[0], token, parameters, body))

    def _read_body(self) -> bytes:
        length = self.headers.get("Content-Length", "0")
        if not length.isdecimal():
            raise ValueError("Content-Length is not valid.")
        if int(length) > MAX_BODY_BYTES:
            raise _BodyTooLarge
        return self.rfile.read(int(length))

    @staticmethod
    def _parse_json(raw: bytes) -> dict[str, Any]:
        try:
            body = json.loads(raw or b"{}")
        except ValueError as exc:
            raise ValueError("The request is not valid JSON.") from exc
        if not isinstance(body, dict):
            raise ValueError("The request must be a JSON object.")
        return body

    def _send(self, code: int, content_type: str, body: bytes) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)


class _WebServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = CONNECTION_BACKLOG

    def __init__(self, address: tuple[str, int], state: WayStationState, tls: ssl.SSLContext | None) -> None:
        super().__init__(address, _Handler)
        self.state = state
        self.api = WebApi(state)
        self.tls = tls

    def finish_request(self, request: Any, client_address: Any) -> None:
        # Runs in the connection's own thread, so a slow TLS handshake cannot block other clients.
        if self.tls is None:
            super().finish_request(request, client_address)
            return
        request.settimeout(CONNECTION_TIMEOUT_SEC)
        with self.tls.wrap_socket(request, server_side=True) as secure:
            super().finish_request(secure, client_address)

    def handle_error(self, request: Any, client_address: Any) -> None:
        logger.warning("Connection from %s failed: %s", client_address[0], sys.exc_info()[1])


class WayStationServer:
    """Threaded server for one terminal. Every /api/ route except the login needs a bearer token."""

    def __init__(
        self,
        services: RegisterServices,
        fiscal: FiscalManager,
        host: str = "127.0.0.1",
        port: int = 0,
        tls: ssl.SSLContext | None = None,
    ) -> None:
        if host not in LOOPBACK_HOSTS and tls is None:
            raise SecurityError(f"Refusing non-loopback bind '{host}': TLS is required.")
        self.state = WayStationState(services, fiscal)
        self._server = _WebServer((host, port), self.state, tls)
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    def api_routes(self) -> list[tuple[str, str]]:
        """Return the method and path of every API route."""
        return [("POST", LOGIN_PATH), *self._server.api.routes]

    def start(self) -> None:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
