"""Offline, read-only reconstruction of inputs available to B and C for one sealed round."""

import json
import math
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

import yaml  # type: ignore[import-untyped]

if TYPE_CHECKING:
    from dogzilla_motion_protection.clearance import Scan  # type: ignore[import-untyped]

from .archive import ArchiveError, file_sha256, inspect_bag, verify_export
from .formal_round import FORMAL_TOPICS


def messages(bag: Path, topics: tuple[str, ...]) -> Iterator[tuple[str, Any, int]]:
    from rclpy.serialization import deserialize_message  # type: ignore[import-untyped]
    from rosidl_runtime_py.utilities import get_message  # type: ignore[import-untyped]

    meta = yaml.safe_load((bag / "metadata.yaml").read_text())[
        "rosbag2_bagfile_information"
    ]
    types: dict[str, Any] = {}
    for filename in meta["relative_file_paths"]:
        uri = (bag / filename).resolve().as_uri() + "?mode=ro"
        with sqlite3.connect(uri, uri=True) as conn:
            query = (
                "SELECT t.name,t.type,m.data,m.timestamp FROM messages m JOIN topics t "
                "ON t.id=m.topic_id WHERE t.name IN ("
                + ",".join("?" for _ in topics)
                + ") ORDER BY m.timestamp,m.id"
            )
            for topic, kind, data, timestamp in conn.execute(query, topics):
                if kind not in types:
                    types[kind] = get_message(kind)
                yield topic, deserialize_message(data, types[kind]), timestamp


def mapping_result(bundle: Path | None, round_id: str) -> dict[str, Any]:
    if bundle is None:
        return {"status": "no_result_supplied"}
    manifest = json.loads((bundle / "manifest.json").read_text())
    if manifest["round_id"] != round_id:
        raise ArchiveError("B map round ID mismatch")
    for name in ("map.pbstream", "map.pgm", "map.yaml"):
        if file_sha256(bundle / name) != manifest["files"][name]:
            raise ArchiveError(f"B artifact hash mismatch: {name}")
    return {
        "status": "round_id_and_artifact_hashes_verified",
        "manifest_sha256": file_sha256(bundle / "manifest.json"),
        "task_id": manifest["task_id"],
        "readback": manifest["readback"],
        "versions": manifest["versions"],
    }


def forward_gaps(sample: "Scan", max_gap: float) -> tuple[float, Counter[str]]:
    """Complement of valid angular bins within the body-forward semicircle."""
    step = abs(sample.increment)
    counts: Counter[str] = Counter()
    if not (
        math.isfinite(sample.angle_min)
        and math.isfinite(sample.yaw)
        and 0 < step <= math.pi
        and 0 < sample.range_min < sample.range_max < math.inf
    ):
        return 180.0, Counter({"invalid_geometry": 1})
    if step > max_gap:
        counts["ray_spacing_above_limit"] = 1
    seam = math.tau - (len(sample.ranges) - 1) * step
    if seam < -step * 0.01:
        counts["seam_overlap_above_tolerance"] = 1
    elif seam > max_gap + 1e-6:
        counts["seam_uncovered_above_limit"] = 1
    half = math.pi / 2
    known = []
    for i, distance in enumerate(sample.ranges):
        angle = math.remainder(
            sample.angle_min + sample.yaw + i * sample.increment, math.tau
        )
        lo, hi = max(-half, angle - step / 2), min(half, angle + step / 2)
        if hi < lo:
            continue
        if math.isfinite(distance) and sample.range_min <= distance <= sample.range_max:
            known.append((lo, hi))
        elif distance == 0:
            counts["zero"] += 1
        elif math.isnan(distance):
            counts["nan"] += 1
        elif not math.isfinite(distance):
            counts["infinite"] += 1
        else:
            counts["out_of_range"] += 1
    last, gap = -half, 0.0
    for lo, hi in sorted(known):
        gap = max(gap, lo - last)
        last = max(last, hi)
    return round(math.degrees(max(gap, half - last)), 5), counts


