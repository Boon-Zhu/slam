from dogzilla_operator.save_failure import save_failure_options


def snapshot(remaining=2, state="failed", retryable=True):
    return {
        "recovery_state": "ready",
        "active_round": {
            "round_id": "round",
            "phase": "finished_unsaved",
            "retry_limit": 2,
            "retries_used": 2 - remaining,
            "retries_remaining": remaining,
        },
        "task": {
            "round_id": "round",
            "state": state,
            "retryable": retryable,
            "not_retryable_reason": None if retryable else "RETRY_LIMIT_REACHED",
        },
    }


def test_retry_options_follow_b_remaining_budget():
    options = save_failure_options(snapshot(), True, False)
    assert options["retry_allowed"]
    assert options["move_allowed"]
    assert options["transfer_allowed"]
    assert options["retries_remaining"] == 2


def test_exhaustion_only_unlocks_after_terminal_failure():
    for state in ("accepted", "running", "unknown", "reconciling"):
        options = save_failure_options(snapshot(0, state, False), True, False)
        assert not options["retry_allowed"]
        assert not options["move_allowed"]
        assert not options["transfer_allowed"]
        assert options["retries_remaining"] == 0
    options = save_failure_options(snapshot(0, "failed", False), True, False)
    assert not options["retry_allowed"]
    assert options["move_allowed"]
    assert options["transfer_allowed"]
    assert options["reason"] == "RETRY_LIMIT_REACHED"


def test_unavailable_or_pending_is_not_a_confirmed_failure():
    for available, pending in ((False, False), (True, True)):
        options = save_failure_options(snapshot(), available, pending)
        assert not options["move_allowed"]
        assert not options["retry_allowed"]
        assert not options["transfer_allowed"]


def test_lost_frozen_source_can_transfer_but_not_infer_motion_permission():
    peer = snapshot(1, "failed", False)
    peer["task"]["not_retryable_reason"] = "FROZEN_SOURCE_UNAVAILABLE"
    options = save_failure_options(peer, True, False)
    assert options["transfer_allowed"]
    assert not options["retry_allowed"]
    assert not options["move_allowed"]


