"""Opt-in localhost server over the static dashboard, with eval editing.

Everything is static except ``/api``: ``GET /api/context`` issues a per-process
control token, and token-bearing requests list, create, edit and delete evals
(curated lists of taskgen tasks). Requests must come from a loopback Host and
same origin.
"""

from __future__ import annotations

import json
import logging
import secrets
import socket
from collections.abc import Callable, Mapping
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from ..storage import Layout
from ..taskgen.library import (
    LibraryError,
    TaskRef,
    add_tasks,
    create_eval,
    delete_eval,
    load_eval,
    remove_tasks,
    update_eval,
)
from .publish import BUILDS_DIRNAME, CURRENT_LINK, PUBLISHED_LINKS
from .redact import redact
from .taskgen import project_eval, project_evals

LOGGER = logging.getLogger(__name__)
_MAX_REQUEST_BYTES = 64 * 1024
_MAX_REFS = 500


class ControlError(ValueError):
    pass


def _strings(payload: Mapping[str, Any], key: str) -> list[str]:
    value = payload.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ControlError(f"{key} must be a list of strings")
    if len(value) > _MAX_REFS:
        raise ControlError(f"{key} accepts at most {_MAX_REFS} entries")
    return value


def _optional_string(payload: Mapping[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is not None and not isinstance(value, str):
        raise ControlError(f"{key} must be a string")
    return value


class EvalController:
    def __init__(self, layout: Layout, output_dir: Path) -> None:
        self.layout = layout
        self.output_dir = output_dir
        self.control_token = secrets.token_urlsafe(32)

    def context(self) -> dict[str, Any]:
        return {"schema_version": "retro-eval-controls-v1", "control_token": self.control_token}

    def evals(self) -> dict[str, Any]:
        return {"evals": project_evals(self.layout)}

    def create(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        name = _optional_string(payload, "name") or ""
        description = _optional_string(payload, "description") or ""
        refs = [TaskRef.parse(value) for value in _strings(payload, "add")]
        item = create_eval(self.layout, name, description=description, tasks=refs)
        return project_eval(self.layout, item)

    def update(self, eval_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        item = update_eval(
            self.layout, eval_id,
            name=_optional_string(payload, "name"),
            description=_optional_string(payload, "description"),
        )
        return project_eval(self.layout, item)

    def edit_tasks(self, eval_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        add = [TaskRef.parse(value) for value in _strings(payload, "add")]
        remove = [TaskRef.parse(value) for value in _strings(payload, "remove")]
        if not add and not remove:
            raise ControlError("pass add and/or remove task references")
        item = load_eval(self.layout, eval_id)
        if add:
            item, _ = add_tasks(self.layout, eval_id, add)
        if remove:
            item, _ = remove_tasks(self.layout, eval_id, remove)
        return project_eval(self.layout, item)

    def delete(self, eval_id: str) -> dict[str, Any]:
        delete_eval(self.layout, eval_id)
        return {"deleted": eval_id}


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, controller: EvalController, port: int = 8877) -> None:
        self.controller = controller
        super().__init__(("127.0.0.1", port), DashboardRequestHandler)


class DashboardRequestHandler(SimpleHTTPRequestHandler):
    server: DashboardServer

    def __init__(
        self, request: socket.socket, client_address: tuple[str, int], server: DashboardServer
    ) -> None:
        super().__init__(request, client_address, server, directory=str(server.controller.output_dir))

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("X-Frame-Options", "DENY")
        super().end_headers()

    def _origin(self) -> bool:
        port = self.server.server_address[1]
        host = self.headers.get("Host", "")
        if host not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self._response(403, {"error": "Local dashboard requests require a loopback Host"})
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin != f"http://{host}":
            self._response(403, {"error": "Cross-origin dashboard control requests are not allowed"})
            return False
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            self._response(403, {"error": "Cross-site dashboard requests are not allowed"})
            return False
        return True

    def _authorized(self) -> bool:
        token = self.headers.get("X-Retro-Control-Token", "")
        if not secrets.compare_digest(token, self.server.controller.control_token):
            self._response(403, {"error": "A current local dashboard control token is required"})
            return False
        return True

    def _response(self, status: int, data: Mapping[str, Any]) -> None:
        encoded = json.dumps(data, ensure_ascii=True, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _static_path(self) -> bool:
        decoded = unquote(urlsplit(self.path).path)
        if decoded in {"", "/"}:
            decoded = "/index.html"
        parts = Path(decoded.lstrip("/")).parts
        if "\x00" in decoded or "\\" in decoded or ".." in parts:
            self._response(400, {"error": "Invalid dashboard resource path"})
            return False
        if decoded not in {"", "/", "/index.html"} and (not parts or parts[0] not in {"assets", "data"}):
            self._response(404, {"error": "Dashboard resource not found"})
            return False
        root = self.server.controller.output_dir
        target = root / decoded.lstrip("/")
        try:
            target.resolve().relative_to(root.resolve())
        except (ValueError, OSError):
            self._response(403, {"error": "Dashboard resources must remain inside their generation"})
            return False
        current = root
        for index, part in enumerate(parts):
            current = current / part
            if current.is_symlink():
                published = (
                    index == 0 and part in PUBLISHED_LINKS
                    and current.readlink() == Path(CURRENT_LINK) / part
                )
                if published:
                    try:
                        (root / CURRENT_LINK).resolve().relative_to((root / BUILDS_DIRNAME).resolve())
                    except (ValueError, OSError):
                        published = False
                if not published:
                    self._response(403, {"error": "Only dashboard publication symlinks are served"})
                    return False
        if parts and not target.is_file():
            self._response(404, {"error": "Dashboard resource not found"})
            return False
        return True

    def do_HEAD(self) -> None:
        if self._origin() and self._static_path():
            super().do_HEAD()

    def do_GET(self) -> None:
        if not self._origin():
            return
        parsed = urlsplit(self.path)
        if not parsed.path.startswith("/api/"):
            if self._static_path():
                super().do_GET()
            return
        parts = unquote(parsed.path).strip("/").split("/")
        if parts == ["api", "context"]:
            self._dispatch(self.server.controller.context)
            return
        if not self._authorized():
            return
        if parts == ["api", "evals"]:
            self._dispatch(self.server.controller.evals)
        else:
            self._response(404, {"error": "Unknown local dashboard endpoint"})

    def do_POST(self) -> None:
        if not self._origin() or not self._authorized():
            return
        if self.headers.get_content_type() != "application/json" or self.headers.get("Transfer-Encoding"):
            self._response(400, {"error": "Dashboard controls require a bounded JSON request body"})
            return
        length = self.headers.get("Content-Length", "")
        if not length.isdecimal() or not 0 < int(length) <= _MAX_REQUEST_BYTES:
            self._response(413, {"error": "Dashboard request body must be between 1 byte and 64 KiB"})
            return
        self.connection.settimeout(15)
        try:
            payload = json.loads(self.rfile.read(int(length)))
        except (ValueError, OSError) as exc:
            self._response(400, {"error": f"Invalid dashboard JSON: {exc}"})
            return
        if not isinstance(payload, dict):
            self._response(400, {"error": "Dashboard request must be a JSON object"})
            return
        parsed = urlsplit(self.path)
        parts = unquote(parsed.path).strip("/").split("/")
        controller = self.server.controller
        if parsed.query:
            self._response(400, {"error": "Dashboard controls do not accept query parameters"})
        elif parts == ["api", "evals"]:
            self._dispatch(lambda: controller.create(payload), status=201)
        elif len(parts) == 3 and parts[:2] == ["api", "evals"]:
            self._dispatch(lambda: controller.update(parts[2], payload))
        elif len(parts) == 4 and parts[:2] == ["api", "evals"] and parts[3] == "tasks":
            self._dispatch(lambda: controller.edit_tasks(parts[2], payload))
        elif len(parts) == 4 and parts[:2] == ["api", "evals"] and parts[3] == "delete":
            self._dispatch(lambda: controller.delete(parts[2]))
        else:
            self._response(404, {"error": "Unknown local dashboard control endpoint"})

    def _dispatch(self, action: Callable[[], Mapping[str, Any]], *, status: int = 200) -> None:
        try:
            self._response(status, action())
        except (ControlError, LibraryError) as exc:
            self._response(400, {"error": redact(str(exc), 2000, multiline=True)})
        except OSError as exc:
            LOGGER.exception("Local dashboard operation failed")
            self._response(500, {"error": redact(str(exc), 2000, multiline=True)})


def serve_dashboard(layout: Layout, output_dir: Path, *, port: int = 8877) -> None:
    server = DashboardServer(EvalController(layout, output_dir), port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
