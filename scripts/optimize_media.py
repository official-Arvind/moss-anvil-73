#!/usr/bin/env python3
"""
J CINEMA v13.0 — Dual-Codec 4K (HEVC + H.264) + Reference 1080p Parallel Cloud Optimizer
- Clean human-readable movie/episode titles displayed directly in GitHub Actions job names & Step Summary.
- For 4K sources (2160p/4K/UHD), generates up to 3 parallel sibling tiers:
  1. `<stem> - 4K-HEVC.mp4`  (Modern TVs: 2160p HEVC Main10 CRF 19 or lossless `-c:v copy` remux)
  2. `<stem> - 4K-H264.mp4`  (Older TVs/browsers: 2160p 8-bit H.264 High@5.1 yuv420p, Hable HDR->SDR, CRF 19, 24M)
  3. `<stem> - 1080p.mp4`    (Best-quality 1080p Universal Master: Lanczos, Hable HDR->SDR, CRF 18, 14M)
- For non-4K sources (1080p/720p), generates `<stem> - 1080p.mp4` (lossless `-c:v copy` if already clean 8-bit H.264).
- Preserves ALL audio languages (`-map 0:a?`) at AAC 256k + extracts embedded subtitles -> Cloudflare D1 WebVTT.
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
from live_logger import LiveLogShipper
from gdrive_resumable import GDriveClient, load_rclone_drive_section

VIDEO_EXTS = {".mkv", ".mp4", ".mov", ".webm", ".avi"}
SCAN_DIRS = ("J Cinema/Movies", "J Cinema/Shows")
MAX_FILES = int(os.environ.get("MAX_FILES", "20"))
API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "")
TMP_DIR = pathlib.Path("/tmp/nas_opt")
CPU_COUNT = str(max(2, os.cpu_count() or 4))

SIBLING_RE = re.compile(r"\s*-\s*(1080p|4K-H264|4K-HEVC)$", re.IGNORECASE)
IS_4K_RE = re.compile(r"(2160p|\b4k\b|\buhd\b)", re.IGNORECASE)


_SHIPPER = None


def run(cmd, check=True, capture=False):
    cmd_line = "+ " + " ".join(str(x) for x in cmd)
    print(cmd_line, flush=True)
    if capture or _SHIPPER is None:
        return subprocess.run(
            cmd,
            check=check,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.STDOUT if capture else None,
        )
    _SHIPPER.log(cmd_line, force=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, errors="replace")
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        _SHIPPER.log(line)
    _SHIPPER.flush()
    rc = proc.wait()
    if check and rc != 0:
        _SHIPPER.update(force=True, status="failed", phase=f"exit {rc}")
        raise subprocess.CalledProcessError(rc, cmd)
    return subprocess.CompletedProcess(cmd, rc)


def make_id(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def pretty_title(rel_path: str) -> str:
    p = pathlib.PurePosixPath(rel_path)
    stem = SIBLING_RE.sub("", p.stem)
    s = re.sub(r"[._]+", " ", stem).strip()
    m_ep = re.search(r"\b(S\d{1,2}E\d{1,2})\b", s, re.I)
    m_yr = re.search(r"\b(19\d{2}|20\d{2})\b", s)
    cut = len(s)
    m_q = re.search(r"\b(2160p|1080p|720p|480p|4k|uhd|web-?dl|webrip|bluray|hevc|x265|x264|h\.?264|h\.?265|10bit|hdr|dovi|av1|nf|dsnp|amzn|multi|dual)\b", s, re.I)
    if m_q:
        cut = min(cut, m_q.start())
    if m_yr and m_yr.start() > 2:
        cut = min(cut, m_yr.start())
    clean = re.sub(r"[\(\[\-\s]+$", "", s[:cut]).strip() or s[:40]
    if m_ep and m_ep.group(1).upper() not in clean.upper():
        clean = f"{clean} {m_ep.group(1).upper()}"
    elif m_yr and m_yr.group(1) not in clean:
        clean = f"{clean} ({m_yr.group(1)})"
    return clean[:55]


def build_target_rel(rel_path: str, profile: str) -> str:
    p = pathlib.PurePosixPath(rel_path)
    new_name = f"{p.stem} - {profile}.mp4"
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
            if ext == ".mp4" and SIBLING_RE.search(p.stem):
                continue
            is_4k = bool(IS_4K_RE.search(p.name))
            needs_opt = (ext != ".mp4") or bool(re.search(r"(2160p|4k|uhd|hevc|x265|10bit|hdr|dovi|av1)", p.name, re.I))
            if not needs_opt:
                continue
            profiles = ["4K-HEVC", "4K-H264", "1080p"] if is_4k else ["1080p"]
            base_stem = SIBLING_RE.sub("", p.stem)
            canon_key = f"Drive/{root_dir}/" + (str(p.parent / base_stem) if str(p.parent) != "." else base_stem)
            title = pretty_title(rel)
            for prof in profiles:
                target_rel = build_target_rel(rel, prof)
                if target_rel in file_set:
                    continue
                pending.append({
                    "remote": "Drive",
                    "root_dir": root_dir,
                    "rel": rel,
                    "target_rel": target_rel,
                    "profile": prof,
                    "media_id": make_id(canon_key),
                    "title": title,
                    "name": f"{title} [{prof}]"[:68],
                })

    def prio(x):
        rl = x["rel"].lower()
        prof_ord = {"1080p": 0, "4K-HEVC": 1, "4K-H264": 2}.get(x["profile"], 3)
        if "av1" in rl:
            return (0, prof_ord, rl)
        if IS_4K_RE.search(rl):
            return (1, prof_ord, rl)
        return (2, prof_ord, rl)

    pending.sort(key=prio)
    return pending[:MAX_FILES]


def probe_video_info(local_path: pathlib.Path) -> dict:
    res = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,pix_fmt,width,height,color_transfer,color_primaries,color_space,profile,level,bit_rate:format=duration,bit_rate",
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
        "bit_rate": int(st.get("bit_rate") or (data.get("format") or {}).get("bit_rate") or 0),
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
                headers={"Content-Type": "application/json", "X-Sync-Secret": SYNC_SECRET, "User-Agent": "JCinema-Runner/1.0"},
            )
            with urllib.request.urlopen(req, timeout=25) as resp:
                print(f"Uploaded {len(tracks)} VTT subtitle tracks to Cloudflare D1:", resp.read().decode())
        except Exception as e:
            print("Subtitle upload warning:", e)


def encode_profile(src_path: pathlib.Path, dst_path: pathlib.Path, profile: str = "1080p", ss=None, dur=None):
    info = probe_video_info(src_path)
    print(f"Probed {src_path.name} for [{profile}]: {json.dumps(info)}", flush=True)

    pre_input = ["-ss", f"{ss:.3f}"] if ss is not None else []
    post_input = ["-t", f"{dur:.3f}"] if dur is not None else []
    movflags = "+faststart" if ss is None else "+frag_keyframe+empty_moov"
    hdr = bool(info.get("hdr"))

    # === PROFILE 1: 4K-HEVC (Modern 4K TVs / Android TV 10+ / Apple TV) ===
    if profile == "4K-HEVC":
        if ss is None and info.get("codec") == "hevc" and info.get("width", 0) >= 2560 and (info.get("bit_rate") or 0) <= 45_000_000:
            print("FAST-PATH [4K-HEVC]: Source is already 4K HEVC -> lossless video remux (-c:v copy)!", flush=True)
            cmd = [
                "ffmpeg", "-hide_banner", "-y", "-nostdin", "-threads", "0",
                "-i", str(src_path), "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-sn",
                "-c:v", "copy", "-tag:v", "hvc1",
                "-c:a", "aac", "-ac", "2", "-b:a", "320k",
                "-movflags", movflags, str(dst_path),
            ]
            res = run(cmd, check=False)
            if res.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 1_000_000:
                return
        cmd = [
            "ffmpeg", "-hide_banner", "-y", "-nostdin", "-threads", "0",
            "-filter_threads", CPU_COUNT, "-filter_complex_threads", CPU_COUNT,
            *pre_input, "-i", str(src_path), *post_input,
            "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-sn",
            "-vf", "scale='min(3840,iw)':-2:flags=lanczos",
            "-c:v", "libx265", "-tag:v", "hvc1",
            "-preset", "veryfast", "-crf", "17",
            "-pix_fmt", "yuv420p10le" if hdr else "yuv420p",
            "-x265-params", "level-idc=51:vbv-maxrate=45000:vbv-bufsize=90000:aq-mode=3:bframes=4",
            "-c:a", "aac", "-ac", "2", "-b:a", "320k",
            "-movflags", movflags, str(dst_path),
        ]
        run(cmd, check=True)
        return

    # === PROFILE 2: 4K-H264 (Older TVs / Android 9 TVs / non-HEVC Browsers) ===
    if profile == "4K-H264":
        if ss is None and info.get("codec") == "h264" and info.get("pix_fmt") == "yuv420p" and not hdr and info.get("width", 0) >= 2560 and (info.get("bit_rate") or 0) <= 35_000_000:
            print("FAST-PATH [4K-H264]: Source is already 8-bit 4K H.264 SDR -> lossless remux!", flush=True)
            cmd = [
                "ffmpeg", "-hide_banner", "-y", "-nostdin", "-threads", "0",
                "-i", str(src_path), "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-sn",
                "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "320k",
                "-movflags", movflags, str(dst_path),
            ]
            res = run(cmd, check=False)
            if res.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 1_000_000:
                return
        if hdr:
            vf = (
                "zscale=w=min(3840\\,iw):h=-2:f=lanczos:t=linear:npl=100,"
                "format=gbrpf32le,tonemap=tonemap=mobius:desat=0,"
                "zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p"
            )
        else:
            vf = "scale='min(3840,iw)':-2:flags=lanczos,format=yuv420p"
        cmd = [
            "ffmpeg", "-hide_banner", "-y", "-nostdin", "-threads", "0",
            "-filter_threads", CPU_COUNT, "-filter_complex_threads", CPU_COUNT,
            *pre_input, "-i", str(src_path), *post_input,
            "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-sn",
            "-vf", vf,
            "-c:v", "libx264", "-profile:v", "high", "-level", "5.1",
            "-preset", "faster", "-crf", "17",
            "-maxrate", "35M", "-bufsize", "70M",
            "-x264-params", "aq-mode=3:bframes=2:ref=3",
            "-fps_mode", "cfr", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv", "-g", "72", "-keyint_min", "48",
            "-c:a", "aac", "-ac", "2", "-b:a", "320k",
            "-movflags", movflags, str(dst_path),
        ]
        res = run(cmd, check=False)
        if res.returncode != 0 and hdr:
            cmd[cmd.index("-vf") + 1] = "scale='min(3840,iw)':-2:flags=lanczos,format=yuv420p"
            run(cmd, check=True)
        elif res.returncode != 0:
            sys.exit(res.returncode)
        return

    # === PROFILE 3: 1080p Full HD (Best Quality) (Universal Best-Quality 1080p) ===
    can_copy_1080 = (
        ss is None
        and info.get("codec") == "h264"
        and info.get("pix_fmt") == "yuv420p"
        and not hdr
        and 0 < info.get("width", 0) <= 1920
        and 0 < info.get("height", 0) <= 1080
        and info.get("level", 41) <= 42
        and (info.get("bit_rate") or 0) <= 14_000_000
    )
    if can_copy_1080:
        print("FAST-PATH [1080p]: Source is already clean 8-bit H.264 1080p SDR -> lossless remux (-c:v copy)!", flush=True)
        cmd = [
            "ffmpeg", "-hide_banner", "-y", "-nostdin", "-threads", "0",
            "-i", str(src_path), "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-sn",
            "-c:v", "copy", "-c:a", "aac", "-ac", "2", "-b:a", "320k",
            "-movflags", movflags, str(dst_path),
        ]
        res = run(cmd, check=False)
        if res.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 1_000_000:
            return

    if hdr:
        vf = (
            "zscale=w=min(1920\\,iw):h=-2:f=lanczos:t=linear:npl=100,"
            "format=gbrpf32le,tonemap=tonemap=mobius:desat=0,"
            "zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p"
        )
    else:
        vf = "scale='min(1920,iw)':-2:flags=lanczos,format=yuv420p"

    cmd = [
        "ffmpeg", "-hide_banner", "-y", "-nostdin", "-threads", "0",
        "-filter_threads", CPU_COUNT, "-filter_complex_threads", CPU_COUNT,
        *pre_input, "-i", str(src_path), *post_input,
        "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-sn",
        "-vf", vf,
        "-c:v", "libx264", "-profile:v", "high", "-level", "4.1",
        "-preset", "faster", "-crf", "18",
        "-maxrate", "12M", "-bufsize", "24M",
        "-x264-params", "aq-mode=3:bframes=2:ref=3",
        "-fps_mode", "cfr", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv", "-g", "72", "-keyint_min", "48",
        "-c:a", "aac", "-ac", "2", "-b:a", "320k",
        "-movflags", movflags, str(dst_path),
    ]
    res = run(cmd, check=False)
    if res.returncode != 0 and hdr:
        cmd[cmd.index("-vf") + 1] = "scale='min(1920,iw)':-2:flags=lanczos,format=yuv420p"
        run(cmd, check=True)
    elif res.returncode != 0:
        sys.exit(res.returncode)


def rclone_download(src_remote: str, local_in: pathlib.Path):
    run([
        "rclone", "copyto", src_remote, str(local_in),
        "--drive-chunk-size", "256M", "--buffer-size", "128M",
        "--multi-thread-streams", "16", "--transfers", "8",
        "--stats=15s", "-v",
    ])


def rclone_upload(local_out: pathlib.Path, dst_remote: str):
    if ":" in dst_remote:
        remote_name, full_rel = dst_remote.split(":", 1)
        creds = load_rclone_drive_section(remote_name)
        if creds:
            p = pathlib.PurePosixPath(full_rel.lstrip("/"))
            folder_path = "" if str(p.parent) == "." else str(p.parent)
            file_name = p.name
            msg = f"Uploading via resumable Drive v3 API -> {remote_name}:{folder_path}/{file_name}"
            print(msg, flush=True)
            if _SHIPPER is not None:
                _SHIPPER.update(force=True, phase="uploading")
                _SHIPPER.log(msg, force=True)

            def _on_prog(pct, done_s, total_s, spd_s, eta_s, note):
                line = f"[gdrive] {pct}% ({done_s} / {total_s}) @ {spd_s} ETA {eta_s}" + (f" | {note}" if note else "")
                if _SHIPPER is not None:
                    _SHIPPER.update(phase=f"uploading {pct}%", progress=pct)
                    _SHIPPER.log(line)

            client = GDriveClient(creds)
            client.upload_file_resumable(
                str(local_out),
                folder_path,
                remote_name=file_name,
                on_progress=_on_prog,
                chunk_size=64 * 1024 * 1024,
                max_retries=30,
            )
            if _SHIPPER is not None:
                _SHIPPER.log(f"[gdrive] Upload complete -> {dst_remote}", force=True)
            return
    run([
        "rclone", "copyto", str(local_out), dst_remote,
        "--drive-chunk-size", "64M", "--buffer-size", "64M",
        "--tpslimit", "2", "--tpslimit-burst", "2",
        "--retries", "8", "--low-level-retries", "15", "--retries-sleep", "15s",
        "--stats=15s", "-v",
    ])


def write_summary(title: str, profile: str, size_mb: float, dst_remote: str):
    sp = os.environ.get("GITHUB_STEP_SUMMARY")
    if not sp:
        return
    try:
        with open(sp, "a", encoding="utf-8") as f:
            f.write(f"### 🎬 {title} — `{profile}`\n")
            f.write(f"- **Output Size:** `{size_mb:.1f} MB`\n")
            f.write(f"- **Destination:** `{dst_remote}`\n\n")
    except Exception:
        pass


def process_item(item, chunk_index=None, chunk_total=None, chunk_out_path=None):
    remote = item["remote"]
    root_dir = item["root_dir"]
    rel = item["rel"]
    target_rel = item["target_rel"]
    profile = item.get("profile", "1080p")
    title = item.get("title") or pretty_title(rel)
    media_id = item.get("media_id", "")
    global _SHIPPER
    _SHIPPER = LiveLogShipper(job_name=f"🎬 {title} [{profile}]", movie_title=f"{title} [{profile}]")
    _SHIPPER.update(force=True, status="running", phase="starting")
    _SHIPPER.log(f"Starting 🎬 {title} [{profile}] — {rel}", force=True)

    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    src_remote = f"{remote}:{root_dir}/{rel}"
    dst_remote = f"{remote}:{root_dir}/{target_rel}"
    local_in = TMP_DIR / ("input" + pathlib.PurePosixPath(rel).suffix)

    print(f"\n=== 🎬 {title} [{profile}] (chunk {chunk_index}/{chunk_total}) ===", flush=True)
    rclone_download(src_remote, local_in)

    if chunk_index is not None and chunk_total and chunk_total > 1:
        if chunk_index == 0 and profile == "1080p":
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
        encode_profile(local_in, out_p, profile=profile, ss=ss, dur=dur)
        print(f"DONE CHUNK {chunk_index}: {out_p} ({out_p.stat().st_size / (1024*1024):.1f} MB)", flush=True)
        local_in.unlink(missing_ok=True)
        return

    local_out = TMP_DIR / "output.mp4"
    if profile == "1080p":
        extract_and_upload_subtitles(local_in, media_id)
    encode_profile(local_in, local_out, profile=profile)
    local_in.unlink(missing_ok=True)
    size_mb = local_out.stat().st_size / (1024 * 1024)
    print(f"Encoded {title} [{profile}]: {size_mb:.1f} MB -> uploading to {dst_remote}", flush=True)
    rclone_upload(local_out, dst_remote)
    write_summary(title, profile, size_mb, dst_remote)
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    if _SHIPPER is not None:
        _SHIPPER.update(force=True, status="done", phase="complete", progress=100)
        _SHIPPER.log(f"DONE: {title} [{profile}] ({size_mb:.1f} MB)", force=True)
    print(f"DONE: {title} [{profile}]", flush=True)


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
        "-f", "concat", "-safe", "0", "-i", str(concat_txt),
        "-c", "copy", "-movflags", "+faststart", str(local_out),
    ])
    dst_remote = f"{item['remote']}:{item['root_dir']}/{item['target_rel']}"
    size_mb = local_out.stat().st_size / (1024 * 1024)
    title = item.get("title") or pretty_title(item["rel"])
    profile = item.get("profile", "1080p")
    rclone_upload(local_out, dst_remote)
    write_summary(title, f"{profile} (Turbo Split)", size_mb, dst_remote)
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    print(f"DONE STITCH: {title} [{profile}]", flush=True)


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
