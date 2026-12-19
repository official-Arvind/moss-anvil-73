#!/usr/bin/env python3
"""
Cinema NAS Cloud v5 — Universal Parallel Cloud Media Optimizer (GitHub Actions)
- Discovers ANY unoptimized video (.mkv, .avi, .webm, .mov, or 4K/10-bit) in Drive:Movies/Shows/Anime/Series
  that doesn't yet have a ' - 1080p.mp4' sibling.
- Extracts embedded text subtitles (SRT/ASS/WebVTT) -> pushes VTT directly to Cloudflare D1.
- Encodes ultra-fast browser/TV-native +faststart H.264 (yuv420p, High@4.1, 3s keyframes, HDR->SDR tonemap) + AAC 192k MP4.
- Uploads beside the original on Google Drive via rclone.
"""

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.request

VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".webm", ".avi"}
SCAN_DIRS = ("J Cinema/Movies", "J Cinema/Shows")
MAX_FILES = int(os.environ.get("MAX_FILES", "6"))
API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "")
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


def make_id(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def build_target_rel(rel_path: str) -> str:
    p = pathlib.PurePosixPath(rel_path)
    new_name = f"{p.stem} - 1080p.mp4"
    return str(p.parent / new_name) if str(p.parent) != "." else new_name


def discover_pending():
    pending = []
    for root_dir in SCAN_DIRS:
        res = subprocess.run(
            ["rclone", "lsf", "-R", "--files-only", f"Drive:{root_dir}"],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            continue
        files = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        file_set = set(files)
        for rel in sorted(files):
            p = pathlib.PurePosixPath(rel)
            ext = p.suffix.lower()
            if ext not in VIDEO_EXTS:
                continue
            if p.name.lower().endswith(" - 1080p.mp4"):
                continue
            # Optimize any non-mp4 (mkv/avi/mov/webm) OR any 4K/10bit/HEVC mp4
            needs_opt = (ext != ".mp4") or bool(re.search(r"(2160p|4k|uhd|hevc|x265|10bit|hdr|dovi)", p.name, re.I))
            if not needs_opt:
                continue
            target_rel = build_target_rel(rel)
            if target_rel in file_set:
                continue
            base_stem = re.sub(r"\s*-\s*1080p$", "", p.stem, flags=re.IGNORECASE)
            canon_key = f"Drive/{root_dir}/" + (str(p.parent / base_stem) if str(p.parent) != "." else base_stem)
            pending.append({
                "remote": "Drive",
                "root_dir": root_dir,
                "rel": rel,
                "target_rel": target_rel,
                "media_id": make_id(canon_key),
                "name": p.name[:60],
            })
    pending.sort(key=lambda x: (0 if "av1" in x["rel"].lower() else 1, x["rel"]))
    return pending[:MAX_FILES]


def extract_and_upload_subtitles(local_in: pathlib.Path, media_id: str):
    if not SYNC_SECRET or not media_id:
        return
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "s", "-show_entries",
         "stream=index,codec_name:stream_tags=language,title", "-of", "json", str(local_in)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return
    streams = json.loads(res.stdout).get("streams") or []
    tracks = []
    for s in streams:
        codec = (s.get("codec_name") or "").lower()
        if codec not in ("subrip", "srt", "ass", "ssa", "webvtt", "mov_text"):
            continue
        idx = s.get("index")
        tags = s.get("tags") or {}
        lang = (tags.get("language") or "und").lower()
        title = tags.get("title") or lang.upper()
        if lang not in ("eng", "en", "hin", "hi", "und") and len(tracks) >= 3:
            continue
        vtt_path = TMP_DIR / f"sub_{idx}.vtt"
        r = subprocess.run(
            ["ffmpeg", "-hide_banner", "-y", "-nostdin", "-i", str(local_in), "-map", f"0:{idx}", "-c:s", "webvtt", str(vtt_path)],
            capture_output=True,
            text=True,
        )
        if r.returncode == 0 and vtt_path.exists() and vtt_path.stat().st_size > 20:
            vtt_txt = vtt_path.read_text(encoding="utf-8", errors="replace")
            if len(vtt_txt) < 400_000:
                tracks.append({
                    "id": f"{media_id}_{idx}",
                    "lang": lang[:2] if lang != "und" else "en",
                    "label": title[:40],
                    "vtt_content": vtt_txt,
                })
        if len(tracks) >= 4:
            break

    if tracks:
        try:
            req = urllib.request.Request(
                f"{API_BASE}/api/sync/subtitles",
                data=json.dumps({"media_id": media_id, "tracks": tracks}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json", "X-Sync-Secret": SYNC_SECRET},
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                print(f"Uploaded {len(tracks)} VTT subtitle tracks to Cloudflare D1:", resp.read().decode())
        except Exception as e:
            print("Subtitle upload warning:", e)


def is_hdr_file(local_path: pathlib.Path) -> bool:
    res = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=color_transfer,color_primaries,color_space",
         "-of", "json", str(local_path)],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return False
    out = (res.stdout or "").lower()
    return any(k in out for k in ("smpte2084", "arib-std-b67", "bt2020"))


def encode_1080p(src_path: pathlib.Path, dst_path: pathlib.Path):
    hdr = is_hdr_file(src_path)
    print(f"Detected HDR={hdr} for {src_path.name}", flush=True)
    if hdr:
        vf = (
            "zscale=w=1920:h=-2:f=bilinear:t=linear:npl=100,"
            "format=gbrpf32le,"
            "tonemap=tonemap=reinhard:desat=0:peak=100,"
            "zscale=p=bt709:t=bt709:m=bt709:r=tv,"
            "format=yuv420p"
        )
    else:
        vf = "scale='min(1920,iw)':-2:flags=fast_bilinear,format=yuv420p"

    cmd = [
        "ffmpeg", "-hide_banner", "-y", "-nostdin",
        "-threads", "0",
        "-filter_threads", "4",
        "-filter_complex_threads", "4",
        "-i", str(src_path),
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-sn",
        "-vf", vf,
        "-c:v", "libx264",
        "-profile:v", "high",
        "-level", "4.1",
        "-preset", "superfast",
        "-crf", "21",
        "-maxrate", "8M",
        "-bufsize", "16M",
        "-g", "72",
        "-keyint_min", "72",
        "-sc_threshold", "0",
        "-c:a", "aac",
        "-ac", "2",
        "-b:a", "192k",
        "-movflags", "+faststart",
        str(dst_path),
    ]
    res = run(cmd, check=False)
    if res.returncode != 0 and hdr:
        print("zscale HDR fallback -> fast_bilinear yuv420p...", flush=True)
        cmd[cmd.index("-vf") + 1] = "scale='min(1920,iw)':-2:flags=fast_bilinear,format=yuv420p"
        run(cmd, check=True)
    elif res.returncode != 0:
        sys.exit(res.returncode)


def process_item(item):
    remote = item["remote"]
    root_dir = item["root_dir"]
    rel = item["rel"]
    target_rel = item["target_rel"]
    media_id = item.get("media_id", "")

    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    src_remote = f"{remote}:{root_dir}/{rel}"
    dst_remote = f"{remote}:{root_dir}/{target_rel}"
    local_in = TMP_DIR / ("input" + pathlib.PurePosixPath(rel).suffix)
    local_out = TMP_DIR / "output.mp4"

    print(f"\n=== Optimizing {src_remote} ===", flush=True)
    run([
        "rclone", "copyto", src_remote, str(local_in),
        "--drive-chunk-size", "256M",
        "--multi-thread-streams", "8",
        "--stats=15s", "-v"
    ])
    extract_and_upload_subtitles(local_in, media_id)
    encode_1080p(local_in, local_out)
    local_in.unlink(missing_ok=True)
    size_mb = local_out.stat().st_size / (1024 * 1024)
    print(f"Encoded 1080p +faststart MP4: {size_mb:.1f} MB -> uploading to {dst_remote}", flush=True)
    run([
        "rclone", "copyto", str(local_out), dst_remote,
        "--drive-chunk-size", "256M",
        "--tpslimit", "2",
        "--retries", "5",
        "--low-level-retries", "10",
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
