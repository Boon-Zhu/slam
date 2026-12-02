"""Decode an overhead RTMP publisher on D's workstation using FFmpeg."""

import subprocess
from threading import Event, Lock, Thread
from typing import IO
from urllib.parse import urlsplit

from .observation import ObservationFeed


def _jpeg(stream: IO[bytes]) -> bytes:
    # FFmpeg's mpjpeg muxer writes a length for every decoded source frame.
    boundary = stream.readline(64)
    if boundary == b"\r\n":
        boundary = stream.readline(64)
    if boundary != b"--ffmpeg\r\n":
        raise ValueError("missing multipart boundary")
    if stream.readline(64).lower() != b"content-type: image/jpeg\r\n":
        raise ValueError("unexpected content type")
    key, _, value = stream.readline(64).lower().partition(b":")
    if key != b"content-length":
        raise ValueError("missing frame length")
    length = int(value)
    if not 0 < length <= 8 * 1024 * 1024 or stream.readline(3) != b"\r\n":
        raise ValueError("invalid frame length")
    data = stream.read(length)
    if (
        len(data) != length
        or not data.startswith(b"\xff\xd8")
        or not data.endswith(b"\xff\xd9")
    ):
        raise ValueError("incomplete JPEG frame")
    return data


class RtmpReceiver:
    def __init__(self, url: str, feed: ObservationFeed):
        address = urlsplit(url)
        if (
            address.scheme != "rtmp"
            or not address.hostname
            or not address.path.strip("/")
        ):
            raise ValueError(
                "supply an RTMP listen URL with local host and stream path"
            )
        self.url = url
        self.feed = feed
        self.closed = Event()
        self.lock = Lock()
        self.process: subprocess.Popen[bytes] | None = None
        self.worker = Thread(target=self._receive, daemon=True)

    def start(self) -> None:
        self.worker.start()

    def close(self) -> None:
        self.closed.set()
        with self.lock:
            if self.process is not None:
                self.process.kill()
        self.worker.join()

    def _receive(self) -> None:
        while not self.closed.is_set():
            with self.lock:
                if self.closed.is_set():
                    return
                self.process = subprocess.Popen(
                    [
                        "ffmpeg",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-listen",
                        "1",
                        "-analyzeduration",
                        "100000",
                        "-probesize",
                        "32768",
                        "-i",
                        self.url,
                        "-map",
                        "0:v:0",
                        "-an",
                        "-vsync",
                        "0",
                        "-c:v",
                        "mjpeg",
                        "-threads",
                        "1",
                        "-flush_packets",
                        "1",
                        "-f",
                        "mpjpeg",
                        "pipe:1",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                )
                process = self.process
            try:
                assert process.stdout is not None
                while not self.closed.is_set():
                    self.feed.decoded(_jpeg(process.stdout))
            except (OSError, ValueError):
                pass
            finally:
                self.feed.lost()
                with self.lock:
                    process.kill()
                    process.wait()
                    if process.stdout is not None:
                        process.stdout.close()
                    self.process = None
            # Only throttles listener setup after EOF or decoder failure.
            self.closed.wait(0.25)
