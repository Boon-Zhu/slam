import json
from threading import Thread
from time import monotonic, monotonic_ns

from dogzilla_operator.link import new_id
from dogzilla_operator.mapping import MappingFlow
from dogzilla_operator.operator_cli import OperatorClient
from dogzilla_operator.server import create_server
from dogzilla_operator.session import OperatorSession
from dogzilla_operator.simulation import SimulatedProtection


class MappingPeer:
    """External B contract fixture; no internal D collaborators mocked."""

    def __init__(self):
        self.snapshot = {
            "protocol_version": 1,
            "instance_id": new_id(),
            "status_revision": 1,
            "recovery_state": "ready",
            "active_round": None,
            "task": None,
            "current": None,
            "files": [],
            "request": None,
        }
        self.requests = {}
        self.available = True

    def read(self):
        return self.snapshot.copy() if self.available else None

    def send(self, operation, payload):
        round_id = payload["round_id"]
        self.snapshot["status_revision"] += 1
        if operation == "start_round":
            self.snapshot["active_round"] = dict(
                round_id=round_id,
                phase="starting",
                reason_code=None,
                **payload["parameters"],
            )
        elif operation == "abandon_round":
            self.snapshot["active_round"] = None
        self.requests[payload["request_id"]] = {
            "request_id": payload["request_id"],
            "operation": operation,
            "round_id": round_id,
            "disposition": "accepted",
            "reason_code": None,
        }
        return True

    def query(self, request_id):
        return dict(self.snapshot, request=self.requests.get(request_id))


