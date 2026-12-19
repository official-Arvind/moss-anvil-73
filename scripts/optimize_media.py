#!/usr/bin/env python3
"""
J CINEMA v12.1 — Reference-Quality Parallel & Distributed Cloud Media Optimizer
- Smart Fast-Path: Remuxes already-compatible 8-bit H.264 <=1080p SDR sources with `-c:v copy` in ~15s (ZERO quality loss).
- Reference-Quality 1080p Transcode (for AV1 / 10-bit HEVC / 4K / HDR):
  * Lanczos scaler + Hable filmic HDR->SDR tonemapping (only when HDR detected)
  * libx264 High@4.1 yuv420p, CRF 18, preset faster, maxrate 14M, bufsize 28M, aq-mode=3:bframes=4:ref=4
  * Preserves ALL audio languages (`-map 0:a?`) at crisp AAC 256k stereo + language metadata
  * Extracts embedded text subtitles -> Cloudflare D1 WebVTT
- Supports BOTH:
  1. Multi-file parallel matrix (`--discover` + `--single`, up to 16 concurrent GitHub Actions runners)
  2. Intra-file distributed parallel chunk encoding (`--chunk-index i --chunk-total N` + `--stitch`) across 4-8 runners per heavy movie!
"""

import argparse
import hashlib
import json
import math
import os
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.request

VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".webm", ".avi"}
SCAN_DIRS = ("J Cinema/Movies", "J Cinema/Shows")
MAX_FILES = int(os.environ.get("MAX_FILES", "16"))
API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "")
TMP_DIR = pathlib.Path("/tmp/nas_opt")
CPU_COUNT = str(max(2, os.cpu_count() or 4))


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
            needs_opt = (ext != ".mp4") or bool(re.search(r"(2160p|4k|uhd|hevc|x265|10bit|hdr|dovi|av1)", p.name, re.I))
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
    # Prioritize AV1 first (TV black-screen fix), then 4K/HDR, then everything else
    def prio(x):
        rl = x["rel"].lower()
        if "av1" in rl:
            return (0, rl)
        if any(k in rl for k in ("2160p", "4k", "dovi", "hdr")):
            return (1, rl)
        return (2, rl)
    pending.sort(key=prio)
    return pending[:MAX_FILES]


def probe_video_info(local_path: pathlib.Path) -> dict:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,pix_fmt,width,height,color_transfer,color_primaries,color_space,profile,level:format=duration",
            "-of", "json", str(local_path),
        ],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return {}
    data = json.loads(res.stdout)
    st = (data.get("streams") or [{}])[0]
    dur = float((data.get("format") or {}).get("duration") or 0.0)
    txt = json.dumps(st).lower()
    hdr = any(k in txt for k in ("smpte2084", "arib-std-b67", "bt2020"))
    return {
        "codec": (st.get("codec_name") or "").lower(),
        "pix_fmt": (st.get("pix_fmt") or "").lower(),
        "width": int(st.get("width") or 0),
        "height": int(st.get("height") or 0),
        "level": int(st.get("level") or 0),
        "hdr": hdr,
        "duration": dur,
    }


def extract_and_upload_subtitles(local_in: pathlib.Path, media_id: str):
    if not SYNC_SECRET or not media_id:
        return
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "s",
            "-show_entries", "stream=index,codec_name:stream_tags=language,title",
            "-of", "json", str(local_in),
        ],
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
        if lang not in ("eng", "en", "hin", "hi", "und") and len(tracks) >= 4:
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
        if len(tracks) >= 6:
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


def encode_reference_1080p(src_path: pathlib.Path, dst_path: pathlib.Path, ss=None, dur=None):
    info = probe_video_info(src_path)
    print(f"Probed {src_path.name}: {json.dumps(info)}", flush=True)

    # Smart Lossless Remux Fast-Path (already 8-bit H.264 <=1080p SDR -> ~15 seconds, ZERO video quality loss!)
    can_copy_video = (
        ss is None
        and info.get("codec") == "h264"
        and info.get("pix_fmt") == "yuv420p"
        and not info.get("hdr")
        and 0 < info.get("width", 0) <= 1920
        and 0 < info.get("height", 0) <= 1080
        and info.get("level", 41) <= 42
    )

    pre_input = []
    if ss is not None:
        pre_input += ["-ss", f"{ss:.3f}"]
    post_input = []
    if dur is not None:
        post_input += ["-t", f"{dur:.3f}"]

    if can_copy_video:
        print("FAST-PATH: Source is already clean 8-bit H.264 1080p SDR -> lossless video remux (-c:v copy)!", flush=True)
        cmd = [
            "ffmpeg", "-hide_banner", "-y", "-nostdin",
            "-threads", "0",
            "-i", str(src_path),
            "-map", "0:v:0",
            "-map", "0:a?",
            "-map_metadata", "0",
            "-sn",
            "-c:v", "copy",
            "-c:a", "aac",
            "-ac", "2",
            "-b:a", "256k",
            "-movflags", "+faststart",
            str(dst_path),
        ]
        res = run(cmd, check=False)
        if res.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 1_000_000:
            return
        print("Fast-path remux failed, falling back to reference-quality H.264 encode...", flush=True)

    hdr = bool(info.get("hdr"))
    if hdr:
        vf = (
            "zscale=w=min(1920\\,iw):h=-2:f=lanczos:t=linear:npl=100,"
            "format=gbrpf32le,"
            "tonemap=tonemap=hable:desat=0:peak=100,"
            "zscale=p=bt709:t=bt709:m=bt709:r=tv,"
            "format=yuv420p"
        )
    else:
        vf = "scale='min(1920,iw)':-2:flags=lanczos,format=yuv420p"

    cmd = [
        "ffmpeg", "-hide_banner", "-y", "-nostdin",
        "-threads", "0",
        "-filter_threads", CPU_COUNT,
        "-filter_complex_threads", CPU_COUNT,
        *pre_input,
        "-i", str(src_path),
        *post_input,
        "-map", "0:v:0",
        "-map", "0:a?",
        "-map_metadata", "0",
        "-sn",
        "-vf", vf,
        "-c:v", "libx264",
        "-profile:v", "high",
        "-level", "4.1",
        "-preset", "faster",
        "-crf", "18",
        "-maxrate", "14M",
        "-bufsize", "28M",
        "-x264-params", "aq-mode=3:bframes=4:ref=4",
        "-g", "72",
        "-keyint_min", "48",
        "-c:a", "aac",
        "-ac", "2",
        "-b:a", "256k",
        "-movflags", "+faststart" if ss is None else "+frag_keyframe+empty_moov",
        str(dst_path),
    ]
    res = run(cmd, check=False)
    if res.returncode != 0 and hdr:
        print("zscale HDR fallback -> lanczos yuv420p...", flush=True)
        cmd[cmd.index("-vf") + 1] = "scale='min(1920,iw)':-2:flags=lanczos,format=yuv420p"
        run(cmd, check=True)
    elif res.returncode != 0:
        sys.exit(res.returncode)


