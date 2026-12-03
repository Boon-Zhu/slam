"""B-owned online Cartographer instance for one round, including failed-write retries."""

from __future__ import annotations

import math
import os
import signal
import subprocess
from pathlib import Path
from typing import final
from uuid import uuid4

from ament_index_python.packages import get_package_prefix  # type: ignore[import-untyped]
from rclpy.context import Context  # type: ignore[import-untyped]
from rclpy.executors import SingleThreadedExecutor  # type: ignore[import-untyped]
from rclpy.node import Node  # type: ignore[import-untyped]
from std_srvs.srv import Trigger  # type: ignore[import-untyped]

from dogzilla_mapping.bundle import digest, read_native
from dogzilla_mapping.save_tasks import OutcomeUnknown


@final
class RoundWorker:
    def __init__(
        self,
        round_id: str,
        directory: Path,
        *,
        timeout_s: float,
        use_sim_time: bool = False,
    ):
        if not round_id or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("round_id and positive finite worker timeout required")
        self.round_id = round_id
        self.timeout_s = timeout_s
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=False)
        self.namespace = "/mapping/round_" + uuid4().hex
        self.frozen = False
        self.on_frozen = lambda: None
        self.native_hash: str | None = None
        self.native: Path | None = None
        self.context = Context()
        self.context.init()
        self.node = Node(
            "round_coordinator",
            context=self.context,
            namespace=self.namespace,
            use_global_arguments=False,
        )
        self.executor = SingleThreadedExecutor(context=self.context)
        self.executor.add_node(self.node)
        self.freeze = self.node.create_client(Trigger, "mapping_round/freeze")
        self.write = self.node.create_client(Trigger, "mapping_round/write_frozen")
        self.log = (self.directory / "worker.log").open("ab")
        binary = (
            Path(get_package_prefix("dogzilla_mapping"))
            / "lib/dogzilla_mapping/mapping_round"
        )
        self.process: subprocess.Popen[bytes] | None = None
        try:
            self.process = subprocess.Popen(
                [
                    binary,
                    "--ros-args",
                    "-r",
                    f"__ns:={self.namespace}",
                    "-r",
                    "scan:=/scan",
                    "-p",
                    f"round_directory:={self.directory}",
                    "-p",
                    f"owner_pid:={os.getpid()}",
                    "-p",
                    f"use_sim_time:={str(use_sim_time).lower()}",
                ],
                stdout=self.log,
                stderr=subprocess.STDOUT,
            )
            if not self.freeze.wait_for_service(timeout_sec=timeout_s):
                raise RuntimeError("mapping worker startup unavailable; see worker.log")
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> RoundWorker:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(timeout=self.timeout_s)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.log.close()
        self.executor.shutdown()
        self.node.destroy_node()
        self.context.try_shutdown()

    def _trigger(self, client) -> str:
        future = client.call_async(Trigger.Request())
        self.executor.spin_until_future_complete(future, timeout_sec=self.timeout_s)
        if not future.done():
            client.remove_pending_request(future)
            raise OutcomeUnknown("mapping worker response pending")
        result = future.result()
        if result is None:
            raise OutcomeUnknown("missing mapping worker response")
        if not result.success:
            raise RuntimeError(result.message)
        return str(result.message)

    def can_retry(self, round_id: str) -> bool:
        return bool(
            round_id == self.round_id
            and self.frozen
            and self.process
            and self.process.poll() is None
        )

    def write_source(self, round_id: str) -> Path:
        if (
            self.round_id != round_id
            or self.process is None
            or self.process.poll() is not None
        ):
            raise RuntimeError("round instance unavailable")
        if not self.frozen:
            self._trigger(self.freeze)
            self.frozen = True
        self.on_frozen()
        # Preserve a damaged or partial file for diagnosis and serialize a new
        # generation from the same in-memory graph if a previous copy is lost.
        if (
            self.native
            and self.native_hash
            and self.native.is_file()
            and digest(self.native) == self.native_hash
        ):
            return self.native
        name = self._trigger(self.write)
        if not name or Path(name).name != name or not name.endswith(".pbstream"):
            raise OutcomeUnknown("invalid snapshot reference from worker")
        native = self.directory / name
        read_native(native)
        checksum = digest(native)
        if self.native_hash is not None and checksum != self.native_hash:
            self.frozen = False
            raise OutcomeUnknown("frozen source identity changed")
        self.native_hash, self.native = checksum, native
        return native