def test_public_mapping_start_and_fault_confirmation(tmp_path):
    capture = tmp_path / "capture"
    capture.mkdir()
    directory = capture / "round-1"
    directory.mkdir()
    (directory / "round.json").write_text(
        json.dumps(
            {
                "round_id": "round-1",
                "mode": "formal_observer",
                "state": "recording_requested",
                "pid": 123,
            }
        )
    )
    (directory / "bag").mkdir()
    (directory / "recording_config.json").write_text(
        json.dumps({"formal_observer": True})
    )
    (directory / "recorder_health.json").write_text(
        json.dumps(
            {
                "pid": 123,
                "closed": False,
                "fatal": "",
                "updated_mono": monotonic(),
                "sources": {"/scan": {"count": 10, "ready": True}},
            }
        )
    )
    peer = MappingPeer()
    flow = MappingFlow(peer, tmp_path / "mapping.db", capture)
    session = OperatorSession(
        SimulatedProtection(),
        monotonic_ns,
        500,
        500,
        1,
        cli_max_duration_ms=1000,
        mapping=flow,
    )
    server = create_server(session, 0)
    worker = Thread(target=server.serve_forever)
    worker.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        gui, cli = OperatorClient(url), OperatorClient(url)
        gui.connect("browser")
        cli.connect()
        gui.call("claim")
        assert not cli.call("mapping_start", capture_round="round-1")["ok"]
        assert not gui.call("mapping_start", capture_round="missing")["ok"]
        result = gui.call("mapping_start", capture_round="round-1")
        assert result["ok"]
        assert (
            cli.call("status")["mapping"]["snapshot"]["active_round"]["phase"]
            == "starting"
        )
        peer.snapshot["active_round"]["phase"] = "mapping"
        peer.snapshot["status_revision"] += 1
        assert (
            cli.call("status")["mapping"]["snapshot"]["active_round"]["phase"]
            == "mapping"
        )
        result = gui.call("mapping_quality_fault", reason="ghosting")
        assert result["stop"]["written"]
        fault = result["mapping"]["faults"][0]
        assert not cli.call("status")["ready"]
        assert not gui.call("mapping_start", capture_round="round-1")["ok"]
        health_path = directory / "recorder_health.json"
        health = json.loads(health_path.read_text())
        health["updated_mono"] = monotonic() - 10
        health_path.write_text(json.dumps(health))
        observed = cli.call("status")
        capture_fault = next(
            f for f in observed["mapping"]["faults"] if f["source"] == "capture"
        )
        assert observed["stop"]["written"]
        peer.snapshot["active_round"].update(phase="faulted", reason_code="SCAN_STALE")
        peer.snapshot["status_revision"] += 1
        observed = cli.call("status")
        runtime = next(
            f for f in observed["mapping"]["faults"] if f["source"] == "runtime"
        )
        assert runtime["reason"] == "SCAN_STALE" and observed["stop"]["written"]
        assert gui.call("mapping_ack_fault", fault_id=fault["fault_id"])["ok"]
        assert not cli.call("status")["ready"]
        assert gui.call("mapping_ack_fault", fault_id=runtime["fault_id"])["ok"]
        assert not cli.call("status")["ready"]
        assert gui.call("mapping_ack_fault", fault_id=capture_fault["fault_id"])["ok"]
        assert not gui.call("mapping_start", capture_round="round-1")["ok"]
        assert gui.call("mapping_abandon", reason="ghosting")["ok"]
        assert cli.call("status")["mapping"]["snapshot"]["active_round"] is None
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def test_save_requires_current_stop_and_retains_hold_until_terminal(tmp_path):
    peer = MappingPeer()
    round_id = new_id()
    peer.snapshot["active_round"] = {"round_id": round_id, "phase": "finished_unsaved"}
    flow = MappingFlow(peer, tmp_path / "mapping.db", tmp_path)
    session = OperatorSession(
        SimulatedProtection(),
        monotonic_ns,
        500,
        500,
        1,
        cli_max_duration_ms=1000,
        mapping=flow,
    )
    server = create_server(session, 0)
    worker = Thread(target=server.serve_forever)
    worker.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        gui, cli = OperatorClient(url), OperatorClient(url)
        gui.connect("browser")
        cli.connect()
        gui.call("claim")
        assert not cli.call("mapping_prepare_save")["ok"]
        assert gui.call("mapping_prepare_save")["ok"]
        stop = gui.call("status")["stop"]["command_id"]
        assert not gui.call("mapping_commit_save", command_id=stop)["ok"]
        assert not cli.call("status")["ready"]
        assert gui.call("settled", command_id=stop)["ok"]
        assert gui.call("mapping_commit_save", command_id=stop)["ok"]
        assert not cli.call("status")["ready"]
        assert not gui.call("mapping_abandon", reason="cancel")["ok"]
        peer.available = False
        assert not cli.call("status")["ready"]
        peer.available = True
        assert not cli.call("status")["ready"]
        assert not gui.call("mapping_prepare_save")["ok"]
        request_id = next(iter(peer.requests))
        peer.snapshot["task"] = {
            "request_id": request_id,
            "task_id": new_id(),
            "round_id": round_id,
            "state": "succeeded",
        }
        peer.requests[request_id]["task_id"] = peer.snapshot["task"]["task_id"]
        peer.snapshot["active_round"]["phase"] = "saved"
        peer.snapshot["status_revision"] += 1
        assert not cli.call("status")["mapping"]["pending"]
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def test_replaced_instance_not_found_requires_original_store(tmp_path):
    from dogzilla_mapping.protocol import MappingProtocol

    class DroppedLink:
        def __init__(self, protocol):
            self.protocol = protocol

        def read(self):
            return self.protocol.query()

        def query(self, request_id):
            return self.protocol.query(request_id=request_id)

        def send(self, operation, payload):
            # Transport accepted the request but never delivered it.
            return True

    root = tmp_path / "b"
    b = MappingProtocol(root, lambda _: None, config_digest="fixture")
    peer = DroppedLink(b)
    capture = tmp_path / "capture"
    directory = capture / "round-1"
    directory.mkdir(parents=True)
    (directory / "bag").mkdir()
    (directory / "round.json").write_text(
        json.dumps(
            {
                "round_id": "round-1",
                "mode": "formal_observer",
                "state": "recording_requested",
                "pid": 123,
            }
        )
    )
    (directory / "recording_config.json").write_text(
        json.dumps({"formal_observer": True})
    )
    (directory / "recorder_health.json").write_text(
        json.dumps(
            {
                "pid": 123,
                "closed": False,
                "updated_mono": monotonic(),
                "sources": {"/scan": {"count": 10, "ready": True}},
            }
        )
    )
    flow = MappingFlow(peer, tmp_path / "mapping.db", capture)
    session = OperatorSession(
        SimulatedProtection(), monotonic_ns, 500, 500, 1, mapping=flow
    )
    token = session.call("connect", "", {"interface": "cli"})["token"]

    def call(action, **data):
        return session.call(action, token, data)

    try:
        call("claim")
        assert call("mapping_start", capture_round="round-1")["ok"]
        assert call("status")["mapping"]["pending"]
        old_id = b.instance_id
        b.__exit__()
        with MappingProtocol(
            tmp_path / "other", lambda _: None, config_digest="fixture"
        ) as other:
            peer.protocol = other
            assert call("status")["mapping"]["pending"]
            assert not call("status")["ready"]
        with MappingProtocol(
            root, lambda _: None, config_digest="fixture"
        ) as restarted:
            assert restarted.instance_id != old_id
            peer.protocol = restarted
            status = call("status")["mapping"]
            assert not status["pending"]
            assert (
                status["requests"][0]["result"]["reason_code"]
                == "REPLACED_INSTANCE_NOT_FOUND"
            )
    finally:
        flow.ledger.close()
        flow.lease.close()


def test_persistent_preparation_requires_explicit_new_stop_after_d_restart(tmp_path):
    peer = MappingPeer()
    peer.snapshot["active_round"] = {"round_id": new_id(), "phase": "finished_unsaved"}

    def new_session():
        flow = MappingFlow(peer, tmp_path / "d.db", tmp_path)
        session = OperatorSession(
            SimulatedProtection(), monotonic_ns, 500, 500, 1, mapping=flow
        )
        token = session.call("connect", "", {"interface": "cli"})["token"]
        session.call("claim", token, {})
        return flow, lambda action, **data: session.call(action, token, data)

    flow, call = new_session()
    assert call("mapping_prepare_save")["ok"]
    old_command = call("status")["stop"]["command_id"]
    assert call("settled", command_id=old_command)["ok"]
    flow.ledger.close()
    flow.lease.close()
    flow, call = new_session()
    try:
        assert not call("status")["ready"]
        assert (
            call("status")["mapping"]["save_preparation"]["command_id"] == old_command
        )
        assert not call("mapping_commit_save", command_id=old_command)["ok"]
        assert call("mapping_prepare_save")["ok"]
        new_command = call("status")["stop"]["command_id"]
        assert new_command != old_command
        assert not call("mapping_commit_save", command_id=new_command)["ok"]
        assert call("settled", command_id=new_command)["ok"]
        assert call("mapping_commit_save", command_id=new_command)["ok"]
    finally:
        flow.ledger.close()
        flow.lease.close()
