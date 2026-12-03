import argparse
import json
import os
import sys
from base64 import b64decode
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

from .link import NIL, Record


class OperatorClient:
    def __init__(self, base_url: str, token: str | None = None):
        self.base_url = base_url.rstrip("/")
        local = urlsplit(self.base_url).hostname in {"127.0.0.1", "localhost", "::1"}
        self.opener = build_opener(ProxyHandler({})) if local else build_opener()
        self.token = token

    def connect(
        self, interface: str = "cli", observation_mode: str = "direct"
    ) -> Record:
        result = self.call(
            "connect", interface=interface, observation_mode=observation_mode
        )
        self.token = result["token"]
        return result

    def call(self, action: str, **data: object) -> Record:
        request = Request(
            self.base_url + "/api/" + action,
            json.dumps(data).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + (self.token or ""),
            },
        )
        with self.opener.open(request, timeout=2) as response:
            return json.load(response)

    def timed_move(
        self,
        translation: str,
        rotation: str,
        duration_ms: int,
        observation_id: str | None = None,
    ) -> Record:
        if duration_ms <= 0 or not (translation or rotation):
            return {"ok": False, "reason": "POSITIVE_DURATION_AND_TARGET_REQUIRED"}

        def submit(translation: str, rotation: str, end: float | None) -> Record | None:
            challenge = self.call("challenge")
            if not challenge["ok"]:
                return challenge
            remaining_ms = (
                duration_ms if end is None else int((end - monotonic()) * 1000)
            )
            if remaining_ms <= 0:
                return None
            return self.call(
                "input",
                challenge=challenge["challenge"],
                translation=translation,
                rotation=rotation,
                duration_ms=duration_ms,
                observation_id=observation_id,
                remaining_ms=remaining_ms,
            )

        status = self.call("status")
        if status.get("operation_id") != NIL:
            return {"ok": False, "reason": "OPERATION_IN_PROGRESS"}
        neutral = submit("", "", None)
        assert neutral is not None
        if not neutral["ok"]:
            return neutral
        end = monotonic() + duration_ms / 1000
        operation = NIL
        try:
            while monotonic() < end:
                result = submit(translation, rotation, end)
                if result is None:
                    break
                if not result["ok"]:
                    return result
                operation = result["operation_id"]
                sleep(min(result["refresh_ms"] / 1000, max(0, end - monotonic())))
        finally:
            if operation != NIL:
                self.call("finish", operation_id=operation)
        return dict(
            self.call("status"), completed_operation=operation, ok=operation != NIL
        )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DOGZILLA 结构化操作入口")
    parser.add_argument("--url", default="http://127.0.0.1:8765")
    parser.add_argument(
        "--session", type=Path, required=True, help="此操作入口专用的连接令牌文件"
    )
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("connect").add_argument(
        "--observation-mode", choices=("direct", "image"), default="direct"
    )
    sub.add_parser("observe").add_argument("--output", type=Path, required=True)
    for action in ("claim", "status", "stop", "disconnect"):
        sub.add_parser(action)
    sub.add_parser("settled").add_argument("command_id")
    sub.add_parser("mapping_status")
    transfer = sub.add_parser("mapping_transfer")
    maps = transfer.add_mutually_exclusive_group()
    maps.add_argument(
        "--kind",
        dest="kinds",
        action="append",
        choices=("pbstream", "pgm", "yaml", "manifest"),
    )
    maps.add_argument("--capture-only", action="store_true")
    transfer.add_argument("--include-capture", action="store_true")
    transfer.add_argument("--task-id", help="选择同轮指定保存尝试；默认最近尝试")
    sub.add_parser("mapping_prepare_save").add_argument("--retry-of")
    sub.add_parser("mapping_commit_save").add_argument("command_id")
    sub.add_parser("mapping_start").add_argument("capture_round")
    sub.add_parser("mapping_quality_fault").add_argument("reason")
    sub.add_parser("mapping_ack_fault").add_argument("fault_id")
    sub.add_parser("mapping_abandon").add_argument("reason")
    sub.add_parser("ack_rear").add_argument("alert_id")
    radar = sub.add_parser("confirm_radar")
    radar.add_argument("alert_id")
    radar.add_argument("human_authorization_id")
    move = sub.add_parser("move")
    move.add_argument("--translation", default="")
    move.add_argument("--rotation", default="")
    move.add_argument("--duration-ms", type=int, required=True)
    move.add_argument("--observation-id")
    args = parser.parse_args(argv)
    try:
        if args.action == "connect":
            # Exclusive creation prevents one terminal from replacing another owner's token.
            fd = os.open(args.session, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                client = OperatorClient(args.url)
                result = client.connect(observation_mode=args.observation_mode)
                with os.fdopen(fd, "w") as stream:
                    stream.write(result.pop("token"))
            except BaseException:
                args.session.unlink(missing_ok=True)
                raise
        else:
            client = OperatorClient(args.url, args.session.read_text().strip())
            if args.action == "move":
                result = client.timed_move(
                    args.translation,
                    args.rotation,
                    args.duration_ms,
                    args.observation_id,
                )
            elif args.action == "observe":
                result = client.call("observe")
                if result["ok"]:
                    jpeg = b64decode(result.pop("jpeg_base64"), validate=True)
                    with args.output.open("xb") as output:
                        output.write(jpeg)
                    result["file"] = str(args.output.resolve())
            elif args.action == "mapping_transfer":
                result = client.call(
                    "mapping_transfer",
                    kinds=[] if args.capture_only else args.kinds,
                    include_capture=args.capture_only or args.include_capture,
                    task_id=args.task_id,
                )
            elif args.action == "confirm_radar":
                state = client.call("status")
                context = {
                    "session_id": state.get("session", {}).get("session_id"),
                    "alert_id": args.alert_id,
                }
                result = client.call("radar_review", **context)
                if result["ok"]:
                    result = client.call(
                        "confirm_radar",
                        **context,
                        review_id=result["review_id"],
                        human_authorization_id=args.human_authorization_id,
                    )
            else:
                payload = {
                    key: value
                    for key, value in vars(args).items()
                    if key
                    in (
                        "command_id",
                        "alert_id",
                        "human_authorization_id",
                        "capture_round",
                        "fault_id",
                        "retry_of",
                        "reason",
                    )
                }
                result = client.call(args.action, **payload)
            if args.action == "disconnect" and result["ok"]:
                args.session.unlink()
    except (OSError, ValueError, KeyError, KeyboardInterrupt) as exc:
        result = {"ok": False, "reason": type(exc).__name__, "detail": str(exc)}
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
