"""Real file transfer through an independent localhost receiver."""

import hashlib
import multiprocessing

from dogzilla_operator.transfer import TransferCoordinator, serve_receiver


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
                "task": {"round_id": round_id, "state": "failed"},
                "files": [
                    {
                        "round_id": round_id,
                        "kind": "pbstream",
                        "state": "available",
                        "reference": str(source),
                        "size": 3,
                        "digest": hashlib.sha256(b"abc").hexdigest(),
                    },
                    {"round_id": round_id, "kind": "pgm", "state": "missing"},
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
                "task": {"round_id": round_id, "state": "failed"},
                "files": [
                    {
                        "round_id": round_id,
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
                "task": {"round_id": round_id, "state": "failed"},
                "files": [
                    {
                        "round_id": round_id,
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
    (source / "bag" / "data.db3").write_bytes(b"fixture recording bytes")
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
            "task": {"round_id": round_id, "state": "failed"},
            "files": [
                {
                    "round_id": round_id,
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