def test_two_retries_then_move_and_transfer_from_shared_entries(tmp_path):
    import hashlib
    import multiprocessing
    from threading import Thread
    from time import monotonic_ns, sleep

    from dogzilla_operator.link import new_id
    from dogzilla_operator.mapping import MappingFlow
    from dogzilla_operator.operator_cli import OperatorClient
    from dogzilla_operator.server import create_server
    from dogzilla_operator.session import OperatorSession
    from dogzilla_operator.simulation import SimulatedProtection
    from dogzilla_operator.transfer import TransferCoordinator, serve_receiver
    from test_mapping_flow import MappingPeer

    class FailedRoundPeer(MappingPeer):
        def send(self, operation, payload):
            assert operation == "retry_save"
            old_task = self.snapshot["task"]
            assert payload["parameters"]["retry_of"] == old_task["task_id"]
            assert payload["round_id"] == round_id
            self.stop_refs.append(payload["parameters"]["stop_ref"])
            active = self.snapshot["active_round"]
            active["retries_remaining"] -= 1
            active["retries_used"] += 1
            active["phase"] = "finalizing"
            task_id = new_id()
            self.snapshot["task"] = {
                "round_id": round_id,
                "task_id": task_id,
                "request_id": payload["request_id"],
                "retry_of": old_task["task_id"],
                "state": "running",
                "retryable": False,
            }
            self.requests[payload["request_id"]] = {
                "request_id": payload["request_id"],
                "operation": operation,
                "round_id": round_id,
                "task_id": task_id,
                "disposition": "accepted",
            }
            self.snapshot["status_revision"] += 1
            return True

        def fail(self):
            active = self.snapshot["active_round"]
            active["phase"] = "finished_unsaved"
            retryable = active["retries_remaining"] > 0
            self.snapshot["task"].update(
                state="failed",
                retryable=retryable,
                not_retryable_reason=None if retryable else "RETRY_LIMIT_REACHED",
            )
            self.snapshot["files"][0]["task_id"] = self.snapshot["task"]["task_id"]
            self.snapshot["status_revision"] += 1

    peer = FailedRoundPeer()
    peer.stop_refs = []
    round_id, task_id = new_id(), new_id()
    current = {"map_id": new_id(), "round_id": new_id()}
    source = tmp_path / "partial.pgm"
    source.write_bytes(b"P5\n1 1\n255\n\xaa")
    peer.snapshot.update(
        active_round=dict(snapshot()["active_round"], round_id=round_id),
        task=dict(snapshot()["task"], round_id=round_id, task_id=task_id),
        current=current,
        files=[
            {
                "kind": "pgm",
                "round_id": round_id,
                "task_id": task_id,
                "state": "available",
                "reference": str(source),
                "size": source.stat().st_size,
                "digest": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
        ],
    )
    parent, child = multiprocessing.Pipe()
    receiver = multiprocessing.Process(
        target=serve_receiver, args=(tmp_path / "pc", 0, child)
    )
    receiver.start()
    assert parent.poll(5)
    flow = MappingFlow(
        peer,
        tmp_path / "mapping.db",
        tmp_path,
        transfer=TransferCoordinator(parent.recv()),
    )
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
        for remaining in (2, 1):
            view = cli.call("mapping_status")["mapping"]
            assert view["save_failure"]["retries_remaining"] == remaining
            assert view["save_failure"]["retry_allowed"]
            task = view["snapshot"]["task"]["task_id"]
            if remaining == 1:
                handoff = cli.call("claim")
                assert cli.call("settled", command_id=handoff["stop"]["command_id"])[
                    "ok"
                ]
                assert cli.timed_move("forward_low", "", 100)["ok"]
                owner = cli
            else:
                owner = gui
            prepared = owner.call("mapping_prepare_save", retry_of=task)
            assert prepared["ok"]
            command_id = prepared["stop"]["command_id"]
            assert not owner.call("mapping_commit_save", command_id=command_id)["ok"]
            assert owner.call("settled", command_id=command_id)["ok"]
            assert owner.call("mapping_commit_save", command_id=command_id)["ok"]
            view = cli.call("status")
            assert not view["ready"]
            assert view["mapping"]["save_failure"]["retries_remaining"] == remaining - 1
            assert not view["mapping"]["save_failure"]["move_allowed"]
            peer.available = False
            assert not cli.call("status")["ready"]
            peer.available = True
            view = cli.call("status")
            assert not view["ready"]
            assert not view["mapping"]["transfer_allowed"]
            if remaining == 1:
                fault_result = owner.call(
                    "mapping_quality_fault", reason="independent fault"
                )
                fault_id = fault_result["mapping"]["faults"][0]["fault_id"]
            peer.fail()
            assert cli.call("mapping_status")["mapping"]["save_failure"]["move_allowed"]
            if remaining == 1:
                status = owner.call("status")
                assert not status["ready"]
                assert any(
                    hold["code"] == "MAPPING_FAULT" for hold in status["active_holds"]
                )
                assert not any(
                    hold["code"] == "MAPPING_SAVE" for hold in status["active_holds"]
                )
                assert owner.call("mapping_ack_fault", fault_id=fault_id)["ok"]
        assert len({ref["command_id"] for ref in peer.stop_refs}) == 2
        assert len({ref["round_id"] for ref in peer.stop_refs}) == 1
        view = cli.call("mapping_status")["mapping"]
        assert not view["save_failure"]["retry_allowed"]
        assert view["save_failure"]["move_allowed"] and view["transfer_allowed"]
        rejected = cli.call(
            "mapping_prepare_save", retry_of=view["snapshot"]["task"]["task_id"]
        )
        assert not rejected["ok"] and rejected["reason"] == "RETRY_LIMIT_REACHED"
        handoff = gui.call("claim")
        assert gui.call("settled", command_id=handoff["stop"]["command_id"])["ok"]

        def receive(client):
            assert client.call("mapping_transfer", kinds=["pgm"])["ok"]
            for _ in range(100):
                status = client.call("mapping_status")["mapping"]
                if status["transfer"]["state"] == "complete":
                    break
                sleep(0.02)
            assert status["transfer"]["state"] == "complete"
            assert status["snapshot"]["current"] == current
            assert status["snapshot"]["active_round"]["retries_remaining"] == 0
            dest = (
                tmp_path
                / "pc"
                / round_id
                / status["transfer"]["transfer_id"]
                / "map.pgm"
            )
            assert dest.read_bytes() == source.read_bytes()
            return dest

        direct = receive(gui)
        handoff = cli.call("claim")
        assert cli.call("settled", command_id=handoff["stop"]["command_id"])["ok"]
        assert cli.timed_move("forward_low", "", 100)["ok"]
        after_move = receive(cli)
        assert direct != after_move
        assert source.read_bytes() == direct.read_bytes() == after_move.read_bytes()
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
        receiver.terminate()
        receiver.join(5)
