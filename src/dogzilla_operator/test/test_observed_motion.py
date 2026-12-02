from dogzilla_operator.session import OperatorSession
from dogzilla_operator.simulation import SimulatedProtection


def test_image_owner_cannot_submit_direct_input_before_first_observation():
    session = OperatorSession(
        SimulatedProtection(), lambda: 10**9, 500, 500, 1, cli_max_duration_ms=1000
    )
    token = session.call(
        "connect", "", {"interface": "cli", "observation_mode": "image"}
    )["token"]
    status = session.call("claim", token, {})
    assert [hold["code"] for hold in status["active_holds"]] == ["IMAGE_STALE"]
    for translation in ("", "forward_low"):
        challenge = session.call("challenge", token, {})["challenge"]
        result = session.call(
            "input",
            token,
            {
                "challenge": challenge,
                "translation": translation,
                "remaining_ms": 100,
                "duration_ms": 100,
            },
        )
    assert not result["ok"]
    assert session.input_snapshot()["remaining_ns"] == 0


def submit(session, token, frame_id=None, target="forward_low", duration=80):
    challenge = session.call("challenge", token, {})["challenge"]
    return session.call(
        "input",
        token,
        {
            "challenge": challenge,
            "translation": target,
            "remaining_ms": duration,
            "duration_ms": duration,
            "observation_id": frame_id,
        },
    )


def image_session():
    from dogzilla_operator.observation import ObservationFeed

    now = [1_000_000_000]
    feed = ObservationFeed(lambda: now[0], capture_delay_ms=30, max_age_ms=100)
    link = SimulatedProtection()
    session = OperatorSession(
        link, lambda: now[0], 500, 500, 1, cli_max_duration_ms=300, images=feed
    )
    token = session.call(
        "connect", "", {"interface": "cli", "observation_mode": "image"}
    )["token"]
    session.call("claim", token, {})
    return session, link, feed, token, now


def test_fresh_displayed_frame_authorizes_one_fixed_action_until_image_expiry():
    from base64 import b64decode

    session, _, feed, token, now = image_session()
    feed.decoded(b"decoded picture")
    frame = session.call("observe", token, {})
    assert b64decode(frame["jpeg_base64"]) == b"decoded picture"
    assert frame["capture_earliest_ns"] == 970_000_000
    assert (
        session.call("observe", token, {})["observation_id"] == frame["observation_id"]
    )
    assert submit(session, token, target="")["ok"]
    assert not submit(session, token)["ok"]
    move = submit(session, token, frame["observation_id"])
    assert move["ok"]
    snapshot = session.input_snapshot()
    assert (
        snapshot["observation_mode"] == 2
        and snapshot["observation_id"] == frame["observation_id"]
    )
    assert 0 < snapshot["remaining_ns"] <= 70_000_000
    assert not submit(session, token, frame["observation_id"], target="left_low")["ok"]
    assert session.input_snapshot()["translation"] == "forward_low"
    now[0] += 70_000_001
    assert session.call("status", token, {})["stop"]["written"]
    assert not submit(session, token, frame["observation_id"])["ok"]


def test_rearm_only_when_capture_is_strictly_after_matching_written_stop():
    session, _, feed, token, now = image_session()
    feed.decoded(b"first")
    frame = session.call("observe", token, {})
    assert submit(session, token, target="")["ok"]
    move = submit(session, token, frame["observation_id"])
    assert move["ok"]
    now[0] += 5_000_000
    stop = session.call("finish", token, {"operation_id": move["operation_id"]})["stop"]
    assert stop["written"]
    assert not session.call("observe", token, {})["ok"]
    now[0] += 30_000_000
    feed.decoded(b"could be captured at stop")
    assert not session.call("observe", token, {})["ok"]
    now[0] += 1
    feed.decoded(b"definitely captured after stop")
    newer = session.call("observe", token, {})
    assert newer["ok"] and newer["observation_id"] != frame["observation_id"]
    assert not submit(session, token, newer["observation_id"])["ok"]
    assert submit(session, token, target="")["ok"]
    assert not submit(session, token, frame["observation_id"])["ok"]
    assert submit(session, token, newer["observation_id"])["ok"]
    # A disconnect and reconnect occurring between watchdog polls is still a loss.
    feed.lost()
    feed.decoded(b"reconnected")
    after = session.call("status", token, {})
    assert (
        after["stop"]["written"] and after["stop"]["command_id"] != stop["command_id"]
    )
    assert any(hold["code"] == "IMAGE_STALE" for hold in after["active_holds"])
    assert not session.call("observe", token, {})["ok"]


def test_cli_duration_bounds_apply_to_direct_and_image_sessions():
    session, _, feed, token, _ = image_session()
    feed.decoded(b"picture")
    frame = session.call("observe", token, {})["observation_id"]
    submit(session, token, target="")
    assert (
        submit(session, token, frame, duration=301)["reason"] == "CLI_DURATION_EXCEEDED"
    )
    direct = OperatorSession(
        SimulatedProtection(), lambda: 10**9, 500, 500, 1, cli_max_duration_ms=200
    )
    owner = direct.call("connect", "", {"interface": "cli"})["token"]
    direct.call("claim", owner, {})
    submit(direct, owner, target="")
    assert submit(direct, owner, duration=201)["reason"] == "CLI_DURATION_EXCEEDED"
    assert submit(direct, owner, duration=200)["ok"]


