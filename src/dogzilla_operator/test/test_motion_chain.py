"""Exercise the installed D HTTP/CLI and ROS nodes using a mock A writer."""

import json
import subprocess
from pathlib import Path
from time import monotonic, sleep
from uuid import UUID

import pytest

try:
    import rclpy
except ModuleNotFoundError as exc:
    if exc.name != "rclpy":
        raise
    pytest.skip("Run the installed motion chain in ROS Humble", allow_module_level=True)

from ament_index_python.packages import get_package_prefix
from dogzilla_operator.link import NIL
from dogzilla_operator.operator_cli import OperatorClient
from motion_chain_fixture import DEVICE, Chain, until

from dogzilla_interfaces.msg import MotionReceipt


@pytest.fixture
def chain(tmp_path):
    rclpy.init(args=[])
    rig = Chain(tmp_path)
    try:
        rig.boot()
        yield rig
    finally:
        try:
            rig.close()
        finally:
            rclpy.try_shutdown()


def test_operator_sees_protected_candidate_and_matching_device_writes(chain):
    publishers = chain.node.get_publishers_info_by_topic(
        chain.ns + "/motion/radar_health"
    )
    assert [p.node_name for p in publishers] == ["motion_device"]

    assert chain.input()["ready"]
    op = chain.input("forward_low")["operation_id"]
    state = chain.wait_status(
        lambda s: (
            s["command"].get("operation_id") == op
            and s["command"]["target"]["profile"] == "forward_low"
            and s["receipt"].get("command_id") == s["command"]["command_id"]
            and s["receipt"]["stage"] == MotionReceipt.WRITTEN
        )
    )
    assert state["receipt"]["writes"] == [
        {"axis": 1, "outcome": 1, "expected_bytes": 9, "written_bytes": 9}
    ]
    stop = chain.client.call("stop")["stop"]
    final = chain.wait_status(lambda s: s["stop"].get("written"))
    assert final["receipt"]["command_id"] == stop["command_id"]
    assert [w["axis"] for w in final["receipt"]["writes"]] == [1, 2, 4, 8]


def test_rear_clearance_retires_held_key_until_release_and_confirmation(chain):
    chain.input()
    old = chain.input("forward_low")["operation_id"]
    chain.wait_status(lambda s: s["command"].get("operation_id") == old)
    chain.rear = True
    state = chain.wait_status(
        lambda s: s["hide_forward_key"] and s["pending_rear_ack"] != NIL
    )
    assert any(alert["code"] == "REAR_TOO_CLOSE" for alert in state["alerts"])
    chain.wait_status(lambda s: s["operation_id"] == NIL and s["stop"].get("written"))
    chain.rear = False
    assert chain.input("forward_low")["reason"] == "RELEASE_REQUIRED"
    alert = state["pending_rear_ack"]
    # Status and the fresh confirmation challenge travel on independent topics.
    offset = len(chain.messages["confirmation"])
    until(lambda: len(chain.messages["confirmation"]) >= offset + 2)
    submitted = chain.client.call("ack_rear", alert_id=alert)["submitted_event"]
    chain.wait_status(
        lambda s: (
            s["service_result"].get("event_id") == submitted
            and s["service_result"]["accepted"]
        )
    )
    chain.wait_status(lambda s: s["ready"] and not s["hide_forward_key"])
    assert chain.input("forward_low")["reason"] == "RELEASE_REQUIRED"
    chain.input()
    fresh = chain.input("forward_low")["operation_id"]
    assert fresh not in (NIL, old)
    chain.wait_status(lambda s: s["command"].get("operation_id") == fresh)


def test_only_device_reporting_loss_is_visible_and_logged_during_motion(chain):
    chain.input()
    op = chain.input("forward_low")["operation_id"]
    chain.wait_status(lambda s: s["command"].get("operation_id") == op)
    chain.paused.add("capabilities")
    state = chain.wait_status(lambda s: s["reporting"] == "A_REPORT_STALE")
    assert state["ready"] and state["operation_id"] == op
    assert chain.input("forward_low")["operation_id"] == op
    chain.paused.remove("capabilities")
    chain.wait_status(lambda s: s["reporting"] == "CURRENT" and s["operation_id"] == op)
    log = (chain.tmp / "operator_session.log").read_text()
    assert "A_REPORT_STALE" in log
    chain.client.call("stop")
    chain.wait_status(lambda s: s["stop"].get("written"))


