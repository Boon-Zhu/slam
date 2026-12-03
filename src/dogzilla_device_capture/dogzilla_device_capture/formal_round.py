"""Foreground, subscription-only capture of an independently managed formal chain."""

import math
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .archive import inspect_bag, seal_round
from .recording import atomic_json, discover_topics, record

# Subscriptions also cover publishers which appear after discovery.
MOTION_TYPES = {
    "capabilities": "MotionCapabilities",
    "status": "MotionStatus",
    "input_challenge": "MotionChallenge",
    "confirmation_challenge": "MotionChallenge",
    "command_challenge": "MotionChallenge",
    "input": "OperationInput",
    "command": "MotionCommand",
    "stop": "MotionCommand",
    "receipt": "MotionReceipt",
    "radar_health": "RadarHealth",
}
FORMAL_TOPICS = {
    "/scan": "sensor_msgs/msg/LaserScan",
    "/tf": "tf2_msgs/msg/TFMessage",
    "/tf_static": "tf2_msgs/msg/TFMessage",
    "/camera/image_raw": "sensor_msgs/msg/Image",
    "/capture/device/events": "dogzilla_capture_interfaces/msg/CaptureEvent",
    "/capture/device/feedback": "dogzilla_capture_interfaces/msg/Feedback",
    **{"/motion/" + k: "dogzilla_interfaces/msg/" + v for k, v in MOTION_TYPES.items()},
}
DEPENDENCIES = (
    "rclpy",
    "rosbag2-py",
    "rosbag2-storage-default-plugins",
    "tf2-ros-py",
    "sensor-msgs",
    "cartographer-ros",
)


def prepare_sources(node: Any, directory: Path, stale: float) -> dict[str, Any]:
    graph = discover_topics(node)
    atomic_json(directory / "graph.json", graph)
    if any(
        "dogzilla_capture_interfaces/srv/SubmitMotion" in types
        for _, types in node.get_service_names_and_types()
    ):
        raise ValueError("legacy motion service discovered in formal capture domain")
    sources: dict[str, dict[str, object]] = {
        topic: {
            "topic": topic,
            "type": kind,
            "latched": topic
            in {"/tf_static", "/motion/capabilities", "/motion/status"},
            "reliability": "reliable"
            if topic
            in {
                "/motion/status",
                "/motion/capabilities",
                "/motion/stop",
                "/motion/receipt",
                "/capture/device/events",
                "/capture/device/feedback",
            }
            else "best_effort",
            "stale_after_sec": stale,
            "require_message": topic
            in {
                "/scan",
                "/motion/radar_health",
                "/motion/status",
                "/motion/capabilities",
                "/tf_static",
            },
            "required": topic
            not in {"/camera/image_raw", "/tf", "/capture/device/feedback"},
        }
        for topic, kind in FORMAL_TOPICS.items()
    }
    for item in graph:
        name = str(item["topic"])
        kind = item["type"]
        if not kind or (name in sources and sources[name]["type"] != kind):
            raise ValueError(f"conflicting ROS types for {name}")
        sources.setdefault(
            name,
            {
                "topic": name,
                "type": kind,
                "require_message": False,
                "required": False,
                "stale_after_sec": stale,
            },
        ).update(latched=item["latched"], reliability=item["reliability"])
    config = {"sources": list(sources.values()), "formal_observer": True}
    atomic_json(directory / "recording_config.json", config)
    return config


def observe(
    root: Path,
    round_id: str,
    minimum: int,
    discovery: float,
    stale: float,
    synthetic: bool,
) -> dict[str, Any]:
    import rclpy  # type: ignore[import-untyped]

    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", round_id)
        or round_id == "current"
    ):
        raise ValueError("invalid round ID")
    if minimum <= 0 or not all(math.isfinite(x) and x > 0 for x in (discovery, stale)):
        raise ValueError("positive storage budget and timing required")
    root.mkdir(parents=True, exist_ok=True)
    directory = root / round_id
    directory.mkdir()
    state: dict[str, Any] = {
        "round_id": round_id,
        "mode": "formal_observer",
        "synthetic": synthetic,
        "state": "preparing",
        "pid": os.getpid(),
        "created_ns": time.time_ns(),
    }
    atomic_json(directory / "round.json", state)
    try:
        distro = os.environ.get("ROS_DISTRO", "")
        dependencies = {}
        for name in DEPENDENCIES:
            pkg = "ros-" + distro + "-" + name
            dep = subprocess.run(
                ["dpkg-query", "-W", "-f", "${db:Status-Abbrev} ${Version}", pkg],
                text=True,
                capture_output=True,
                check=False,
            )
            dependencies[pkg] = dep.stdout.strip() if dep.returncode == 0 else None
        free = shutil.disk_usage(directory).free
        atomic_json(
            directory / "platform.json",
            {
                "architecture": platform.machine(),
                "ros_distro": distro,
                "python": platform.python_version(),
                "dependencies": dependencies,
                "storage_path": str(directory),
                "free_bytes": free,
                "minimum_free_bytes": minimum,
                "os_release": platform.freedesktop_os_release(),
            },
        )
        if free < minimum:
            raise RuntimeError("insufficient free bytes")
        rclpy.init(args=[])
        node = rclpy.create_node("formal_round_discovery")
        try:
            deadline = time.monotonic() + discovery
            while time.monotonic() < deadline:
                rclpy.spin_once(node, timeout_sec=min(0.1, deadline - time.monotonic()))
            config = prepare_sources(node, directory, stale)
        finally:
            node.destroy_node()
            rclpy.try_shutdown()
        state["state"] = "recording_requested"
        atomic_json(directory / "round.json", state)
        code = record(config, directory / "bag", directory / "recorder_health.json")
        check = inspect_bag(directory / "bag", list(FORMAL_TOPICS))
        atomic_json(directory / "bag_check.json", check)
        if code or not check["readable"] or not check["message_count"]:
            raise RuntimeError("bag write or readback failed")
        state.update(state="finished", missing_topics=check["missing_topics"])
    except Exception as exc:
        state.update(state="failed", error=str(exc))
        raise
    finally:
        state["finished_ns"] = time.time_ns()
        atomic_json(directory / "round.json", state)
        if state["state"] in {"finished", "failed"}:
            seal_round(directory)
    return state