def rclone_download(src_remote: str, local_in: pathlib.Path):
    run([
        "rclone", "copyto", src_remote, str(local_in),
        "--drive-chunk-size", "256M",
        "--buffer-size", "128M",
        "--multi-thread-streams", "16",
        "--transfers", "8",
        "--stats=15s", "-v",
    ])


def rclone_upload(local_out: pathlib.Path, dst_remote: str):
    run([
        "rclone", "copyto", str(local_out), dst_remote,
        "--drive-chunk-size", "256M",
        "--buffer-size", "128M",
        "--tpslimit", "4",
        "--retries", "5",
        "--low-level-retries", "10",
        "--stats=15s", "-v",
    ])


def process_item(item, chunk_index=None, chunk_total=None, chunk_out_path=None):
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

    print(f"\n=== Optimizing {src_remote} (chunk {chunk_index}/{chunk_total}) ===", flush=True)
    rclone_download(src_remote, local_in)

    if chunk_index is not None and chunk_total and chunk_total > 1:
        if chunk_index == 0:
            extract_and_upload_subtitles(local_in, media_id)
        info = probe_video_info(local_in)
        total_dur = info.get("duration", 0.0)
        if total_dur <= 0:
            sys.exit("Could not probe duration for parallel chunking")
        seg_len = total_dur / chunk_total
        ss = chunk_index * seg_len
        dur = seg_len if chunk_index < chunk_total - 1 else (total_dur - ss + 2.0)
        out_p = pathlib.Path(chunk_out_path or (TMP_DIR / f"chunk_{chunk_index:02d}.mp4"))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        encode_reference_1080p(local_in, out_p, ss=ss, dur=dur)
        print(f"DONE CHUNK {chunk_index}: {out_p} ({out_p.stat().st_size / (1024*1024):.1f} MB)", flush=True)
        local_in.unlink(missing_ok=True)
        return

    local_out = TMP_DIR / "output.mp4"
    extract_and_upload_subtitles(local_in, media_id)
    encode_reference_1080p(local_in, local_out)
    local_in.unlink(missing_ok=True)
    size_mb = local_out.stat().st_size / (1024 * 1024)
    print(f"Encoded Reference 1080p +faststart MP4: {size_mb:.1f} MB -> uploading to {dst_remote}", flush=True)
    rclone_upload(local_out, dst_remote)
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    print(f"DONE: {dst_remote}", flush=True)


def stitch_chunks(item, chunks_dir: pathlib.Path):
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(chunks_dir.rglob("chunk_*.mp4"))
    if not files:
        sys.exit(f"No chunk_*.mp4 files found in {chunks_dir}")
    concat_txt = TMP_DIR / "concat.txt"
    concat_txt.write_text("\n".join(f"file '{f.resolve()}'" for f in files) + "\n", encoding="utf-8")
    local_out = TMP_DIR / "stitched.mp4"
    run([
        "ffmpeg", "-hide_banner", "-y", "-nostdin",
        "-f", "concat", "-safe", "0",
        "-i", str(concat_txt),
        "-c", "copy",
        "-movflags", "+faststart",
        str(local_out),
    ])
    dst_remote = f"{item['remote']}:{item['root_dir']}/{item['target_rel']}"
    size_mb = local_out.stat().st_size / (1024 * 1024)
    print(f"Stitched Reference 1080p MP4 ({len(files)} chunks, {size_mb:.1f} MB) -> {dst_remote}", flush=True)
    rclone_upload(local_out, dst_remote)
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    print(f"DONE STITCH: {dst_remote}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--discover", action="store_true")
    ap.add_argument("--single", type=str, default="")
    ap.add_argument("--chunk-index", type=int, default=None)
    ap.add_argument("--chunk-total", type=int, default=None)
    ap.add_argument("--chunk-out", type=str, default="")
    ap.add_argument("--stitch-dir", type=str, default="")
    args = ap.parse_args()

    if args.discover:
        print(json.dumps(discover_pending(), separators=(",", ":")))
        return
    if args.single and args.stitch_dir:
        stitch_chunks(json.loads(args.single), pathlib.Path(args.stitch_dir))
        return
    if args.single:
        process_item(json.loads(args.single), args.chunk_index, args.chunk_total, args.chunk_out or None)
        return
    for item in discover_pending():
        process_item(item)


if __name__ == "__main__":
    main()