def serial_report(bag: Path) -> dict[str, Any]:
    """Correlate A evidence with independent recorded protocol traffic by both IDs."""
    feedback: Counter[str] = Counter()
    sessions: Counter[str] = Counter()
    disabled: Counter[str] = Counter()
    chunks: dict[str, Counter[str]] = defaultdict(Counter)
    byte_counts: dict[str, Counter[str]] = defaultdict(Counter)
    commands: set[tuple[str, str]] = set()
    receipts: dict[tuple[str, str], set[tuple[int, ...]]] = defaultdict(set)
    local_stops: dict[tuple[str, str], set[tuple[int, ...]]] = defaultdict(set)
    observed_writes: dict[tuple[str, str], set[tuple[int, ...]]] = defaultdict(set)
    for topic, msg, _ in messages(
        bag, ("/motion/command", "/motion/stop", "/motion/receipt")
    ):
        key = (
            str(UUID(bytes=bytes(msg.session.session_id.uuid))),
            str(UUID(bytes=bytes(msg.command_id.uuid))),
        )
        if topic == "/motion/receipt":
            writes = {
                (w.axis, w.outcome, w.expected_bytes, w.written_bytes)
                for w in msg.writes
            }
            receipts[key].update(writes)
            if msg.device_initiated and msg.stop_scope == 5:
                local_stops[key].update(writes)
        else:
            commands.add(key)
    axes: Counter[str] = Counter()
    backends: Counter[str] = Counter()
    outcomes: Counter[int] = Counter()
    for topic, msg, _ in messages(
        bag, ("/capture/device/events", "/capture/device/feedback")
    ):
        for chunk in msg.chunks:
            chunks[topic][chunk.op] += 1
            byte_counts[topic][chunk.op] += len(chunk.data)
        if topic == "/capture/device/feedback":
            feedback[msg.method + (":valid" if msg.valid else ":invalid")] += 1
            sessions[msg.session_id or "unbound"] += 1
        elif msg.kind == "FEEDBACK_DISABLED":
            disabled[msg.detail] += 1
        elif msg.kind == "AXIS_WRITE":
            axes["total_events"] += 1
            try:
                info = json.loads(msg.detail)
                write = tuple(
                    info[k]
                    for k in ("axis", "outcome", "expected_bytes", "written_bytes")
                )
                backend = info["backend"]
                if not all(type(v) is int for v in write) or not isinstance(
                    backend, str
                ):
                    raise ValueError("invalid axis record")
            except (KeyError, ValueError, TypeError):
                axes["malformed_detail"] += 1
                continue
            key = (msg.session_id, msg.request_id)
            observed_writes[key].add(write)
            if write in local_stops.get(key, set()):
                axes["matched_device_stop"] += 1
            elif key in commands:
                axes["matched_command"] += 1
            else:
                axes["no_matching_command"] += 1
            axes[
                "matched_receipt_axis"
                if write in receipts.get(key, set())
                else "no_matching_receipt_axis"
            ] += 1
            backends[backend] += 1
            outcomes[write[1]] += 1
            if write[3] < 0:
                axes["unknown_written_count"] += 1
            if backend == "vendor":
                observed = [c for c in msg.chunks if c.op == "write"]
                if observed:
                    axes["vendor_events_with_write_chunk"] += 1
                    axes["observed_vendor_tx_bytes"] += sum(
                        len(c.data) for c in observed
                    )
    axes["missing_axis_write_events"] = 0
    axes["missing_device_stop_axis_write_events"] = 0
    for key, receipt_writes in receipts.items():
        # NOT_ATTEMPTED is a receipt entry, but never produces a raw write event.
        missing = {
            write for write in receipt_writes - observed_writes[key] if write[1] != 0
        }
        axes["missing_axis_write_events"] += len(missing)
        axes["missing_device_stop_axis_write_events"] += len(missing & local_stops[key])
    return {
        "feedback": dict(feedback),
        "feedback_sessions": dict(sessions),
        "feedback_disabled": dict(disabled),
        "axis_writes": {
            **axes,
            "events_by_backend": dict(backends),
            "events_by_outcome_code": dict(outcomes),
        },
        "serial_evidence": {
            topic: {
                "chunks_by_operation": dict(chunks[topic]),
                "bytes_by_operation": dict(byte_counts[topic]),
            }
            for topic in ("/capture/device/events", "/capture/device/feedback")
        },
    }