@pytest.mark.parametrize("lost", ["operator", "input", "command"])
def test_receivers_stop_after_link_loss_and_reconnect_rejects_replay(chain, lost):
    chain.input()
    first = chain.input("forward_low")["operation_id"]
    before = chain.wait_status(
        lambda s: (
            s["command"].get("operation_id") == first
            and s["receipt"].get("command_id") == s["command"]["command_id"]
            and s["receipt"].get("stage") == MotionReceipt.WRITTEN
        )
    )
    old_session = before["session"]
    move_id = UUID(before["command"]["command_id"]).bytes
    move = next(
        m for m in chain.messages["command"] if bytes(m.command_id.uuid) == move_id
    )
    old_input = next(
        i for i in reversed(chain.messages["input"]) if i.translation_valid
    )
    first_receipt = until(
        lambda: next(
            (
                r
                for r in chain.messages["receipt"]
                if r.command_id == move.command_id and r.stage == MotionReceipt.WRITTEN
            ),
            None,
        )
    )
    # A deduplicates the original command and returns the identical event/time evidence.
    offset = len(chain.messages["receipt"])
    chain.outputs["command"].publish(move)
    until(lambda: first_receipt in chain.messages["receipt"][offset:])
    if lost != "operator":
        chain.paused.add(lost)
    if lost == "command":
        chain.paused.add("stop")
    cut = monotonic()
    receipt_start = len(chain.messages["receipt"])

    def stopped():
        if lost != "operator":
            # The source continues supplying genuinely fresh samples until protection
            # withdraws readiness. The interrupted hop alone loses motion authority.
            chain.input("forward_low")
        for receipt in chain.messages["receipt"][receipt_start:]:
            if (
                receipt.session == move.session
                and receipt.stop_scope == 5
                and receipt.stage == MotionReceipt.WRITTEN
                and (
                    receipt.operation_id == move.operation_id
                    or receipt.device_initiated
                )
            ):
                return receipt

    stopped_at = until(stopped, 2)
    assert monotonic() - cut < 1.8
    assert [w.axis for w in stopped_at.writes] == [1, 2, 4, 8]
    if lost == "command":
        assert stopped_at.device_initiated and stopped_at.reason == "COMMAND_TIMEOUT"
        state = chain.wait_status(
            lambda s: s.get("device_stop", {}).get("stage") == MotionReceipt.WRITTEN
        )
        assert state["device_stop"]["command_id"] == str(
            UUID(bytes=bytes(stopped_at.command_id.uuid))
        )
        assert state["device_stop"]["operation_id"] == first
        assert [w["axis"] for w in state["device_stop"]["writes"]] == [1, 2, 4, 8]
    assert all(
        w.outcome == 1 and w.written_bytes == w.expected_bytes == 9
        for w in stopped_at.writes
    )
    chain.wait_status(lambda s: s["operation_id"] == NIL)
    print(
        f"{lost} receiver stop {stopped_at.reason}, device_initiated={stopped_at.device_initiated}"
    )
    chain.paused.clear()

    # Restore connectivity, request a fresh binding when A retired the old one.
    # A browser that is still physically holding the key cannot restart by reconnecting.
    def recovered():
        state = chain.client.call("status")
        if state["reason"] == "REBIND_REQUIRED":
            chain.client.call("claim")
        return state if state["ready"] else None

    ready = until(recovered)
    assert chain.input("forward_low")["reason"] == "RELEASE_REQUIRED"
    if ready["session"] == old_session:
        # An explicit handoff supplies a different session for the cross-session replay.
        other = OperatorClient(chain.client.base_url)
        other.connect("browser")
        other.call("claim")
        stopped = chain.wait_status(lambda s: s["stop"].get("written"))
        other.call("settled", command_id=stopped["stop"]["command_id"])
        chain.client = other
        chain.wait_status(lambda s: s["session"] != old_session and s["ready"])
    offset = len(chain.messages["receipt"])
    commands_before = len(chain.messages["command"])
    chain.outputs["input"].publish(old_input)
    chain.outputs["command"].publish(move)
    until(
        lambda: any(
            r.command_id == move.command_id and r.reason == "SESSION_MISMATCH"
            for r in chain.messages["receipt"][offset:]
        )
    )
    # At least two new neutral snapshots have crossed D→C after the replay.
    sequence = chain.messages["input"][-1].sequence
    until(lambda: chain.messages["input"][-1].sequence >= sequence + 2)
    assert len(chain.messages["command"]) == commands_before
    chain.input()
    fresh = chain.input("forward_low")["operation_id"]
    assert fresh not in (first, NIL)
    chain.wait_status(lambda s: s["command"].get("operation_id") == fresh)
    chain.client.call("stop")
    chain.wait_status(lambda s: s["stop"].get("written"))


