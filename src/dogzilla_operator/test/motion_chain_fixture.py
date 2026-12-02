"""Loopback test environment for the installed D, C and mock A processes."""

import math
import re
import signal
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import rclpy
from ament_index_python.packages import get_package_prefix
from dogzilla_interfaces.msg import (
    MotionCapabilities,
    MotionCommand,
    MotionReceipt,
    OperationInput,
    RadarHealth,
)
from dogzilla_operator.operator_cli import OperatorClient
from geometry_msgs.msg import TransformStamped
from rclpy.executors import SingleThreadedExecutor
from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
from sensor_msgs.msg import LaserScan
from tf2_ros import StaticTransformBroadcaster


def until(check, timeout=6):
    end = monotonic() + timeout
    while True:
        value = check()
        if value:
            return value
        if monotonic() >= end:
            raise AssertionError(f"Timed out waiting for {check}")
        sleep(0.01)


# Synthetic margins for loopback DDS and test scheduling.
PROTECTION = {
    "challenge_period_ms": 40,
    "challenge_window_ms": 650,
    "peer_timeout_ms": 1000,
    "type_change_pause_ms": 50,
    "recovery_settle_ms": 50,
    "radar_permission_ms": 2000,
    "tread_max_duration_ms": 600,
    "scan_max_age_ms": 900,
    "radar_recovery_ms": 40,
    "clock_margin_ms": 1,
    "rear_stop_m": 0.25,
    "rear_resume_m": 0.35,
    "turn_stop_m": 0.5,
    "turn_resume_m": 0.6,
    "translation_stop_m": 0.65,
    "tread_envelope_m": 0.15,
    "tread_drift_m": 0.08,
    "max_ray_gap_rad": 0.03,
}
DEVICE = {
    "backend": "mock",
    "challenge_period_ms": 80,
    "challenge_window_ms": 650,
    "peer_timeout_ms": 900,
    "clock_margin_ms": 1,
    "max_segment_ms": 10000,
    "ready_profiles": "forward_low,tread_low",
}


