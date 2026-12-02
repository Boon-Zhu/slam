from threading import Thread
from time import monotonic_ns
from urllib.request import ProxyHandler, build_opener

from dogzilla_operator.operator_cli import OperatorClient
from dogzilla_operator.server import create_server
from dogzilla_operator.session import OperatorSession
from dogzilla_operator.simulation import SimulatedProtection


def test_browser_and_cli_use_same_running_session():
    session = OperatorSession(
        SimulatedProtection(), monotonic_ns, 500, 500, 1, cli_max_duration_ms=1000
    )
    server = create_server(session, 0)
    worker = Thread(target=server.serve_forever)
    worker.start()
    url = f"http://127.0.0.1:{server.server_port}"
    try:
        browser = build_opener(ProxyHandler({}))
        with browser.open(url) as page:
            assert "控制权".encode() in page.read()
        gui, cli = OperatorClient(url), OperatorClient(url)
        gui.connect("browser")
        cli.connect()
        assert gui.call("claim")["ready"]
        assert cli.call("status")["owner"] == gui.call("status")["connection"]
        assert cli.call("stop")["stop"]["written"]
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def test_cli_timed_move_leaves_status_and_matched_stop(monkeypatch):
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "")
    session = OperatorSession(
        SimulatedProtection(), monotonic_ns, 200, 200, 1, cli_max_duration_ms=1000
    )
    server = create_server(session, 0)
    worker = Thread(target=server.serve_forever)
    worker.start()
    try:
        cli = OperatorClient(f"http://127.0.0.1:{server.server_port}")
        cli.connect()
        cli.call("claim")
        result = cli.timed_move("forward_low", "", 100)
        assert result["ok"] and result["stop"]["written"]
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def test_cli_deadline_includes_time_spent_waiting_for_challenge(monkeypatch):
    from dogzilla_operator import operator_cli
    from dogzilla_operator.link import NIL

    now = 0.0
    moving = []

    def advance(seconds):
        nonlocal now
        now += seconds

    def call(action, **data):
        if action == "challenge":
            advance(0.150)
            return {"ok": True, "challenge": "fresh"}
        if action == "input" and data["translation"]:
            moving.append(data["remaining_ms"])
            return {"ok": True, "operation_id": "move", "refresh_ms": 100}
        return {"ok": True, "operation_id": NIL}

    client = OperatorClient("http://localhost")
    monkeypatch.setattr(client, "call", call)
    monkeypatch.setattr(operator_cli, "monotonic", lambda: now)
    monkeypatch.setattr(operator_cli, "sleep", advance)
    assert not client.timed_move("forward_low", "", 100)["ok"]
    assert moving == []
    assert client.timed_move("forward_low", "", 200)["ok"]
    assert len(moving) == 1 and 0 < moving[0] <= 50