@pytest.mark.parametrize("lost", ["operator", "input"])
def test_upstream_receiver_times_out_even_without_device_motion(chain, lost):
    # With front clearance denied there is no active A lease. This makes the
    # upstream receiver observable even if normally A's shorter lease wins first.
    chain.front = True
    chain.input()
    required = chain.scan_count + 2
    until(lambda: chain.scan_count >= required)
    op = chain.input("forward_low")["operation_id"]
    chain.wait_status(lambda s: s["reason"] == "TREAD_SPACE_UNKNOWN")
    assert not chain.messages["command"]
    if lost == "input":
        chain.paused.add("input")
    offset = len(chain.messages["stop"])

    def timed_out():
        if lost == "input":
            chain.input("forward_low")
        return next(
            (
                cmd
                for cmd in chain.messages["stop"][offset:]
                if cmd.reason == ("INPUT_TIMEOUT" if lost == "input" else "RELEASED")
            ),
            None,
        )

    stop = until(timed_out, 2)
    until(
        lambda: any(
            r.command_id == stop.command_id
            and r.stage == MotionReceipt.WRITTEN
            and len(r.writes) == 4
            for r in chain.messages["receipt"]
        )
    )
    chain.wait_status(lambda s: s["operation_id"] == NIL)
    print(f"{lost} upstream timeout: {stop.reason}, original operation={op}")


def test_delayed_unused_device_command_cannot_start_or_refresh_motion(chain):
    chain.paused.add("command")
    chain.input()
    chain.input("forward_low")
    delayed = until(lambda: next(iter(chain.messages["command"]), None))
    # Hold the unused command past A's own challenge window with the source live.
    deadline = monotonic() + DEVICE["challenge_window_ms"] / 1000 + 0.1
    while monotonic() < deadline:
        chain.input("forward_low")
        sleep(0.08)
    chain.outputs["command"].publish(delayed)
    until(
        lambda: any(
            r.command_id == delayed.command_id
            and r.reason == "EXPIRED"
            and r.stage == MotionReceipt.REJECTED
            for r in chain.messages["receipt"]
        )
    )
    assert not any(
        r.command_id == delayed.command_id and r.writes
        for r in chain.messages["receipt"]
    )


