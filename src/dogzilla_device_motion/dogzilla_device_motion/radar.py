"""Scan-derived A health. One instance lives for the lifetime of the UART owner's epoch."""

import math
import os
import select
from time import monotonic_ns

from dogzilla_interfaces.msg import RadarHealth  # type: ignore[import-untyped]
from rclpy.clock import Clock, ClockType  # type: ignore[import-untyped]
from rclpy.node import Node  # type: ignore[import-untyped]
from rclpy.qos import QoSProfile  # type: ignore[import-untyped]
from sensor_msgs.msg import LaserScan  # type: ignore[import-untyped]
from unique_identifier_msgs.msg import UUID  # type: ignore[import-untyped]

from .execution import new_id
from .settings import Settings


class RadarMonitor:
    def __init__(self, node: Node, settings: Settings, qos: QoSProfile) -> None:
        self.node = node
        self.cfg = settings
        self.epoch: UUID | None = None
        self.sequence = 0
        self.fault_id = UUID()
        self.reason = ""
        self.scan: LaserScan | None = None
        self.received_ns = 0
        self.driver_fd: int | None = None
        # A process handle stays attached to this instance across numeric PID reuse.
        if settings.radar_driver_pid:
            self.driver_fd = os.pidfd_open(settings.radar_driver_pid)
        self.periodic = node.create_publisher(RadarHealth, "radar_health", qos)
        node.create_subscription(LaserScan, "/scan", self.receive, qos)
        node.create_timer(
            max(1, settings.radar_period_ms or 1000) / 1000,
            self.publish,
            clock=Clock(clock_type=ClockType.STEADY_TIME),
        )

    def close(self) -> None:
        if self.driver_fd is not None:
            os.close(self.driver_fd)
            self.driver_fd = None

    def receive(self, msg: LaserScan) -> None:
        self.scan = msg
        self.received_ns = monotonic_ns()
        self.publish()

    def publish(self) -> None:
        if self.epoch is None:
            return
        self.sequence += 1
        report = RadarHealth(device_epoch=self.epoch, sequence=self.sequence)
        scan = self.scan
        if scan is not None:
            report.scan_header = scan.header
            report.has_scan = True
        reason = self.evaluate(report)
        if reason == "OK":
            report.health = RadarHealth.HEALTHY
            self.fault_id = UUID()
        elif reason == "UNCONFIGURED":
            report.health = RadarHealth.UNKNOWN
            self.fault_id = UUID()
        else:
            report.health = RadarHealth.FAULT
            report.fault_class = reason
            if reason != self.reason:
                self.fault_id = new_id()
        self.reason = report.reason = reason
        report.fault_id = self.fault_id
        self.periodic.publish(report)

    def evaluate(self, report: RadarHealth) -> str:
        coverage = self.coverage(report) if self.scan is not None else False
        if self.driver_fd is not None and select.select([self.driver_fd], [], [], 0)[0]:
            return "DRIVER_EXIT"
        if not (
            self.cfg.radar_max_age_ms
            and self.cfg.radar_period_ms
            and self.cfg.radar_max_invalid_arc_rad
        ):
            return "UNCONFIGURED"
        scan = self.scan
        if scan is None:
            return "NO_SCAN"
        stamp = scan.header.stamp.sec * 10**9 + scan.header.stamp.nanosec
        limit = self.cfg.radar_max_age_ms * 10**6
        if (
            stamp <= 0
            or not 0 <= self.node.get_clock().now().nanoseconds - stamp < limit
            or monotonic_ns() - self.received_ns >= limit
        ):
            return "STALE_SCAN"
        return "OK" if coverage else "COVERAGE_INVALID"

    def coverage(self, report: RadarHealth) -> bool:
        scan = self.scan
        assert scan is not None
        step = abs(float(scan.angle_increment))
        n = len(scan.ranges)
        first = previous = -1
        intervals = 0
        for index, r in enumerate(scan.ranges):
            if r == 0:
                report.zero_rays += 1
            elif math.isnan(r):
                report.nan_rays += 1
            elif math.isfinite(r) and scan.range_min <= r <= scan.range_max:
                report.valid_rays += 1
                if first < 0:
                    first = index
                else:
                    intervals = max(intervals, index - previous - 1)
                previous = index
            else:
                report.other_invalid_rays += 1
        if (
            not scan.header.frame_id
            or n < 2
            or not 0 < step <= math.pi
            or not all(
                math.isfinite(v)
                for v in (
                    scan.angle_min,
                    scan.angle_max,
                    scan.range_min,
                    scan.range_max,
                )
            )
            or not 0 < scan.range_min < scan.range_max
            or abs((scan.angle_max - scan.angle_min) - (n - 1) * scan.angle_increment)
            > step * 1.01
            or (n - 1) * step > math.tau + 1e-5
            or first < 0
        ):
            report.max_invalid_arc_rad = math.tau
            return False
        gap = max(intervals * step, math.tau - (previous - first + 1) * step)
        report.max_invalid_arc_rad = gap
        return max(step, gap) <= self.cfg.radar_max_invalid_arc_rad
