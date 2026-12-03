"""Real file transfer through an independent localhost receiver."""

import hashlib
import multiprocessing

from dogzilla_operator.transfer import TransferCoordinator, serve_receiver

TASK = "84225bb2-a05f-4ea5-b87d-79e68fba71d4"


def test_partial_map(tmp_path):
    pc = tmp_path / "pc"
    source = tmp_path / "fragment.pbstream"
    source.write_bytes(b"abc")
    parent, child = multiprocessing.Pipe()
    process = multiprocessing.Process(target=serve_receiver, args=(pc, 0, child))
    process.start()
    try:
        assert parent.poll(5)
        transfer = TransferCoordinator(parent.recv())
        round_id = "b5c55eb9-0076-4468-aaa8-53db52496f87"
        status = transfer.start(
            {
                "active_round": {"round_id": round_id},
                "task": {"round_id": round_id, "task_id": TASK, "state": "failed"},
                "files": [
                    {
                        "round_id": round_id,
                        "task_id": TASK,
                        "kind": "pbstream",
                        "state": "available",
                        "reference": str(source),
                        "size": 3,
                        "digest": hashlib.sha256(b"abc").hexdigest(),
                    },
                    {
                        "round_id": round_id,
                        "task_id": TASK,
                        "kind": "pgm",
                        "state": "missing",
                    },
                ],
            }
        )
        receipt = transfer.wait(5)
        assert receipt["state"] == "partial"
        assert receipt["round_id"] == round_id
        target = pc / round_id / status["transfer_id"]
        assert (target / "map.pbstream").read_bytes() == b"abc"
        assert receipt["files"][1]["state"] == "missing"
        assert source.read_bytes() == b"abc"
    finally:
        process.terminate()
        process.join(5)


def test_checksum_failure(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"abc")
    parent, child = multiprocessing.Pipe()
    process = multiprocessing.Process(
        target=serve_receiver, args=(tmp_path / "pc", 0, child)
    )
    process.start()
    try:
        assert parent.poll(5)
        transfer = TransferCoordinator(parent.recv())
        round_id = "b5c55eb9-0076-4468-aaa8-53db52496f87"
        status = transfer.start(
            {
                "active_round": {"round_id": round_id},
                "task": {"round_id": round_id, "task_id": TASK, "state": "failed"},
                "files": [
                    {
                        "round_id": round_id,
                        "task_id": TASK,
                        "kind": "pgm",
                        "state": "available",
                        "reference": str(source),
                        "size": 3,
                        "digest": hashlib.sha256(b"bad").hexdigest(),
                    },
                ],
            },
            ["pgm"],
        )
        receipt = transfer.wait(5)
        dest = tmp_path / "pc" / round_id / status["transfer_id"]
        assert receipt["state"] == "partial"
        assert receipt["files"][0]["state"] == "checksum_failed"
        assert (dest / "map.pgm.partial").read_bytes() == b"abc"
        assert not (dest / "map.pgm").exists()
        assert source.read_bytes() == b"abc"
    finally:
        process.terminate()
        process.join(5)


