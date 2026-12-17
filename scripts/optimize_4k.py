#!/usr/bin/env python3
"""
Fast parallel 4K -> 1080p SDR H.264 TV-ready cloud optimizer.
- --discover: scans Google Drive Movies/ and Shows/ and outputs compact JSON matrix.
- --single '<json>': converts one 4K file at full 4-vCPU speed (single-pass zscale
  HDR->SDR + superfast x264 CRF 21 + 128M multi-stream rclone) and uploads beside 4K.
"""

import argparse
import configparser
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys

VIDEO_EXTS = {".mkv", ".mp4", ".mov"}
FOUR_K_RE = re.compile(r"(2160p|4k|uhd)", re.IGNORECASE)
MAX_FILES = int(os.environ.get("MAX_FILES", "6"))
TMP_DIR = pathlib.Path("/tmp/nas_opt")


def run(cmd, check=True, capture=False):
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.STDOUT if capture else None,
    )


def get_drive_remotes():
    cfg_path = pathlib.Path.home() / ".config" / "rclone" / "rclone.conf"
    cp = configparser.ConfigParser()
    cp.read(cfg_path)
    return [s for s in cp.sections() if cp.get(s, "type", fallback="").strip().lower() == "drive"]


def check_remote_free_gb(remote):
    res = subprocess.run(["rclone", "about", f"{remote}:", "--json"], capture_output=True, text=True)
    if res.returncode != 0:
        return 999.0
    try:
        free_b = json.loads(res.stdout).get("free")
        return 999.0 if free_b is None else free_b / (1024 ** 3)
    except Exception:
        return 999.0


def build_target_rel(rel_path):
    p = pathlib.PurePosixPath(rel_path)
    new_name = f"{p.stem} - 1080p.mp4"
    return str(p.parent / new_name) if str(p.parent) != "." else new_name


def discover_pending():
    pending = []
    for remote in get_drive_remotes():
        if check_remote_free_gb(remote) < 2.5:
            continue
        for root_dir in ("Movies", "Shows"):
            res = subprocess.run(
                ["rclone", "lsf", "-R", "--files-only", f"{remote}:{root_dir}"],
                capture_output=True, text=True
            )
            if res.returncode != 0:
                continue
            files = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
            file_set = set(files)
            for rel in sorted(files):
                p = pathlib.PurePosixPath(rel)
                if p.suffix.lower() not in VIDEO_EXTS:
                    continue
                if p.name.lower().endswith(" - 1080p.mp4"):
                    continue
                if not FOUR_K_RE.search(p.name):
                    continue
                target_rel = build_target_rel(rel)
                if target_rel in file_set:
                    continue
                pending.append({
                    "remote": remote,
                    "root_dir": root_dir,
                    "rel": rel,
                    "target_rel": target_rel,
                    "name": p.name[:60],
                })
    return pending[:MAX_FILES]


def is_hdr_file(local_path):
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=color_transfer,color_primaries,color_space",
            "-of", "json", str(local_path),
        ],
        capture_output=True, text=True
    )
    if res.returncode != 0:
        return False
    out = (res.stdout or "").lower()
    return any(k in out for k in ("smpte2084", "arib-std-b67", "bt2020"))


def encode_1080p(src_path, dst_path):
    hdr = is_hdr_file(src_path)
    print(f"Detected HDR={hdr} for {src_path.name}", flush=True)
    if hdr:
        # Combined single-pass zscale downscale + linear -> fast Reinhard tone map -> bt709 yuv420p
        vf = (
            "zscale=w=1920:h=-2:f=bilinear:t=linear:npl=100,"
            "format=gbrpf32le,"
            "tonemap=tonemap=reinhard:desat=0:peak=100,"
            "zscale=p=bt709:t=bt709:m=bt709:r=tv,"
            "format=yuv420p"
        )
    else:
        vf = "scale=1920:-2:flags=fast_bilinear,format=yuv420p"

    cmd = [
        "ffmpeg", "-hide_banner", "-y", "-nostdin",
        "-threads", "0",
        "-filter_threads", "4",
        "-filter_complex_threads", "4",
        "-i", str(src_path),
        "-map", "0:v:0",
        "-map", "0:a?",
        "-sn",
        "-vf", vf,
        "-c:v", "libx264",
        "-profile:v", "high",
        "-level", "4.1",
        "-preset", "superfast",
        "-crf", "21",
        "-maxrate", "10M",
        "-bufsize", "20M",
        "-c:a", "aac",
        "-ac", "2",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(dst_path),
    ]
    res = run(cmd, check=False)
    if res.returncode != 0 and hdr:
        print("zscale tone-map fallback -> fast_bilinear yuv420p...", flush=True)
        cmd[cmd.index("-vf") + 1] = "scale=1920:-2:flags=fast_bilinear,format=yuv420p"
        run(cmd, check=True)
    elif res.returncode != 0:
        sys.exit(res.returncode)


def process_item(item):
    remote = item["remote"]
    root_dir = item["root_dir"]
    rel = item["rel"]
    target_rel = item["target_rel"]

    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    src_remote = f"{remote}:{root_dir}/{rel}"
    dst_remote = f"{remote}:{root_dir}/{target_rel}"
    local_in = TMP_DIR / ("input" + pathlib.PurePosixPath(rel).suffix)
    local_out = TMP_DIR / "output.mp4"

    print(f"\n=== Converting {src_remote} ===", flush=True)
    run([
        "rclone", "copyto", src_remote, str(local_in),
        "--drive-chunk-size", "512M",
        "--multi-thread-streams", "8",
        "--stats=15s", "-v"
    ])
    encode_1080p(local_in, local_out)
    local_in.unlink(missing_ok=True)
    size_mb = local_out.stat().st_size / (1024 * 1024)
    print(f"Encoded 1080p MP4 size: {size_mb:.1f} MB -> uploading to {dst_remote}", flush=True)
    run([
        "rclone", "copyto", str(local_out), dst_remote,
        "--drive-chunk-size", "512M",
        "--tpslimit", "1",
        "--tpslimit-burst", "2",
        "--drive-pacer-min-sleep", "500ms",
        "--bwlimit", "40M",
        "--retries", "5",
        "--low-level-retries", "10",
        "--retries-sleep", "30s",
        "--stats=15s", "-v"
    ])
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    print(f"DONE: {dst_remote}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--discover", action="store_true")
    ap.add_argument("--single", type=str, default="")
    args = ap.parse_args()

    if args.discover:
        print(json.dumps(discover_pending(), separators=(",", ":")))
        return

    if args.single:
        process_item(json.loads(args.single))
        return

    for item in discover_pending():
        process_item(item)


if __name__ == "__main__":
    main()
