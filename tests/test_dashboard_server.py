"""Local eval editing is explicit, loopback-only and same-origin."""

from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path

import pytest

from retro.dashboard.publish import build_dashboard
from retro.dashboard.server import DashboardServer, EvalController
from retro.storage import Layout
from retro.taskgen.library import list_evals, load_eval
from tests.taskgen_helpers import make_run

REF = "oneshot-demo/oneshot-abc"


@pytest.fixture
def live_server(tmp_path: Path):
    layout = Layout(tmp_path / "archive")
    layout.ensure()
    make_run(layout)
    output = tmp_path / "dashboard"
    build_dashboard(layout, output, publish=True)
    controller = EvalController(layout, output)
    server = DashboardServer(controller, 0)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield layout, controller, server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def request(server, path, *, method="GET", payload=None, headers=None, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=30)
    try:
        outgoing = dict(headers or {})
        if payload is not None:
            body = json.dumps(payload)
            outgoing.setdefault("Content-Type", "application/json")
        connection.request(method, path, body=body, headers=outgoing)
        response = connection.getresponse()
        raw = response.read()
        is_json = response.getheader("Content-Type", "").startswith("application/json")
        return response.status, json.loads(raw) if is_json else raw, dict(response.getheaders())
    finally:
        connection.close()


def auth(controller):
    return {"X-Retro-Control-Token": controller.control_token}


def test_context_issues_token_and_static_dashboard_has_tasks_and_evals(live_server):
    _layout, controller, server = live_server
    status, data, headers = request(server, "/api/context")
    assert status == 200 and data["control_token"] == controller.control_token
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "Access-Control-Allow-Origin" not in headers
    status, html, _ = request(server, "/index.html")
    assert status == 200 and b">Tasks<" in html and b">Evals<" in html
    assert b"Experiments" not in html


def test_create_edit_and_delete_an_eval_over_http(live_server):
    layout, controller, server = live_server
    status, created, _ = request(
        server, "/api/evals", method="POST", headers=auth(controller),
        payload={"name": "Dashboard fixes", "description": "first pass", "add": [REF]},
    )
    assert status == 201
    assert created["id"] == "dashboard-fixes"
    assert [task["ref"] for task in created["tasks"]] == [REF]
    assert created["tasks"][0]["title"] == "Fix it"

    status, listed, _ = request(server, "/api/evals", headers=auth(controller))
    assert status == 200 and [item["id"] for item in listed["evals"]] == ["dashboard-fixes"]

    status, renamed, _ = request(
        server, "/api/evals/dashboard-fixes", method="POST", headers=auth(controller),
        payload={"name": "Renamed"},
    )
    assert status == 200 and renamed["name"] == "Renamed"

    status, edited, _ = request(
        server, "/api/evals/dashboard-fixes/tasks", method="POST", headers=auth(controller),
        payload={"remove": [REF]},
    )
    assert status == 200 and edited["tasks"] == []
    assert load_eval(layout, "dashboard-fixes").tasks == []

    status, _, _ = request(
        server, "/api/evals/dashboard-fixes/delete", method="POST", headers=auth(controller), payload={}
    )
    assert status == 200 and list_evals(layout) == []


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"X-Retro-Control-Token": "wrong-token"},
        {"Origin": "https://untrusted.example"},
        {"Host": "untrusted.example"},
        {"Sec-Fetch-Site": "cross-site"},
    ],
)
def test_foreign_origins_and_missing_tokens_cannot_edit(live_server, headers):
    layout, controller, server = live_server
    sent = auth(controller) if headers else {}
    sent.update(headers)
    status, data, _ = request(server, "/api/evals", method="POST", payload={"name": "x"}, headers=sent)
    assert status == 403 and data["error"]
    assert request(server, "/api/evals", headers=sent)[0] == 403
    assert list_evals(layout) == []


def test_invalid_references_and_unbounded_requests_are_rejected(live_server):
    layout, controller, server = live_server
    headers = auth(controller)
    bad_ref = {"name": "x", "add": ["oneshot-demo/nope"]}
    status, data, _ = request(server, "/api/evals", method="POST", headers=headers, payload=bad_ref)
    assert status == 400 and "no task" in data["error"]
    not_list = {"name": "x", "add": "y"}
    status, data, _ = request(server, "/api/evals", method="POST", headers=headers, payload=not_list)
    assert status == 400
    status, _, _ = request(
        server, "/api/evals/missing/tasks", method="POST", headers=headers, payload={"add": [REF]}
    )
    assert status == 400
    big = {"name": "x" * (70 * 1024)}
    assert request(server, "/api/evals", method="POST", headers=headers, payload=big)[0] == 413
    plain = {**headers, "Content-Type": "text/plain"}
    assert request(server, "/api/evals", method="POST", headers=plain, body="{}")[0] == 400
    assert list_evals(layout) == []


@pytest.mark.parametrize("path", ["/../outside", "/assets/../../outside", "/data/", "/raw/private.json"])
def test_server_never_serves_archive_or_external_directory_content(live_server, path):
    _layout, _controller, server = live_server
    assert request(server, path)[0] in (400, 403, 404)
