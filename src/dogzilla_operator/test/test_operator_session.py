from dogzilla_operator.session import OperatorSession
from dogzilla_operator.simulation import SimulatedProtection


def test_any_connection_can_see_owner_and_request_stop_only_owner_moves():
    now = [1000000000]
    link = SimulatedProtection()
    session = OperatorSession(
        link, lambda: now[0], 500, 500, 1, cli_max_duration_ms=1000
    )
    gui = session.call("connect", "", {"interface": "browser"})["token"]
    cli = session.call("connect", "", {"interface": "cli"})["token"]
    assert session.call("claim", gui, {})["ok"]
    assert (
        session.call("status", cli, {})["owner"]
        == session.call("status", gui, {})["connection"]
    )
    assert session.call("input", cli, {})["reason"] == "OWNER_REQUIRED"
    assert session.call("stop", cli, {})["ok"]
    assert session.call("status", gui, {})["stop"]["written"]


def test_handoff_requires_this_stop_four_writes_and_subsequent_observation():
    session = OperatorSession(
        SimulatedProtection(), lambda: 1, 500, 500, 1, cli_max_duration_ms=1000
    )
    a, b = [
        session.call("connect", "", {"interface": "cli"})["token"] for _ in range(2)
    ]
    owner = session.call("claim", a, {})["owner"]
    earlier = session.call("stop", a, {})["stop"]["command_id"]
    pending = session.call("claim", b, {})
    assert (
        pending["owner"] == owner and pending["reason"] == "HANDOFF_WAITING_FOR_SETTLE"
    )
    key = pending["stop"]["command_id"]
    assert key != earlier
    assert not session.call("settled", b, {"command_id": earlier})["ok"]
    assert not session.call("claim", b, {})["ready"]
    after = session.call("settled", b, {"command_id": key})
    assert after["owner"] == after["connection"]
    assert not session.call("input", a, {})["ok"]


def test_operator_stop_vector():
    from dogzilla_operator.link import operator_stop_id

    assert (
        operator_stop_id("00000000-0000-4000-8000-000000000001")
        == "7e3d7c8d-8e87-5cba-9da8-b427e9bd5b2b"
    )


def sample(session, token, translation="", rotation="", duration_ms=None):
    challenge = session.call("challenge", token, {})["challenge"]
    return session.call(
        "input",
        token,
        {
            "challenge": challenge,
            "translation": translation,
            "rotation": rotation,
            "duration_ms": duration_ms,
            "remaining_ms": 450,
        },
    )


def test_timed_cli_source_cannot_extend_original_deadline_or_replay_old_keys():
    clock = [10**9]
    session = OperatorSession(
        SimulatedProtection(), lambda: clock[0], 500, 500, 1, cli_max_duration_ms=1000
    )
    cli = session.call("connect", "", {"interface": "cli"})["token"]
    session.call("claim", cli, {})
    assert not sample(session, cli, "forward_low", duration_ms=100)["ok"]
    assert sample(session, cli)["ok"]
    operation = sample(session, cli, "forward_low", duration_ms=100)["operation_id"]
    challenge = session.call("challenge", cli, {})["challenge"]
    clock[0] += 60_000_000
    refresh = session.call(
        "input",
        cli,
        {
            "challenge": challenge,
            "translation": "forward_low",
            "remaining_ms": 450,
            "duration_ms": 500,
        },
    )
    assert refresh["operation_id"] == operation
    advertised = session.input_snapshot()
    assert 0 < advertised["remaining_ns"] <= 40_000_000
    assert not session.call(
        "input",
        cli,
        {
            "challenge": challenge,
            "translation": "forward_low",
            "remaining_ms": 450,
            "duration_ms": 500,
        },
    )["ok"]
    clock[0] += 41_000_000
    session.tick()
    assert session.call("status", cli, {})["stop"]["written"]
    assert not sample(session, cli, "forward_low", duration_ms=100)["ok"]
    assert sample(session, cli)["ok"]
    assert (
        sample(session, cli, "forward_low", duration_ms=100)["operation_id"]
        != operation
    )


def test_browser_blur_drop_and_reconnect_cannot_replay_held_keys():
    now = [10**9]
    session = OperatorSession(
        SimulatedProtection(), lambda: now[0], 300, 300, 1, cli_max_duration_ms=1000
    )
    gui = session.call("connect", "", {"interface": "browser"})["token"]
    session.call("claim", gui, {})
    sample(session, gui)
    started = sample(session, gui, "forward_low", "turn_left_low")["operation_id"]
    assert sample(session, gui, "", "turn_left_low")["operation_id"] == started
    assert session.input_snapshot()["translation"] == ""
    assert session.input_snapshot()["rotation"] == "turn_left_low"
    assert session.call("blur", gui, {})["stop"]["written"]
    assert not sample(session, gui, "", "turn_left_low")["ok"]
    sample(session, gui)
    sample(session, gui, "forward_low")
    now[0] += 301000000
    assert session.call("status", gui, {})["stop"]["written"]
    assert not sample(session, gui, "forward_low")["ok"]
    assert session.call("disconnect", gui, {})["ok"]
    other = session.call("connect", "", {"interface": "browser"})["token"]
    pending = session.call("claim", other, {})
    session.call("settled", other, {"command_id": pending["stop"]["command_id"]})
    assert not sample(session, other, "forward_low")["ok"]


def test_handoff_rejects_partial_or_mismatched_wire_evidence():
    link = SimulatedProtection()
    session = OperatorSession(link, lambda: 1, 500, 500, 1, cli_max_duration_ms=1000)
    a, b = [
        session.call("connect", "", {"interface": "cli"})["token"] for _ in range(2)
    ]
    session.call("claim", a, {})
    key = session.call("claim", b, {})["stop"]["command_id"]
    command, receipt = link.proof(key)
    writes = receipt["writes"]
    writes[0], writes[1] = writes[1], writes[0]
    assert not session.call("settled", b, {"command_id": key})["ok"]
    writes[0], writes[1] = writes[1], writes[0]
    receipt["writes"][1]["written_bytes"] = 3
    assert not session.call("settled", b, {"command_id": key})["ok"]
    receipt["writes"][1]["written_bytes"] = 9
    receipt["stopped_segment_id"] = "ffff0000-1234-4123-8123-000000000000"
    assert not session.call("settled", b, {"command_id": key})["ok"]
    receipt["stopped_segment_id"] = command["stopped_segment_id"]
    assert session.call("settled", b, {"command_id": key})["ready"]


def test_receiver_restart_requires_explicit_binding_and_new_neutral():
    link = SimulatedProtection()
    session = OperatorSession(link, lambda: 1000, 500, 500, 1, cli_max_duration_ms=1000)
    owner = session.call("connect", "", {"interface": "cli"})["token"]
    old = session.call("claim", owner, {})["session"]
    link.state.device_epoch = "60660cf2-4d0d-49af-a195-ca61098ae168"
    assert not session.call("status", owner, {})["ready"]
    rebound = session.call("claim", owner, {})["session"]
    assert old["session_id"] != rebound["session_id"]
    assert rebound["device_epoch"] == link.state.device_epoch
    assert not sample(session, owner, "forward_low", duration_ms=100)["ok"]
