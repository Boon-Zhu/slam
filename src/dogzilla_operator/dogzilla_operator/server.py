import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files

from .session import OperatorSession


def create_server(session: OperatorSession, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def _reply(self, status: int, data: bytes, mime: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            try:
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError):
                # Browsers cancel in-flight status requests on tab close.
                self.close_connection = True

        def _local(self) -> bool:
            port = (
                self.server.server_port
                if isinstance(self.server, ThreadingHTTPServer)
                else 0
            )
            host = self.headers.get("Host", "")
            allowed = {f"localhost:{port}", f"127.0.0.1:{port}"}
            if port == 80:
                allowed.update(("localhost", "127.0.0.1"))
            return (
                host in allowed
                and self.headers.get("Origin", "http://" + host) == "http://" + host
            )

        def do_GET(self) -> None:
            if not self._local() or self.path not in ("/", "/operator.js"):
                self.send_error(404)
                return
            name, mime = (
                ("operator.html", "text/html")
                if self.path == "/"
                else ("operator.js", "text/javascript")
            )
            self._reply(
                200,
                files("dogzilla_operator").joinpath(name).read_bytes(),
                mime + "; charset=utf-8",
            )

        def do_POST(self) -> None:
            if (
                not self._local()
                or self.headers.get_content_type() != "application/json"
            ):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384 or not self.path.startswith("/api/"):
                    raise ValueError
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise TypeError
                authorization = self.headers.get("Authorization", "")
                token = (
                    authorization.removeprefix("Bearer ")
                    if authorization.startswith("Bearer ")
                    else ""
                )
                response = session.call(self.path.removeprefix("/api/"), token, data)
                self._reply(
                    200,
                    json.dumps(response, allow_nan=False).encode(),
                    "application/json",
                )
            except (TypeError, ValueError, RecursionError):
                self._reply(
                    400,
                    b'{"ok":false,"reason":"INVALID_JSON_REQUEST"}',
                    "application/json",
                )

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)
