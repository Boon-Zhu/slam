"""Build an independently readable local map bundle in a new attempt directory."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]
from ament_index_python.packages import get_package_prefix, get_package_share_directory  # type: ignore[import-untyped]


def digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def sync(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def check_grid(directory: Path, resolution: float) -> list[int]:
    grid = yaml.safe_load((directory / "map.yaml").read_text())
    if (
        grid["image"] != "map.pgm"
        or grid["resolution"] != resolution
        or len(grid["origin"]) != 3
        or not all(math.isfinite(value) for value in grid["origin"])
    ):
        raise ValueError("invalid map YAML")
    with (directory / "map.pgm").open("rb") as stream:
        header: list[bytes] = []
        while len(header) < 4:
            line = stream.readline(4096)
            if not line or not line.endswith(b"\n"):
                raise ValueError("incomplete PGM header")
            header.extend(line.partition(b"#")[0].split())
        if len(header) != 4 or header[0] != b"P5" or header[3] != b"255":
            raise ValueError("invalid PGM header")
        width, height = int(header[1]), int(header[2])
        pixels = os.fstat(stream.fileno()).st_size - stream.tell()
        if min(width, height) <= 0 or pixels != width * height:
            raise ValueError("invalid PGM pixel count")
    return [width, height]


def read_native(native: Path) -> dict[str, int]:
    package = "dogzilla_mapping"
    reader = Path(get_package_prefix(package)) / "lib" / package / "read_map"
    readback = subprocess.run(
        [reader, native], check=True, capture_output=True, text=True
    )
    # Upstream progress information precedes the reader's structured result.
    return json.loads(readback.stdout.strip().splitlines()[-1])


def build_bundle(
    native: Path,
    directory: Path,
    *,
    round_id: str,
    task_id: str,
    stage: Callable[[str], None] = lambda _: None,
) -> dict[str, Any]:
    directory = directory.resolve()
    directory.mkdir()
    output = directory / "map.pbstream"
    shutil.copyfile(native, output)
    source_hash = digest(native)
    if digest(output) != source_hash:
        raise ValueError("frozen native copy mismatch")

    package = "dogzilla_mapping"
    reader = Path(get_package_prefix(package)) / "lib" / package / "read_map"
    converter = (
        Path(get_package_prefix("cartographer_ros"))
        / "lib/cartographer_ros/cartographer_pbstream_to_ros_map"
    )
    counts = read_native(output)
    resolution = 0.05
    subprocess.run(
        [
            converter,
            "-pbstream_filename=map.pbstream",
            "-map_filestem=map",
            f"-resolution={resolution}",
        ],
        cwd=directory,
        check=True,
        capture_output=True,
    )
    stage("validation")
    dimensions = check_grid(directory, resolution)
    files = {
        name: digest(directory / name)
        for name in ("map.pbstream", "map.pgm", "map.yaml")
    }
    if files["map.pbstream"] != source_hash:
        raise ValueError("native changed during export")
    package_share = Path(get_package_share_directory(package))
    core_share = Path((package_share / "cartographer_share.txt").read_text().strip())
    versions = {}
    for name in (package, "cartographer", "cartographer_ros"):
        share = (
            core_share
            if name == "cartographer"
            else Path(get_package_share_directory(name))
        )
        versions[name] = ET.parse(share / "package.xml").findtext("version")
    upstream_configs = core_share / "configuration_files"
    config = Path(get_package_share_directory(package)) / "config/scan_only.lua"
    configs = {p.name: digest(p) for p in sorted(upstream_configs.glob("*.lua"))}
    configs[config.name] = digest(config)
    manifest = {
        "round_id": round_id,
        "task_id": task_id,
        "source_sha256": source_hash,
        "files": files,
        "versions": versions,
        "configuration_sha256": configs,
        "executables_sha256": {p.name: digest(p) for p in (reader, converter)},
        "readback": counts,
        "pixels": dimensions,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    for name in (*files, "manifest.json"):
        sync(directory / name)
    sync(directory)
    sync(directory.parent)
    return manifest
