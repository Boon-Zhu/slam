import argparse
import signal
import sys
from collections.abc import Callable
from threading import Event, Thread
from time import monotonic_ns
from typing import Any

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
    parser.add_argument("--input-window-ms", type=int)
    parser.add_argument("--source-timeout-ms", type=int)
    parser.add_argument("--timing-margin-ms", type=int)
    parser.add_argument("--status-timeout-ms", type=int)
    parser.add_argument("--service-retry-ms", type=int)
    args, ros_args = parser.parse_known_args(argv)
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
    if margin >= min(window, source):
        parser.error("timing margin exhausts input lifetime")
    ros: Any = None
    node: Any = None
    if args.simulate:
        link = SimulatedProtection()
        session = OperatorSession(link, monotonic_ns, window, source, margin)
    else:
        import rclpy
        from rclpy.signals import SignalHandlerOptions

        from .ros_link import RosProtection

        ros = rclpy
        # Leave the context valid while Python unwinds an interrupted DDS callback.
        ros.init(args=ros_args, signal_handler_options=SignalHandlerOptions.NO)
        node = ros.create_node("operator_session")
        protected = RosProtection(node, status, retry)
        session = OperatorSession(protected, monotonic_ns, window, source, margin)
        protected.attach(session)
        install_timers(
            node, session.tick, protected.service_tick, window, source, retry
        )
    http = create_server(session, args.port)
    http_thread = Thread(target=http.serve_forever, daemon=True)
    http_thread.start()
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
        http.shutdown()
        http.server_close()
        http_thread.join()
        if node:
            node.destroy_node()
        if ros and ros.ok():
            ros.shutdown()


if __name__ == "__main__":
    main(sys.argv[1:])