def consume(directory: Path, max_gap: float, bundle: Path | None) -> dict[str, Any]:
    from dogzilla_motion_protection.clearance import Scan
    from rclpy.duration import Duration  # type: ignore[import-untyped]
    from rclpy.time import Time  # type: ignore[import-untyped]
    from tf2_ros import Buffer, TransformException  # type: ignore[import-untyped]

    if not math.isfinite(max_gap) or not 0 < max_gap <= math.pi:
        raise ValueError("max-ray-gap-rad must be in (0, pi]")
    receipt = verify_export(directory, write_report=False)
    bag = directory / "bag"
    inspection = inspect_bag(bag, list(FORMAL_TOPICS))
    if not inspection["readable"]:
        raise ArchiveError(str(inspection["errors"]))
    meta = yaml.safe_load((bag / "metadata.yaml").read_text())[
        "rosbag2_bagfile_information"
    ]
    # The full round stays in the offline cache, including late-arriving TF.
    buffer = Buffer(
        cache_time=Duration(nanoseconds=meta["duration"]["nanoseconds"] + 10**9)
    )
    parents: dict[str, set[tuple[str, str]]] = defaultdict(set)
    static_values: dict[tuple[str, str], Any] = {}
    conflicts = set()
    for topic, msg, _ in messages(bag, ("/tf", "/tf_static")):
        for transform in msg.transforms:
            edge = (transform.header.frame_id, transform.child_frame_id)
            parents[edge[1]].add((edge[0], topic))
            if topic == "/tf_static":
                if edge in static_values and static_values[edge] != transform.transform:
                    conflicts.add(edge[1])
                static_values[edge] = transform.transform
                buffer.set_transform_static(transform, "bag")
            else:
                buffer.set_transform(transform, "bag")
    conflicts.update(child for child, sources in parents.items() if len(sources) != 1)

    def observed_ancestry(frame: str) -> set[str]:
        seen: set[str] = set()
        while frame not in seen:
            seen.add(frame)
            if frame in conflicts or frame not in parents:
                break
            frame = next(iter(parents[frame]))[0]
        return seen

    base_ancestry = observed_ancestry("base_link")
    health_headers = set()
    health_reasons: Counter[str] = Counter()
    for _, msg, _ in messages(bag, ("/motion/radar_health",)):
        health_reasons[msg.reason] += 1
        if msg.has_scan:
            health_headers.add(
                (
                    msg.scan_header.frame_id,
                    Time.from_msg(msg.scan_header.stamp).nanoseconds,
                )
            )
    tf_counts: Counter[str] = Counter()
    c_counts: Counter[str] = Counter()
    arcs = []
    forward_reasons: Counter[str] = Counter()
    forward_rays: Counter[str] = Counter()
    for _, msg, _ in messages(bag, ("/scan",)):
        stamp = Time.from_msg(msg.header.stamp)
        frame = msg.header.frame_id
        if stamp.nanoseconds <= 0 or not frame:
            tf_counts["invalid_header"] += 1
            continue
        if (frame, stamp.nanoseconds) in health_headers:
            c_counts["matching_health_header"] += 1
        try:
            rotation = buffer.lookup_transform_core(
                "base_link", frame, stamp
            ).transform.rotation
        except TransformException:
            tf_counts["missing_at_stamp"] += 1
            continue
        tf_counts["available"] += 1
        if not base_ancestry.intersection(observed_ancestry(frame)):
            # No chain joining these two frames without crossing a conflicting child.
            c_counts["ambiguous_tf_graph"] += 1
            continue
        if (
            abs(rotation.x) > 1e-5
            or abs(rotation.y) > 1e-5
            or not math.isclose(rotation.z**2 + rotation.w**2, 1.0, abs_tol=1e-5)
        ):
            c_counts["nonplanar_tf"] += 1
            continue
        sample = Scan(
            stamp.nanoseconds,
            frame,
            msg.angle_min,
            msg.angle_increment,
            msg.range_min,
            msg.range_max,
            msg.ranges,
            2 * math.atan2(rotation.z, rotation.w),
        )
        c_counts["scan_inputs"] += 1
        arc, reasons = forward_gaps(sample, max_gap)
        arcs.append(arc)
        forward_reasons.update(reasons.keys())
        forward_rays.update(
            {
                key: value
                for key, value in reasons.items()
                if key in {"zero", "nan", "infinite", "out_of_range"}
            }
        )
        for name, direction in (
            ("full_circle", None),
            ("forward", 0.0),
            ("rear", math.pi),
        ):
            _, known = sample.minimum(direction, max_gap)
            c_counts[name + ("_known" if known else "_unknown")] += 1

    graph_samples = []
    if (directory / "tf_graph.jsonl").exists():
        graph_samples = [
            json.loads(line)
            for line in (directory / "tf_graph.jsonl").read_text().splitlines()
        ]
    else:
        for probe in sorted(directory.glob("*_probe-*.json")):
            data = json.loads(probe.read_text())
            graph_samples.append(
                {
                    "wall_ns": data.get("wall_ns"),
                    "topics": {
                        entry["topic"]: entry["publishers"]
                        for entry in data.get("discovered_topics", [])
                        if entry["topic"] in ("/tf", "/tf_static")
                    },
                }
            )
    graph_samples.sort(key=lambda row: row.get("wall_ns") or 0)
    publisher_evidence = {}
    for child, sources in parents.items():
        for parent, topic in sources:
            observations = [sample["topics"].get(topic, []) for sample in graph_samples]
            endpoints = {
                ep.get("gid", ep.get("endpoint_gid", ep["node"]))
                for snapshot in observations
                for ep in snapshot
            }
            status = "no_graph_evidence"
            if endpoints:
                status = (
                    "one_endpoint_in_observed_snapshots"
                    if len(endpoints) == 1
                    and all(len(snapshot) == 1 for snapshot in observations)
                    else "publisher_identity_unresolved"
                )
            if status == "one_endpoint_in_observed_snapshots" and not all(
                ep.get("gid") or ep.get("endpoint_gid")
                for snapshot in observations
                for ep in snapshot
            ):
                status = "one_node_name_in_observed_snapshots"
            publisher_evidence[f"{parent} -> {child} on {topic}"] = status
    arcs.sort()
    quantiles = (
        {
            key: arcs[max(0, math.ceil(len(arcs) * fraction) - 1)]
            for key, fraction in (
                ("min", 0),
                ("median", 0.5),
                ("p95", 0.95),
                ("max", 1),
            )
        }
        if arcs
        else {}
    )
    platform_file = directory / "platform.json"
    deploy_file = directory / "deployment.json"
    deployment = json.loads(deploy_file.read_text()) if deploy_file.exists() else {}
    source_counts = {
        kind: sum(
            item["count"]
            for item in inspection["topics"].values()
            if item["type"] == kind
        )
        for kind in (
            "sensor_msgs/msg/LaserScan",
            "sensor_msgs/msg/Image",
            "sensor_msgs/msg/Imu",
            "nav_msgs/msg/Odometry",
            "nav_msgs/msg/OccupancyGrid",
            "dogzilla_capture_interfaces/msg/Feedback",
        )
    }
    scan_count = inspection["topics"].get("/scan", {}).get("count", 0)
    mapping = mapping_result(bundle, receipt["round_id"])
    return {
        "analysis_completed": True,
        "field_acceptance": "not_evaluated",
        "completeness": {
            "all_listed_topics_have_messages": not inspection["missing_topics"],
            "all_scan_time_transforms_unambiguous": (
                scan_count > 0
                and tf_counts["available"] == scan_count
                and not c_counts["ambiguous_tf_graph"]
            ),
            "all_scan_headers_have_health": scan_count > 0
            and c_counts["matching_health_header"] == scan_count,
            "full_circle_known_frames": c_counts["full_circle_known"],
            "forward_known_frames": c_counts["forward_known"],
            "mapping_result_attached": bundle is not None,
            "per_message_tf_publisher_proven": False,
        },
        "data_counts_by_type": source_counts,
        "round_id": receipt["round_id"],
        "manifest_sha256": receipt["manifest_sha256"],
        "inspection": inspection,
        **serial_report(bag),
        "health_reasons": dict(health_reasons),
        "platform": json.loads(platform_file.read_text())
        if platform_file.exists()
        else None,
        "historical_deployment": {
            k: deployment.get(k) for k in ("platform", "python", "environment")
        }
        if deployment
        else None,
        "scan_time_tf": {
            **tf_counts,
            "conflicting_children": sorted(conflicts),
            "edges": {child: sorted(values) for child, values in parents.items()},
            "publisher_graph_samples": graph_samples,
            "publisher_evidence": publisher_evidence,
            "per_message_publisher_identity": "unavailable",
        },
        "protection": {
            "consumer": "dogzilla_motion_protection.clearance.Scan.minimum",
            "max_ray_gap_rad": max_gap,
            "forward_unknown_arc_deg": quantiles,
            "forward_frames_by_reason": dict(forward_reasons),
            "forward_invalid_rays": dict(forward_rays),
            **c_counts,
        },
        "mapping": mapping,
    }