def test_interrupted_source(tmp_path):
    import json
    import time

    source = tmp_path / "source"
    source.write_bytes(b"abc")
    parent, child = multiprocessing.Pipe()
    process = multiprocessing.Process(
        target=serve_receiver, args=(tmp_path / "pc", 0, child)
    )
    process.start()
    try:
        assert parent.poll(5)
        transfer = TransferCoordinator(parent.recv())
        round_id = "b5c55eb9-0076-4468-aaa8-53db52496f87"
        status = transfer.start(
            {
                "active_round": {"round_id": round_id},
                "task": {"round_id": round_id, "task_id": TASK, "state": "failed"},
                "files": [
                    {
                        "round_id": round_id,
                        "task_id": TASK,
                        "kind": "pgm",
                        "state": "available",
                        "reference": str(source),
                        "size": 20,
                        "digest": hashlib.sha256(b"abc" * 7).hexdigest(),
                    },
                ],
            },
            ["pgm"],
        )
        transfer.wait(5)
        dest = tmp_path / "pc" / round_id / status["transfer_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if (dest / "receipt.json").exists():
                receipt = json.loads((dest / "receipt.json").read_text())
                if receipt["state"] == "partial":
                    break
            time.sleep(0.01)
        assert receipt["files"][0]["state"] == "interrupted"
        assert (dest / "map.pgm.partial").read_bytes() == b"abc"
        assert source.read_bytes() == b"abc"
    finally:
        process.terminate()
        process.join(5)


def test_sealed_capture_with_and_without_map(tmp_path):
    import json
    import sqlite3

    from dogzilla_device_capture.archive import seal_round, verify_export

    capture = tmp_path / "capture"
    source = capture / "sealed-01"
    source.mkdir(parents=True)
    (source / "round.json").write_text(
        json.dumps({"round_id": "sealed-01", "state": "finished"})
    )
    (source / "recording_config.json").write_text("{}")
    (source / "bag").mkdir()
    (source / "bag" / "metadata.yaml").write_text("mock fixture metadata")
    with sqlite3.connect(source / "bag" / "data.db3") as db:
        db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, data BLOB)")
        db.execute("INSERT INTO messages VALUES (1, ?)", (b"fixture recording bytes",))
    seal_round(source)
    map_source = tmp_path / "native"
    map_source.write_bytes(b"abc")
    parent, child = multiprocessing.Pipe()
    process = multiprocessing.Process(
        target=serve_receiver, args=(tmp_path / "pc", 0, child)
    )
    process.start()
    try:
        assert parent.poll(5)
        transfer = TransferCoordinator(parent.recv(), capture)
        round_id = "b5c55eb9-0076-4468-aaa8-53db52496f87"
        snapshot = {
            "active_round": {"round_id": round_id, "input_reference": "sealed-01"},
            "task": {"round_id": round_id, "task_id": TASK, "state": "failed"},
            "files": [
                {
                    "round_id": round_id,
                    "task_id": TASK,
                    "kind": "pbstream",
                    "state": "available",
                    "reference": str(map_source),
                    "size": 3,
                    "digest": hashlib.sha256(b"abc").hexdigest(),
                },
            ],
        }
        for kinds in ([], ["pbstream"]):
            status = transfer.start(snapshot, kinds, True)
            receipt = transfer.wait(5)
            dest = tmp_path / "pc" / round_id / status["transfer_id"]
            assert receipt["state"] == "complete"
            assert receipt["capture_verified"]
            assert (
                verify_export(dest / "capture", write_report=False)["round_id"]
                == "sealed-01"
            )
            if not kinds:
                assert receipt["message"] == "已收到录包，待重建"
            else:
                assert (dest / "map.pbstream").read_bytes() == b"abc"
    finally:
        process.terminate()
        process.join(5)