class Chain:
    def __init__(self, tmp):
        self.tmp = tmp
        self.ns = "/chain_" + uuid4().hex
        self.url = ""
        self.processes = []
        self.node = rclpy.create_node("fixture", namespace=self.ns)
        self.executor = SingleThreadedExecutor()
        self.executor.add_node(self.node)
        self.epoch = None
        self.sequence = 0
        self.rear = False
        self.front = False
        self.paused = set()
        self.messages = {}
        self.outputs = {}
        latest = QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT)
        durable = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        # DDS relays allow cutting one direction while all other links stay live.
        for key, msg, qos in [
            ("input", OperationInput, latest),
            ("command", MotionCommand, latest),
            ("stop", MotionCommand, 10),
            ("capabilities", MotionCapabilities, durable),
        ]:
            self.messages[key] = []
            pub = self.node.create_publisher(msg, "relay/" + key, qos)
            self.outputs[key] = pub

            def forward(value, key=key, pub=pub):
                self.messages[key].append(value)
                if key == "capabilities":
                    self.epoch = value.device_epoch
                if key not in self.paused:
                    pub.publish(value)

            self.node.create_subscription(msg, "motion/" + key, forward, qos)
        self.messages["receipt"] = []
        self.node.create_subscription(
            MotionReceipt, "motion/receipt", self.messages["receipt"].append, 32
        )
        self.scan_pub = self.node.create_publisher(LaserScan, "scan", latest)
        self.radar_pub = self.node.create_publisher(
            RadarHealth, "motion/radar_health", latest
        )
        self.frame = "laser_" + uuid4().hex
        tf = TransformStamped()
        tf.header.frame_id = "base_link"
        tf.child_frame_id = self.frame
        tf.header.stamp = self.node.get_clock().now().to_msg()
        tf.transform.rotation.w = 1.0
        self.broadcaster = StaticTransformBroadcaster(self.node)
        self.broadcaster.sendTransform(tf)
        self.node.create_timer(0.05, self.scan)
        self.worker = Thread(target=self.executor.spin)
        self.worker.start()

    def scan(self):
        if self.epoch is None:
            return
        msg = LaserScan()
        msg.header.frame_id = self.frame
        msg.header.stamp = self.node.get_clock().now().to_msg()
        msg.angle_min = -math.pi
        msg.angle_increment = math.pi / 180
        msg.angle_max = msg.angle_min + 359 * msg.angle_increment
        msg.range_min, msg.range_max = 0.05, 8.0
        msg.ranges = [2.0] * 360
        if self.rear:
            msg.ranges[0] = 0.12
        if self.front:
            msg.ranges[180] = 0.10
        self.sequence += 1
        self.scan_pub.publish(msg)
        self.radar_pub.publish(
            RadarHealth(
                device_epoch=self.epoch,
                sequence=self.sequence,
                health=RadarHealth.HEALTHY,
                has_scan=True,
                scan_header=msg.header,
            )
        )

    def start(self, package, executable, ns, args=(), parameters=None, remaps=()):
        binary = Path(get_package_prefix(package)) / "lib" / package / executable
        command = [str(binary), *args, "--ros-args", "-r", "__ns:=" + ns]
        for key, value in (parameters or {}).items():
            command += ["-p", f"{key}:={value}"]
        for name in remaps:
            command += ["-r", name]
        path = self.tmp / (executable + ".log")
        with path.open("w") as log:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)
        self.processes.append((process, path))
        return path

    def boot(self, claim=True):
        self.start(
            "dogzilla_device_motion",
            "motion_device",
            self.ns + "/motion",
            parameters=DEVICE,
            remaps=(
                "command:=" + self.ns + "/relay/command",
                "stop:=" + self.ns + "/relay/stop",
            ),
        )
        self.start(
            "dogzilla_motion_protection",
            "motion_protection",
            self.ns,
            parameters=PROTECTION,
            remaps=("motion/input:=relay/input",),
        )
        path = self.start(
            "dogzilla_operator",
            "operator_session",
            self.ns,
            args=(
                "--port",
                "0",
                "--input-window-ms",
                "1200",
                "--cli-max-duration-ms",
                "2500",
                "--source-timeout-ms",
                "1100",
                "--timing-margin-ms",
                "1",
                "--status-timeout-ms",
                "400",
                "--service-retry-ms",
                "500",
            ),
            remaps=("motion/capabilities:=relay/capabilities",),
        )
        match = until(
            lambda: re.search(r"D ROS (http://127.0.0.1:\d+)", path.read_text())
        )
        self.url = match.group(1)
        self.client = OperatorClient(self.url)
        self.client.connect("browser")
        if claim:
            until(lambda: self.client.call("claim")["ok"])
            self.wait_status(lambda s: s["ready"] and not s["alerts"])

    def close(self):
        for process, _ in self.processes:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
        failures = []
        for process, path in self.processes:
            try:
                process.wait(timeout=4)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            if process.returncode not in (0, -signal.SIGINT):
                failures.append(
                    f"{path.name} ({process.returncode}): {path.read_text()}"
                )
        self.executor.shutdown()
        self.worker.join()
        self.node.destroy_node()
        if failures:
            raise AssertionError("\n".join(failures))

    def wait_status(self, condition, timeout=6):
        last = {}

        def read():
            nonlocal last
            last = self.client.call("status")
            return last if condition(last) else None

        try:
            return until(read, timeout)
        except AssertionError:
            raise AssertionError(f"D status: {last}") from None

    def input(self, translation=""):
        challenge = self.client.call("challenge")
        return self.client.call(
            "input",
            challenge=challenge["challenge"],
            translation=translation,
            remaining_ms=challenge["window_ms"],
        )


if __name__ == "__main__":
    rclpy.init(args=[])
    with TemporaryDirectory() as logs:
        chain = Chain(Path(logs))
        try:
            chain.boot(claim=False)
            print(f"D {chain.url}, ROS {chain.ns}, logs {logs}", flush=True)
            while True:
                scene = input("clear / front / rear / quit > ").strip()
                if scene == "quit":
                    break
                if scene in ("clear", "front", "rear"):
                    chain.front, chain.rear = scene == "front", scene == "rear"
        except (EOFError, KeyboardInterrupt):
            pass
        finally:
            chain.close()
            rclpy.try_shutdown()
