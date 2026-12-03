"""Exercise an actual PC RTMP listener and the CLI with a synthetic publisher."""

import json
import shutil
import signal
import socket
import subprocess
import sys
from time import monotonic, sleep

import pytest
from dogzilla_operator.operator_cli import main


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="PC FFmpeg unavailable")
def test_local_rtmp_picture_can_be_opened_and_stream_loss_revokes_it(tmp_path, capsys):
    def port():
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    http = port()
    rtmp = f"rtmp://127.0.0.1:{port()}/live/overhead"
    node = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "dogzilla_operator.node",
            "--simulate",
            "--port",
            str(http),
            "--rtmp-listen",
            rtmp,
            "--capture-delay-ms",
            "100",
            "--image-max-age-ms",
            "1500",
        ],
        stdin=subprocess.DEVNULL,
    )

    def run(*args):
        main(
            [
                "--url",
                f"http://127.0.0.1:{http}",
                "--session",
                str(tmp_path / "session"),
                *args,
            ]
        )
        return json.loads(capsys.readouterr().out)

    def await_result(check):
        until = monotonic() + 10
        while monotonic() < until:
            assert node.poll() is None
            value = check()
            if value:
                return value
            sleep(0.05)
        pytest.fail("local RTMP/CLI transition timed out")

    publisher = None
    try:
        await_result(lambda: run("connect", "--observation-mode", "image")["ok"])
        assert run("claim")["ok"]

        def publish_and_observe():
            nonlocal publisher
            if publisher is None or publisher.poll() is not None:
                publisher = subprocess.Popen(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-re",
                        "-f",
                        "lavfi",
                        "-i",
                        "testsrc2=size=128x96:rate=10",
                        "-an",
                        "-c:v",
                        "flv",
                        "-g",
                        "1",
                        "-f",
                        "flv",
                        rtmp,
                    ],
                    stdin=subprocess.DEVNULL,
                )
            result = run("observe", "--output", str(tmp_path / "overhead.jpg"))
            return result if result["ok"] else None

        seen = await_result(publish_and_observe)
        assert seen["observation_id"]
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-i",
                seen["file"],
                "-f",
                "null",
                "-",
            ],
            check=True,
        )
        assert publisher is not None
        publisher.terminate()
        publisher.wait(timeout=5)
        await_result(lambda: run("status")["active_holds"])
        assert not run(
            "move",
            "--observation-id",
            seen["observation_id"],
            "--translation",
            "forward_low",
            "--duration-ms",
            "40",
        )["ok"]
    finally:
        if publisher is not None and publisher.poll() is None:
            publisher.kill()
            publisher.wait()
        if node.poll() is None:
            node.send_signal(signal.SIGINT)
            try:
                node.wait(timeout=5)
            except subprocess.TimeoutExpired:
                node.kill()
                node.wait()