def test_failure_round_transfer_through_both_entries(tmp_path, capsys):
    import json
    from threading import Thread
    from time import monotonic_ns, sleep

    from dogzilla_operator.link import new_id
    from dogzilla_operator.mapping import MappingFlow
    from dogzilla_operator.operator_cli import OperatorClient, main
    from dogzilla_operator.server import create_server
    from dogzilla_operator.session import OperatorSession
    from dogzilla_operator.simulation import SimulatedProtection
    from test_mapping_flow import MappingPeer

    source = tmp_path / "map.pgm"
    source.write_bytes(b"P5\n1 1\n255\n\xaa")
    parent, child = multiprocessing.Pipe()
    receiver = multiprocessing.Process(
        target=serve_receiver, args=(tmp_path / "pc", 0, child)
    )
    receiver.start()
    assert parent.poll(5)
    peer = MappingPeer()
    round_id, task_id = new_id(), new_id()
    current = {"map_id": new_id(), "round_id": new_id()}
    peer.snapshot.update(
        active_round={
            "round_id": round_id,
            "phase": "finished_unsaved",
            "retries_remaining": 0,
        },
        task={
            "round_id": round_id,
            "task_id": task_id,
            "state": "failed",
            "retryable": False,
        },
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
        assert not cli.call("mapping_transfer", kinds=["pgm"])["ok"]
        peer.available = False
        assert not gui.call("mapping_transfer", kinds=["pgm"])["ok"]
        peer.available = True
        assert gui.call("mapping_transfer", kinds=["pgm"])["ok"]
        token_file = tmp_path / "cli-session"
        token_file.write_text(cli.token)
        for _ in range(100):
            assert (
                main(["--url", url, "--session", str(token_file), "mapping_status"])
                == 0
            )
            result = json.loads(capsys.readouterr().out)
            if result["mapping"]["transfer"]["state"] == "complete":
                break
            sleep(0.02)
        receipt = result["mapping"]["transfer"]
        assert receipt["state"] == "complete"
        assert result["mapping"]["snapshot"]["current"] == current
        assert result["mapping"]["snapshot"]["active_round"]["retries_remaining"] == 0
        dest = tmp_path / "pc" / round_id / receipt["transfer_id"] / "map.pgm"
        assert dest.read_bytes() == source.read_bytes()
        handoff = cli.call("claim")
        assert handoff["stop"]["written"]
        assert cli.call("settled", command_id=handoff["stop"]["command_id"])["ok"]
        assert not gui.call("mapping_transfer", kinds=["pgm"])["ok"]
        assert (
            main(
                [
                    "--url",
                    url,
                    "--session",
                    str(token_file),
                    "mapping_transfer",
                    "--kind",
                    "pgm",
                ]
            )
            == 0
        )
        started = json.loads(capsys.readouterr().out)["transfer"]
        assert started["transfer_id"] != receipt["transfer_id"]
        for _ in range(100):
            result = cli.call("mapping_status")
            if result["mapping"]["transfer"]["state"] == "complete":
                break
            sleep(0.02)
        second = result["mapping"]["transfer"]
        assert second["state"] == "complete"
        assert second["transfer_id"] == started["transfer_id"]
        assert cli.call("mapping_abandon", reason="keep PC evidence")["ok"]
        assert dest.read_bytes() == source.read_bytes()
        assert (
            gui.call("mapping_status")["mapping"]["transfer"]["transfer_id"]
            == second["transfer_id"]
        )
    finally:
        server.shutdown()
        worker.join()
        server.server_close()
        receiver.terminate()
        receiver.join(5)


def test_select_earlier_attempt_preserves_source_identity(tmp_path):
    source = tmp_path / "earlier.pgm"
    source.write_bytes(b"earlier")
    parent, child = multiprocessing.Pipe()
    process = multiprocessing.Process(
        target=serve_receiver, args=(tmp_path / "pc", 0, child)
    )
    process.start()
    try:
        assert parent.poll(5)
        transfer = TransferCoordinator(parent.recv())
        round_id = "b5c55eb9-0076-4468-aaa8-53db52496f87"
        old = "9b1bb263-68ac-4687-99cb-e2f587b73d14"
        snapshot = {
            "active_round": {"round_id": round_id},
            "task": {"round_id": round_id, "task_id": TASK, "state": "failed"},
            "files": [
                {
                    "round_id": round_id,
                    "task_id": old,
                    "kind": "pgm",
                    "state": "available",
                    "reference": str(source),
                    "size": 7,
                    "digest": hashlib.sha256(b"earlier").hexdigest(),
                }
            ],
        }
        status = transfer.start(snapshot, ["pgm"], task_id=old)
        receipt = transfer.wait(5)
        assert receipt["state"] == "complete"
        assert receipt["task_id"] == old
        assert receipt["files"][0]["task_id"] == old
        assert (
            tmp_path / "pc" / round_id / status["transfer_id"] / "map.pgm"
        ).read_bytes() == b"earlier"
    finally:
        process.terminate()
        process.join(5)