def test_cli_exports_exact_seen_frame_and_requires_its_id_for_timed_action(
    tmp_path, capsys
):
    import json
    from threading import Thread
    from time import monotonic_ns

    from dogzilla_operator.observation import ObservationFeed
    from dogzilla_operator.operator_cli import main
    from dogzilla_operator.server import create_server

    feed = ObservationFeed(monotonic_ns, 5, 1000)
    session = OperatorSession(
        SimulatedProtection(), monotonic_ns, 500, 500, 1, 250, feed
    )
    server = create_server(session, 0)
    worker = Thread(target=server.serve_forever)
    worker.start()

    def run(*args):
        main(
            [
                "--url",
                f"http://127.0.0.1:{server.server_port}",
                "--session",
                str(tmp_path / "session"),
                *args,
            ]
        )
        return json.loads(capsys.readouterr().out)

    try:
        assert run("connect", "--observation-mode", "image")["ok"]
        assert run("claim")["ok"]
        assert not run("move", "--translation", "forward_low", "--duration-ms", "50")[
            "ok"
        ]
        feed.decoded(b"a picture with its own frame id")
        path = tmp_path / "view.jpg"
        seen = run("observe", "--output", str(path))
        assert seen["ok"] and path.read_bytes() == b"a picture with its own frame id"
        assert not run("observe", "--output", str(path))["ok"]
        done = run(
            "move",
            "--translation",
            "forward_low",
            "--duration-ms",
            "50",
            "--observation-id",
            seen["observation_id"],
        )
        assert done["ok"] and done["stop"]["written"]
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def test_radar_confirmation_needs_fresh_direct_owner_review_of_current_fault():
    from dogzilla_operator.link import new_id

    session, link, _, image, now = image_session()
    fault, consent = new_id(), new_id()
    link.state.radar_fault_id = fault
    data = {
        "alert_id": fault,
        "human_authorization_id": consent,
        "session_id": session.call("status", image, {})["session"]["session_id"],
    }
    assert not session.call("confirm_radar", image, data)["ok"]
    assert not session.call("radar_review", image, data)["ok"]
    person = session.call("connect", "", {"interface": "cli"})["token"]
    pending = session.call("claim", person, {})
    session.call("settled", person, {"command_id": pending["stop"]["command_id"]})
    assert not session.call("radar_review", person, data)["ok"]
    data["session_id"] = session.call("status", person, {})["session"]["session_id"]
    assert not session.call("confirm_radar", person, data)["ok"]
    review = session.call("radar_review", person, data)
    data["review_id"] = review["review_id"]
    now[0] += 501_000_000
    assert not session.call("confirm_radar", person, data)["ok"]
    data["review_id"] = session.call("radar_review", person, data)["review_id"]
    event = session.call("confirm_radar", person, data)
    assert event["ok"]
    assert not session.call("confirm_radar", person, data)["ok"]
    audit = session.call("status", person, {})["last_radar_authorization"]
    assert audit["event_id"] == event["submitted_event"] and audit["alert_id"] == fault
    assert (
        audit["human_authorization_id"] == consent
        and audit["requester_id"] == pending["connection"]
    )


def test_missing_cli_or_image_timing_only_blocks_affected_owner():
    session = OperatorSession(SimulatedProtection(), lambda: 10**9, 500, 500, 1)
    cli = session.call("connect", "", {"interface": "cli"})["token"]
    claimed = session.call("claim", cli, {})
    assert not claimed["ready"] and claimed["reason"] == "CLI_TIMING_UNCONFIGURED"
    assert session.call("stop", cli, {})["stop"]["written"]
    browser = session.call("connect", "", {"interface": "browser"})["token"]
    transfer = session.call("claim", browser, {})
    assert session.call(
        "settled", browser, {"command_id": transfer["stop"]["command_id"]}
    )["ready"]


def test_image_owner_rebinding_after_receiver_restart_needs_new_stop_boundary():
    from dogzilla_operator.link import new_id

    session, link, feed, owner, now = image_session()
    feed.decoded(b"first")
    frame = session.call("observe", owner, {})
    submit(session, owner, target="")
    assert submit(session, owner, frame["observation_id"])["ok"]
    link.state.device_epoch = new_id()
    session.call("claim", owner, {})
    now[0] += 31_000_000
    feed.decoded(b"after rebind but before a stop receipt")
    assert not session.call("observe", owner, {})["ok"]
    assert session.call("stop", owner, {})["stop"]["written"]
    now[0] += 31_000_000
    feed.decoded(b"post recovery stop")
    assert session.call("observe", owner, {})["ok"]


def test_detected_disconnect_requests_stop_without_waiting_for_another_operator_call():
    session, link, feed, owner, _ = image_session()
    feed.decoded(b"picture")
    frame = session.call("observe", owner, {})
    submit(session, owner, target="")
    assert submit(session, owner, frame["observation_id"])["ok"]
    link.consume(session.input_snapshot())
    feed.lost()
    assert link.read().command["target"]["kind"] == 5
