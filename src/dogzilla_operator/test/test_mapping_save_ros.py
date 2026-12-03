"""Save control plane over generated ROS services and the real HTTP entry point."""

import json
from threading import Thread
from time import monotonic, monotonic_ns, sleep
from uuid import UUID, uuid4

import pytest
from dogzilla_operator.link import NIL, new_id
from dogzilla_operator.mapping import MappingFlow
from dogzilla_operator.operator_cli import OperatorClient
from dogzilla_operator.server import create_server
from dogzilla_operator.session import OperatorSession
from dogzilla_operator.simulation import SimulatedProtection


def eventually(check):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        result = check()
        if result:
            return result
        sleep(0.02)
    raise AssertionError("timed out waiting for ROS save state")


def test_ros_save_unknown_survives_d_restart_and_b_instance_change(tmp_path):
    rclpy = pytest.importorskip("rclpy")
    from dogzilla_operator.mapping_ros import RosMapping
    from rclpy.executors import SingleThreadedExecutor

    from dogzilla_interfaces.srv import MappingMutation, MappingQuery

    rclpy.init(args=[])
    ns = "/save_fixture_" + uuid4().hex
    peer = rclpy.create_node("mapping_fixture", namespace=ns)
    operator = rclpy.create_node("operator_fixture", namespace=ns)
    executor = SingleThreadedExecutor()
    executor.add_node(operator)
    executor.add_node(peer)
    round_id = new_id()
    instance = new_id()
    snapshot = {
        "protocol_version": 1,
        "instance_id": instance,
        "status_revision": 1,
        "recovery_state": "ready",
        "active_round": {"round_id": round_id, "phase": "finished_unsaved"},
        "task": None,
        "current": None,
        "files": [],
        "request": None,
    }
    selected = None
    sent = []
    hide_request = True
    old_instance = False

    def query(request, response):
        key = str(UUID(bytes=bytes(request.request_id.uuid)))
        record = dict(snapshot)
        if key != NIL:
            if hide_request:
                record.update(reason_code="NOT_FOUND")
            else:
                record["request"] = selected
                if old_instance:
                    record["instance_id"] = instance
        response.result_json = json.dumps(record)
        return response

    def mutation(request, response):
        nonlocal selected
        key = str(UUID(bytes=bytes(request.request_id.uuid)))
        sent.append(key)
        parameters = json.loads(request.parameters_json)
        assert parameters["stop_ref"]["round_id"] == round_id
        task_id = new_id()
        selected = {
            "request_id": key,
            "round_id": round_id,
            "task_id": task_id,
            "disposition": "accepted",
            "operation": "finish_and_save",
        }
        snapshot["task"] = {
            "request_id": key,
            "round_id": round_id,
            "task_id": task_id,
            "state": "running",
        }
        snapshot["status_revision"] += 1
        snapshot["active_round"]["phase"] = "finalizing"
        # Intentionally unreadable acceptance acknowledgment; B retains request.
        response.result_json = ""
        return response

    peer.create_service(MappingQuery, "mapping/query_state", query)
    for op in ("start_round", "finish_and_save", "retry_save", "abandon_round"):
        peer.create_service(MappingMutation, "mapping/" + op, mutation)
    worker = Thread(target=executor.spin)
    worker.start()

    def start_d():
        flow = MappingFlow(RosMapping(operator, 300, 30), tmp_path / "d.db", tmp_path)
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
        thread = Thread(target=server.serve_forever)
        thread.start()
        url = f"http://127.0.0.1:{server.server_port}"
        cli, gui = OperatorClient(url), OperatorClient(url)
        cli.connect()
        gui.connect("browser")
        cli.call("claim")
        eventually(lambda: cli.call("status")["mapping"]["available"])
        return flow, server, thread, cli, gui

    def stop_d(flow, server, thread):
        server.shutdown()
        thread.join()
        server.server_close()
        flow.ledger.close()
        flow.lease.close()

    active = None
    try:
        active = start_d()
        flow, server, thread, cli, gui = active
        assert cli.call("mapping_prepare_save")["ok"]
        command_id = cli.call("status")["stop"]["command_id"]
        assert cli.call("settled", command_id=command_id)["ok"]
        assert cli.call("mapping_commit_save", command_id=command_id)["ok"]
        eventually(lambda: sent)
        assert not gui.call("status")["ready"]
        stop_d(flow, server, thread)
        active = None
        # B has restarted with a new authoritative instance but still cannot
        # return the selected request. Old NOT_FOUND cannot release the hold.
        snapshot["instance_id"] = new_id()
        snapshot["status_revision"] = 1
        snapshot["task"]["state"] = "succeeded"
        snapshot["active_round"]["phase"] = "saved"
        active = start_d()
        flow, server, thread, cli, gui = active
        assert len(cli.call("status")["mapping"]["pending"]) == 1
        assert not gui.call("status")["ready"]
        assert not cli.call("mapping_start", capture_round="new")["ok"]
        old_instance = True
        hide_request = False
        sleep(0.1)
        assert len(cli.call("status")["mapping"]["pending"]) == 1
        old_instance = False
        eventually(lambda: not cli.call("status")["mapping"]["pending"])
        assert len(sent) == 1
        assert (
            cli.call("status")["mapping"]["requests"][0]["result"]["task"]["state"]
            == "succeeded"
        )
    finally:
        if active:
            stop_d(*active[:3])
        executor.shutdown()
        worker.join()
        operator.destroy_node()
        peer.destroy_node()
        rclpy.shutdown()
