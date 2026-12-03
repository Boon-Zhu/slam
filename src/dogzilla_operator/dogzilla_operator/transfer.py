"""Stream selected failure-round evidence to a separately configured PC receiver."""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import re
import threading
import uuid
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

BLOCK = 256 * 1024
MAP_NAMES = {
    "pbstream": "map.pbstream",
    "pgm": "map.pgm",
    "yaml": "map.yaml",
    "manifest": "manifest.json",
}
HEX = re.compile(r"[a-f0-9]{64}")
SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def _safe_name(name: str) -> bool:
    return all(SAFE_ID.fullmatch(part) for part in name.split("/"))


def _uuid(value: str) -> str:
    if str(uuid.UUID(value)) != value:
        raise ValueError("noncanonical identity")
    return value


def _save_receipt(directory: Path, receipt: dict[str, Any]) -> None:
    temporary = directory / "receipt.json.tmp"
    with temporary.open("w") as stream:
        json.dump(receipt, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(directory / "receipt.json")


def _status(directory: Path, receipt: dict[str, Any]) -> None:
    files = receipt["files"]
    receipt["state"] = (
        "complete"
        if files and all(f["state"] == "received" for f in files)
        else "partial"
    )
    capture = [f for f in files if f["name"].startswith("capture/")]
    maps = [f for f in files if f["name"] in MAP_NAMES.values()]
    if capture and all(f["state"] == "received" for f in capture):
        try:
            from dogzilla_device_capture.archive import verify_export

            verified = verify_export(directory / "capture", write_report=False)
            if {f.get("capture_round_id") for f in capture} != {verified["round_id"]}:
                raise ValueError("capture round mismatch")
            receipt["capture_verified"] = True
        except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
            receipt["capture_verified"] = False
            receipt["state"] = "partial"
            receipt["error"] = str(exc)
        if receipt.get("capture_verified") and not any(
            f["state"] == "received" for f in maps
        ):
            receipt["message"] = "已收到录包，待重建"


def serve_receiver(root: Path, port: int, ready: Any = None) -> None:
    """PC-only process, loopback listener; no robot access or client-chosen root."""
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)

    class Handler(BaseHTTPRequestHandler):
        def setup(self) -> None:
            super().setup()
            self.connection.settimeout(30)

        def do_POST(self) -> None:
            if self.headers.get("Origin") or not re.fullmatch(
                r"127\.0\.0\.1:[0-9]+", self.headers.get("Host", "")
            ):
                self.send_error(403)
                return
            if self.path != "/transfer":
                self.send_error(404)
                return
            try:
                line = self.rfile.readline(1024 * 1024)
                if not line.endswith(b"\n"):
                    raise ValueError("invalid manifest")
                manifest = json.loads(line)
                round_id = _uuid(manifest["round_id"])
                transfer_id = _uuid(manifest["transfer_id"])
                task_id = _uuid(manifest["task_id"])
                files = manifest["files"]
                names = [f["name"] for f in files]
                if (
                    len(names) != len(set(names))
                    or not names
                    or any(
                        not _safe_name(name)
                        or name.endswith(".partial")
                        or not (
                            name in MAP_NAMES.values() or name.startswith("capture/")
                        )
                        for name in names
                    )
                ):
                    raise ValueError("invalid file names")
                for f in files:
                    if f["round_id"] != round_id or f["task_id"] != task_id:
                        raise ValueError("file round or task mismatch")
                    if f["state"] not in ("available", "missing", "damaged"):
                        raise ValueError("invalid state")
                    if f["state"] == "available" and (
                        type(f["size"]) is not int
                        or f["size"] < 0
                        or not HEX.fullmatch(f["digest"])
                    ):
                        raise ValueError("invalid file identity")
                expected_length = len(line) + sum(
                    f["size"] for f in files if f["state"] == "available"
                )
                if int(self.headers.get("Content-Length", "-1")) != expected_length:
                    raise ValueError("content length does not match selected files")
                directory = root / round_id / transfer_id
                directory.mkdir(parents=True)
                receipt = {
                    "task_id": manifest.get("task_id"),
                    "config_reference": manifest.get("config_reference"),
                    "config_digest": manifest.get("config_digest"),
                    "candidate_version": manifest.get("candidate_version"),
                    "round_id": round_id,
                    "transfer_id": transfer_id,
                    "state": "receiving",
                    "files": files,
                }
                for f in files:
                    f["received_size"] = 0
                    f["received_digest"] = None
                    if f["state"] == "available":
                        f["state"] = "pending"
                _save_receipt(directory, receipt)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                self.send_error(400, str(exc))
                return
            for f in files:
                if f["state"] != "pending":
                    continue
                target = directory / f["name"]
                partial = target.with_name(target.name + ".partial")
                digest = hashlib.sha256()
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with partial.open("xb") as stream:
                        while f["received_size"] < f["size"]:
                            block = self.rfile.read1(
                                min(BLOCK, f["size"] - f["received_size"])
                            )
                            if not block:
                                raise EOFError("sender disconnected")
                            stream.write(block)
                            f["received_size"] += len(block)
                            digest.update(block)
                        stream.flush()
                        os.fsync(stream.fileno())
                    f["received_digest"] = digest.hexdigest()
                    if f["received_digest"] == f["digest"]:
                        partial.rename(target)
                        f["state"] = "received"
                    else:
                        f["state"] = "checksum_failed"
                except (OSError, EOFError) as exc:
                    f["state"] = "interrupted"
                    f["received_digest"] = digest.hexdigest()
                    receipt["error"] = str(exc)
                    break
                _save_receipt(directory, receipt)
            for f in files:
                if f["state"] == "pending":
                    f["state"] = "not_received"
            _status(directory, receipt)
            _save_receipt(directory, receipt)
            self._reply(receipt)

        def do_GET(self) -> None:
            if self.headers.get("Origin") or not re.fullmatch(
                r"127\.0\.0\.1:[0-9]+", self.headers.get("Host", "")
            ):
                self.send_error(403)
                return
            try:
                _, verb, round_id, transfer_id = self.path.split("/")
                if verb != "receipt":
                    raise ValueError("unknown route")
                path = root / _uuid(round_id) / _uuid(transfer_id) / "receipt.json"
                receipt = json.loads(path.read_text())
            except (OSError, ValueError):
                self.send_error(404)
                return
            self._reply(receipt)

        def _reply(self, receipt: dict[str, Any]) -> None:
            try:
                payload = json.dumps(receipt, ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        if ready is not None:
            ready.send(server.server_port)
        else:
            print(f"PC receiver: 127.0.0.1:{server.server_port} -> {root}", flush=True)
        server.serve_forever()


class TransferCoordinator:
    """D worker owns I/O; callers submit only B snapshot and file kinds."""

    def __init__(self, receiver_port: int, capture_root: Path | None = None):
        self.port = receiver_port
        self.capture_root = capture_root.resolve() if capture_root else None
        self.lock = threading.Lock()
        self.result: dict[str, Any] = {"state": "idle"}
        self.worker: threading.Thread | None = None

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return deepcopy(self.result)

    def start(
        self,
        snapshot: dict[str, Any],
        kinds: list[str] | None = None,
        include_capture: bool = False,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        round_data = snapshot.get("active_round") or {}
        round_id = _uuid(round_data["round_id"])
        task = snapshot.get("task") or {}
        _uuid(task["task_id"])
        if task.get("round_id") != round_id or task.get("state") != "failed":
            raise ValueError("transfer requires definite failure of this round")
        selected_task = _uuid(task_id) if task_id else task["task_id"]
        if selected_task != task["task_id"] and not any(
            f.get("round_id") == round_id and f.get("task_id") == selected_task
            for f in snapshot.get("files", [])
        ):
            raise ValueError("selected task has no evidence in this round")
        if kinds is not None and (
            not isinstance(kinds, list)
            or any(k not in MAP_NAMES for k in kinds)
            or len(kinds) != len(set(kinds))
        ):
            raise ValueError("invalid map selection")
        if type(include_capture) is not bool:
            raise ValueError("invalid capture selection")
        if kinds == [] and not include_capture:
            raise ValueError("empty selection")
        with self.lock:
            if self.worker and self.worker.is_alive():
                raise ValueError("transfer already running")
            identity = {
                "round_id": round_id,
                "transfer_id": str(uuid.uuid4()),
                "task_id": selected_task,
                "config_reference": round_data.get("config_reference"),
                "config_digest": round_data.get("config_digest"),
                "candidate_version": round_data.get("candidate_version"),
            }
            self.result = {**identity, "state": "sending"}
            self.worker = threading.Thread(
                target=self._run,
                args=(deepcopy(snapshot), kinds, include_capture, identity),
                daemon=True,
            )
            self.worker.start()
            return deepcopy(self.result)

    def wait(self, timeout: float) -> dict[str, Any]:
        if self.worker:
            self.worker.join(timeout)
        return self.snapshot()

    def _run(
        self,
        snapshot: dict[str, Any],
        kinds: list[str] | None,
        include_capture: bool,
        identity: dict[str, Any],
    ) -> None:
        files: list[dict[str, Any]] = []
        sources: dict[str, Path] = {}
        round_id = identity["round_id"]
        result: dict[str, Any] = {**identity, "state": "unknown"}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            available: dict[str, Any] = {}
            for f in snapshot.get("files", []):
                if (
                    f.get("round_id") != round_id
                    or f.get("task_id") != identity["task_id"]
                ):
                    continue
                kind = f["kind"]
                previous = available.get(kind, {})
                if previous.get("state") != "available":
                    available[kind] = f
            for kind in MAP_NAMES if kinds is None else kinds:
                name = MAP_NAMES[kind]
                f = available.get(kind, {})
                row = {
                    "name": name,
                    "state": f.get("state", "missing"),
                    "size": f.get("size"),
                    "digest": f.get("digest"),
                    "task_id": identity["task_id"],
                    "round_id": round_id,
                }
                if row["state"] == "verifying":
                    row.update(state="missing", detail="VERIFICATION_PENDING")
                if row["state"] == "available":
                    path = Path(f["reference"])
                    if (
                        not path.is_absolute()
                        or path.is_symlink()
                        or not path.is_file()
                    ):
                        row["state"] = "missing"
                    else:
                        sources[name] = path
                files.append(row)
            if include_capture:
                try:
                    self._capture(snapshot, files, sources)
                except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
                    files.append(
                        {
                            "name": "capture/manifest.json",
                            "state": "missing",
                            "detail": str(exc),
                        }
                    )
            if not files:
                raise ValueError("no selected evidence")
            for row in files:
                row.update(round_id=round_id, task_id=identity["task_id"])
            line = json.dumps({**identity, "files": files}).encode() + b"\n"
            length = len(line) + sum(
                f["size"] for f in files if f["state"] == "available"
            )
            connection.putrequest("POST", "/transfer")
            connection.putheader("Content-Length", str(length))
            connection.endheaders()
            connection.send(line)
            for f in files:
                if f["state"] != "available":
                    continue
                with sources[f["name"]].open("rb") as stream:
                    remaining = f["size"]
                    while remaining:
                        block = stream.read(min(BLOCK, remaining))
                        if not block:
                            raise EOFError("source truncated")
                        connection.send(block)
                        remaining -= len(block)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError(f"receiver rejected transfer: {response.status}")
            result = self._receipt(response, identity)
        except (
            OSError,
            ValueError,
            KeyError,
            TypeError,
            EOFError,
            http.client.HTTPException,
        ) as exc:
            result["error"] = str(exc)
        finally:
            connection.close()
        if result["state"] == "unknown":
            # A failed response is never proof that PC received nothing.
            result = self._fetch(result)
        with self.lock:
            self.result = result

    def refresh(self) -> dict[str, Any]:
        """Schedule a read-only PC receipt query, never on the caller's thread."""
        with self.lock:
            if self.result["state"] in ("receiving", "unknown") and (
                not self.worker or not self.worker.is_alive()
            ):
                self.worker = threading.Thread(
                    target=self._refresh, args=(deepcopy(self.result),), daemon=True
                )
                self.worker.start()
            return deepcopy(self.result)

    def _refresh(self, previous: dict[str, Any]) -> None:
        result = self._fetch(previous)
        with self.lock:
            self.result = result

    def _fetch(self, previous: dict[str, Any]) -> dict[str, Any]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            round_id, transfer_id = previous["round_id"], previous["transfer_id"]
            connection.request("GET", f"/receipt/{round_id}/{transfer_id}")
            response = connection.getresponse()
            if response.status == 200:
                return self._receipt(response, previous)
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
            pass
        finally:
            connection.close()
        return previous

    @staticmethod
    def _receipt(
        response: http.client.HTTPResponse, expected: dict[str, Any]
    ) -> dict[str, Any]:
        result = json.loads(response.read())
        if (
            not isinstance(result, dict)
            or result.get("state") not in ("receiving", "complete", "partial")
            or any(
                result.get(key) != expected[key]
                for key in ("round_id", "transfer_id", "task_id")
            )
        ):
            raise ValueError("PC receipt identity or state mismatch")
        return result

    def _capture(
        self,
        snapshot: dict[str, Any],
        files: list[dict[str, Any]],
        sources: dict[str, Path],
    ) -> None:
        from dogzilla_device_capture.archive import verify_export

        capture_id = snapshot["active_round"]["input_reference"]
        if not self.capture_root or not SAFE_ID.fullmatch(capture_id):
            raise ValueError(
                "capture source not configured or invalid capture identity"
            )
        directory = self.capture_root / capture_id
        if directory.resolve() != directory.absolute():
            raise ValueError("capture path not canonical")
        receipt = verify_export(directory, write_report=False)
        if receipt["round_id"] != capture_id:
            raise ValueError("capture round mismatch")
        manifest = json.loads((directory / "manifest.json").read_text())
        entries = dict(manifest["files"])
        if (
            "recording_config.json" not in entries
            or "bag/metadata.yaml" not in entries
            or not any(
                name.startswith("bag/") and name.endswith(".db3") for name in entries
            )
        ):
            raise ValueError("sealed round does not contain a recording")
        if any(not _safe_name(name) for name in entries):
            raise ValueError("unsupported capture filename")
        entries["manifest.json"] = {
            "size": (directory / "manifest.json").stat().st_size,
            "sha256": receipt["manifest_sha256"],
        }
        for relative, metadata in entries.items():
            name = "capture/" + relative
            if not _safe_name(name):
                raise ValueError("unsupported capture filename")
            files.append(
                {
                    "name": name,
                    "state": "available",
                    "size": metadata["size"],
                    "digest": metadata["sha256"],
                    "capture_round_id": capture_id,
                }
            )
            sources[name] = directory / relative


def main() -> None:
    parser = argparse.ArgumentParser(description="电脑端独立地图/录包接收器")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    serve_receiver(args.root, args.port)


if __name__ == "__main__":
    main()
