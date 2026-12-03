import argparse
import logging
import shutil
import signal
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Event, Thread
from time import monotonic_ns
from typing import Any

from .observation import ObservationFeed
from .rtmp import RtmpReceiver
from .server import create_server
from .session import OperatorSession
from .simulation import SimulatedProtection


def install_timers(
    node: Any,
    watchdog: Callable[[], None],
    retry_service: Callable[[], None],
    window_ms: int,
    source_ms: int,
    retry_ms: int,
) -> None:
    from rclpy.clock import Clock, ClockType

    clock = Clock(clock_type=ClockType.STEADY_TIME)
    node.create_timer(
        min(retry_ms, window_ms, source_ms) / 4000, retry_service, clock=clock
    )
    node.create_timer(min(window_ms, source_ms) / 4000, watchdog, clock=clock)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="DOGZILLA D 操作入口")
    parser.add_argument(
        "--simulate", action="store_true", help="使用内存 C/A；不会连接 ROS"
    )
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--mapping-ledger", type=Path)
    parser.add_argument("--capture-root", type=Path)
    parser.add_argument(
        "--receiver-port", type=int, help="电脑接收器的本机/SSH 反向隧道端口"
    )
    parser.add_argument("--input-window-ms", type=int)
    parser.add_argument("--source-timeout-ms", type=int)
    parser.add_argument("--timing-margin-ms", type=int)
    parser.add_argument("--status-timeout-ms", type=int)
    parser.add_argument("--service-retry-ms", type=int)
    parser.add_argument("--cli-max-duration-ms", type=int)
    parser.add_argument("--rtmp-listen", help="本机接收俯视相机发布的 RTMP URL")
    parser.add_argument(
        "--capture-delay-ms", type=int, help="已验证的拍摄到 D 解码接收的最坏延迟上界"
    )
    parser.add_argument("--image-max-age-ms", type=int, help="现场确定的画面最长有效期")
    args, ros_args = parser.parse_known_args(argv)
    if args.receiver_port is not None and (
        not 0 < args.receiver_port <= 65535
        or not args.mapping_ledger
        or not args.capture_root
        or args.simulate
    ):
        parser.error(
            "receiver requires real mapping configuration and valid loopback port"
        )
    logging.basicConfig(level=logging.INFO)
    timing = [
        args.input_window_ms,
        args.source_timeout_ms,
        args.timing_margin_ms,
        args.status_timeout_ms,
        args.service_retry_ms,
    ]
    if args.simulate:
        timing = [
            value if value is not None else fake
            for value, fake in zip(timing, [500, 500, 2, 1000, 500])
        ]
        if ros_args:
            parser.error("unexpected simulation arguments")
    if any(value is None or value <= 0 for value in timing):
        parser.error(
            "supply positive input-window, source-timeout, timing-margin, status-timeout and service-retry (ms)"
        )
    window, source, margin, status, retry = timing
    cli_max = args.cli_max_duration_ms
    if cli_max is None:
        cli_max = 1000 if args.simulate else 0
    if margin >= min(window, source):
        parser.error("timing margin exhausts input lifetime")
    ros: Any = None
    node: Any = None
    images = None
    receiver = None
    if any(
        value is not None
        for value in (args.rtmp_listen, args.capture_delay_ms, args.image_max_age_ms)
    ):
        try:
            if (
                not args.rtmp_listen
                or args.capture_delay_ms is None
                or args.image_max_age_ms is None
            ):
                raise ValueError(
                    "supply --rtmp-listen, --capture-delay-ms and --image-max-age-ms"
                )
            if shutil.which("ffmpeg") is None:
                raise ValueError("FFmpeg absent on receiving workstation")
            images = ObservationFeed(
                monotonic_ns, args.capture_delay_ms, args.image_max_age_ms
            )
            receiver = RtmpReceiver(args.rtmp_listen, images)
        except ValueError as exc:
            images = None
            logging.getLogger(__name__).warning("RTMP observation disabled: %s", exc)
    if args.simulate:
        link = SimulatedProtection()
        session = OperatorSession(
            link, monotonic_ns, window, source, margin, cli_max, images
        )
    else:
        import rclpy
        from rclpy.signals import SignalHandlerOptions

        from .ros_link import RosProtection

        ros = rclpy
        # Leave the context valid while Python unwinds an interrupted DDS callback.
        ros.init(args=ros_args, signal_handler_options=SignalHandlerOptions.NO)
        node = ros.create_node("operator_session")
        protected = RosProtection(node, status, retry)
        session = OperatorSession(
            protected, monotonic_ns, window, source, margin, cli_max, images
        )
        if args.mapping_ledger or args.capture_root:
            if not args.mapping_ledger or not args.capture_root:
                parser.error("mapping ledger and capture root must both be supplied")
            from .mapping import MappingFlow
            from .mapping_ros import RosMapping

            from .transfer import TransferCoordinator

            transfer = (
                TransferCoordinator(args.receiver_port, args.capture_root)
                if args.receiver_port
                else None
            )
            session.mapping = MappingFlow(
                RosMapping(node, status, retry),
                args.mapping_ledger,
                args.capture_root,
                transfer=transfer,
            )
        protected.attach(session)
        install_timers(
            node, session.tick, protected.service_tick, window, source, retry
        )
    http = create_server(session, args.port)
    http_thread = Thread(target=http.serve_forever, daemon=True)
    http_thread.start()
    if receiver is not None:
        receiver.start()
    print(
        f"D {'SIMULATED' if args.simulate else 'ROS'} http://127.0.0.1:{http.server_port}",
        flush=True,
    )
    stopping = Event()
    previous = {
        sig: signal.signal(sig, lambda _sig, _frame: stopping.set())
        for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        if ros:
            from rclpy.executors import (
                ExternalShutdownException,
                SingleThreadedExecutor,
            )

            executor = SingleThreadedExecutor()
            executor.add_node(node)
            try:
                while ros.ok() and not stopping.is_set():
                    executor.spin_once(timeout_sec=0.05)
            except ExternalShutdownException:
                pass
            finally:
                executor.shutdown()
        else:
            while http_thread.is_alive() and not stopping.is_set():
                http_thread.join(timeout=min(window, source) / 4000)
                with session.lock:
                    link.consume(session.input_snapshot())
    except KeyboardInterrupt:
        pass
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        if receiver is not None:
            receiver.close()
        http.shutdown()
        http.server_close()
        http_thread.join()
        if node:
            node.destroy_node()
        if ros and ros.ok():
            ros.shutdown()


if __name__ == "__main__":
    main(sys.argv[1:])