def test_installed_cli_handoff_and_timed_move(chain, tmp_path):
    binary = (
        Path(get_package_prefix("dogzilla_operator"))
        / "lib/dogzilla_operator/operatorctl"
    )

    def cli(*args):
        proc = subprocess.run(
            [
                str(binary),
                "--url",
                chain.client.base_url,
                "--session",
                str(tmp_path / "cli-session"),
                *args,
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    cli("connect")
    handoff = cli("claim")
    assert handoff["reason"] == "HANDOFF_WAITING_FOR_SETTLE"
    stopped = chain.wait_status(lambda s: s["stop"].get("written"))
    cli("settled", stopped["stop"]["command_id"])
    chain.wait_status(lambda s: s["session"] != handoff["session"] and s["ready"])
    result = cli("move", "--translation", "forward_low", "--duration-ms", "450")
    operation = result["completed_operation"]
    assert operation != NIL
    assert any(
        str(UUID(bytes=bytes(m.operation_id.uuid))) == operation
        for m in chain.messages["command"]
    )
    chain.wait_status(lambda s: s["operation_id"] == NIL)
    until(
        lambda: any(
            r.stop_scope == 5
            and r.stage == MotionReceipt.WRITTEN
            and str(UUID(bytes=bytes(r.operation_id.uuid))) == operation
            for r in chain.messages["receipt"]
        )
    )


def test_operator_rejects_reused_and_late_source_challenges(chain):
    chain.input()
    ticket = chain.client.call("challenge")
    request = {
        "challenge": ticket["challenge"],
        "translation": "forward_low",
        "remaining_ms": 1000,
    }
    op = chain.client.call("input", **request)["operation_id"]
    assert chain.client.call("input", **request)["reason"] == "FRESH_CHALLENGE_REQUIRED"
    chain.wait_status(lambda s: s["command"].get("operation_id") == op)
    chain.client.call("stop")
    chain.wait_status(lambda s: s["stop"].get("written"))
    chain.input()
    ticket = chain.client.call("challenge")
    sleep(ticket["window_ms"] / 1000 + 0.05)
    request["challenge"] = ticket["challenge"]
    assert chain.client.call("input", **request)["reason"] == "EXPIRED_CHALLENGE"
    assert chain.client.call("status")["operation_id"] == NIL


def test_held_operation_survives_delayed_obstacle_stop_then_resumes(chain):
    chain.input()
    op = chain.input("forward_low")["operation_id"]

    def moving(profile):
        return chain.wait_status(
            lambda s: (
                s["command"].get("operation_id") == op
                and s["command"]["target"]["profile"] == profile
            )
        )

    moving("forward_low")
    for obstacle, profile in [(True, "tread_low"), (False, "forward_low")]:
        chain.paused.add("receipt")
        chain.tread_obstacle = obstacle
        stop = until(
            lambda expected_reason=("OBSTACLE" if obstacle else "CLEAR"): next(
                (
                    c
                    for c in reversed(chain.messages["stop"])
                    if c.reason == expected_reason
                ),
                None,
            )
        )
        written = until(
            lambda stop_id=stop.command_id: next(
                (
                    r
                    for r in chain.messages["receipt"]
                    if r.command_id == stop_id and r.stage == r.WRITTEN
                ),
                None,
            )
        )
        state = chain.wait_status(lambda s: not s["ready"])
        assert state["operation_id"] == op
        assert chain.input("forward_low")["operation_id"] == op
        chain.paused.remove("receipt")
        chain.outputs["receipt"].publish(written)
        moving(profile)
    assert chain.client.call("release")["operation_id"] == NIL
    chain.wait_status(lambda s: s["stop"].get("written"))


@pytest.mark.parametrize("interruption", ["release", "receipt_timeout"])
def test_obstacle_stop_cannot_revive_after_interruption(chain, interruption):
    chain.input()
    op = chain.input("forward_low")["operation_id"]
    chain.wait_status(lambda s: s["command"].get("operation_id") == op)
    chain.paused.add("receipt")
    chain.tread_obstacle = True
    barrier = until(
        lambda: next(
            (c for c in chain.messages["stop"] if c.reason == "OBSTACLE"), None
        )
    )
    chain.wait_status(lambda s: s["can_refresh"])
    # Hold an actual written receipt before exercising the delayed delivery.
    prior = until(
        lambda: next(
            (
                r
                for r in chain.messages["receipt"]
                if r.command_id == barrier.command_id and r.stage == r.WRITTEN
            ),
            None,
        )
    )
    if interruption == "release":
        assert chain.client.call("release")["operation_id"] == NIL
    else:

        def withdrawn():
            state = chain.client.call("status")
            if state["operation_id"] == NIL:
                return True
            chain.input("forward_low")

        until(withdrawn)
    chain.paused.remove("receipt")
    chain.tread_obstacle = False
    chain.outputs["receipt"].publish(prior)
    before = len(chain.messages["command"])
    assert not chain.input("forward_low")["ok"]
    sequence = chain.messages["input"][-1].sequence
    until(lambda: chain.messages["input"][-1].sequence >= sequence + 2)
    assert len(chain.messages["command"]) == before
    assert chain.client.call("status")["operation_id"] == NIL


def test_held_operation_resumes_after_front_obstacle_prevents_even_tread(chain):
    chain.input()
    op = chain.input("forward_low")["operation_id"]

    def forward():
        return chain.wait_status(
            lambda s: (
                s["command"].get("operation_id") == op
                and s["command"]["target"]["profile"] == "forward_low"
            )
        )

    forward()
    chain.paused.add("receipt")
    chain.front = True  # A valid 0.10 m return is inside the mock tread envelope.
    barrier = until(
        lambda: next(
            (c for c in chain.messages["stop"] if c.reason == "TREAD_SPACE_UNKNOWN"),
            None,
        )
    )
    assert barrier.target.kind == barrier.target.STOP_ALL
    written = until(
        lambda: next(
            (
                r
                for r in chain.messages["receipt"]
                if r.command_id == barrier.command_id and r.stage == r.WRITTEN
            ),
            None,
        )
    )
    state = chain.wait_status(lambda s: not s["ready"])
    assert state["operation_id"] == op and state["can_refresh"]
    assert chain.input("forward_low")["operation_id"] == op
    chain.paused.remove("receipt")
    chain.outputs["receipt"].publish(written)
    chain.wait_status(lambda s: s["ready"] and s["reason"] == "TREAD_SPACE_UNKNOWN")
    before = len(chain.messages["command"])
    assert chain.input("forward_low")["operation_id"] == op
    sequence = chain.messages["input"][-1].sequence
    until(lambda: chain.messages["input"][-1].sequence >= sequence + 3)
    assert len(chain.messages["command"]) == before
    chain.front = False
    assert forward()["operation_id"] == op
    assert chain.client.call("release")["operation_id"] == NIL
