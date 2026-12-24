#!/usr/bin/env python3
"""
J CINEMA — 20x Parallel Browser-Native Multi-Audio & AC3/EAC3/DTS Fixer
- Extracts ALL audio streams into crisp 192k stereo AAC .m4a (+faststart) on Drive (.jcinema_audio/<media_id>/)
- Handles BOTH multi-audio movies (>=2 tracks) AND single-track non-browser codecs (AC3, E-AC3, DTS, TrueHD, FLAC)
  so NO movie ever plays silent in Chrome/Android/Safari!
- Uses anti-429 GDriveClient resumable upload + registers tracks into Cloudflare D1 (/api/sync/audio-tracks).
"""
import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request

from gdrive_resumable import GDriveClient, load_rclone_drive_section

API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "")
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "20"))
TMP_DIR = pathlib.Path("/tmp/jcinema_audio")
BROWSER_NATIVE_CODECS = {"aac", "mp3", "opus", "vorbis"}

LANG_MAP = {
    "hin": "Hindi", "hi": "Hindi", "eng": "English", "en": "English",
    "jpn": "Japanese", "ja": "Japanese", "tam": "Tamil", "ta": "Tamil",
    "tel": "Telugu", "te": "Telugu", "mal": "Malayalam", "ml": "Malayalam",
    "kan": "Kannada", "kn": "Kannada", "ben": "Bengali", "bn": "Bengali",
    "kor": "Korean", "ko": "Korean", "spa": "Spanish", "es": "Spanish",
    "fre": "French", "fra": "French", "fr": "French", "ger": "German",
    "deu": "German", "de": "German", "chi": "Chinese", "zho": "Chinese",
    "zh": "Chinese", "mar": "Marathi", "guj": "Gujarati", "pan": "Punjabi",
    "und": "Original",
}


def api_get(path):
    req = urllib.request.Request(f"{API_BASE}{path}", headers={"User-Agent": "JCinema-AudioBot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def api_post(path, payload):
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Sync-Secret": SYNC_SECRET,
            "User-Agent": "JCinema-AudioBot/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def discover_pending():
    cat = api_get("/api/catalog")
    items = cat.get("items") or []
    pending = []
    for it in items:
        mid = it.get("id") or ""
        drive_id = it.get("drive_id") or "drive_primary"
        raw_path = it.get("file_path") or ""
        if not mid or not raw_path or drive_id == "gphotos" or raw_path.startswith("GooglePhotos/"):
            continue
        try:
            ex = api_get(f"/api/audio-tracks/{mid}")
            if ex.get("tracks") and len(ex["tracks"]) >= 1:
                continue
        except Exception:
            pass
        title = f"{it.get('show_name')} S{int(it.get('season') or 1):02d}E{int(it.get('episode') or 1):02d}" if it.get("show_name") else (it.get("title") or mid)
        pending.append({
            "id": mid,
            "title": title[:55],
            "drive_id": drive_id,
            "file_path": raw_path,
            "is_movie": it.get("media_type") == "movie",
        })
    # Prioritize movies first (largest multi-audio impact), then episodes
    pending.sort(key=lambda x: (0 if x["is_movie"] else 1, x["title"].lower()))
    return pending[:MAX_ITEMS]


def process_single(item):
    media_id = item["id"]
    title = item.get("title") or media_id
    drive_id = item.get("drive_id") or "drive_primary"
    raw_path = (item.get("file_path") or "").lstrip("/")

    stream_url = f"{API_BASE}/stream/{media_id}?variant=original&fullrange=1"
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-headers", "User-Agent: JCinema-AudioBot/1.0\r\n",
            "-select_streams", "a",
            "-show_entries", "stream=index,codec_name,channels:stream_tags=language,title",
            "-of", "json", stream_url,
        ],
        capture_output=True, text=True, timeout=90,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        print(f"[PROBE FAIL] {title}: {probe.stderr[:200]}", flush=True)
        return False

    streams = json.loads(probe.stdout).get("streams") or []
    if not streams:
        print(f"[NO AUDIO] {title}: 0 audio streams", flush=True)
        return False

    codecs = [(s.get("codec_name") or "").lower() for s in streams]
    needs_codec_fix = any(c not in BROWSER_NATIVE_CODECS for c in codecs)
    if len(streams) < 2 and not needs_codec_fix:
        print(f"[NATIVE-OK] {title} has 1 browser-native track ({codecs[0]}) -> registering native marker", flush=True)
        tags = streams[0].get("tags") or {}
        lang_raw = (tags.get("language") or "und").lower().split("-")[0]
        lang_name = LANG_MAP.get(lang_raw, lang_raw.upper() if lang_raw != "und" else "Original")
        api_post("/api/sync/audio-tracks", {
            "media_id": media_id,
            "tracks": [{"index": 0, "lang": lang_raw, "label": f"{lang_name} • Native AAC", "native": True, "url": ""}],
        })
        return True

    print(f"[EXTRACTING] {title} ({media_id}): {len(streams)} tracks, codecs={codecs}", flush=True)
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)

    # Download source locally if on primary Drive (blazing fast rclone) else read directly from HTTP stream!
    ext = pathlib.PurePosixPath(raw_path).suffix or ".mkv"
    local_in = TMP_DIR / f"input{ext}"
    input_spec = []
    if drive_id == "drive_primary":
        rclone_src = f"Drive:J Cinema/{raw_path}" if not raw_path.startswith("J Cinema/") else f"Drive:{raw_path}"
        dl = subprocess.run(
            ["rclone", "copyto", rclone_src, str(local_in), "--drive-chunk-size", "256M", "--multi-thread-streams", "12"],
            capture_output=True, text=True,
        )
        if dl.returncode == 0 and local_in.exists() and local_in.stat().st_size > 100_000:
            input_spec = ["-i", str(local_in)]
        else:
            print(f"  [rclone fallback to HTTP stream]: {dl.stderr[:160]}", flush=True)
    if not input_spec:
        input_spec = ["-headers", "User-Agent: JCinema-AudioBot/1.0\r\n", "-i", stream_url]

    # Single-pass ffmpeg extraction of ALL audio tracks simultaneously!
    cmd = ["ffmpeg", "-hide_banner", "-y", "-nostdin", *input_spec]
    track_plans = []
    seen_labels = {}
    for pos, st in enumerate(streams[:8]):
        tags = st.get("tags") or {}
        lang_raw = (tags.get("language") or "und").lower().split("-")[0]
        lang_name = LANG_MAP.get(lang_raw, lang_raw.upper() if lang_raw != "und" else f"Track {pos + 1}")
        title_tag = (tags.get("title") or "").strip()
        ch = int(st.get("channels") or 2)
        ch_str = "5.1" if ch == 6 else ("7.1" if ch == 8 else "2.0")
        codec = (st.get("codec_name") or "").upper()
        base_lbl = f"{lang_name} ({title_tag[:22]})" if (title_tag and lang_name.lower() not in title_tag.lower() and not title_tag.lower().startswith("audio")) else f"{lang_name} • {ch_str}"
        if base_lbl in seen_labels:
            seen_labels[base_lbl] += 1
            label = f"{base_lbl} #{seen_labels[base_lbl]}"
        else:
            seen_labels[base_lbl] = 1
            label = base_lbl
        fname = f"track_{pos}_{lang_raw}.m4a"
        local_m4a = TMP_DIR / fname
        cmd.extend(["-map", f"0:a:{pos}", "-vn", "-sn", "-c:a", "aac", "-ac", "2", "-b:a", "192k", "-movflags", "+faststart", str(local_m4a)])
        track_plans.append((pos, lang_raw, label, codec, fname, local_m4a))

    print(f"  Running single-pass ffmpeg for {len(track_plans)} track(s)...", flush=True)
    r = subprocess.run(cmd, capture_output=True, text=True)
    if local_in.exists():
        local_in.unlink(missing_ok=True)
    if r.returncode != 0:
        print(f"  [FFMPEG ERR]: {r.stderr[-300:]}", flush=True)
        return False

    creds = load_rclone_drive_section("Drive")
    client = GDriveClient(creds) if creds else None
    out_tracks = []
    folder_path = f".jcinema_audio/{media_id}"

    for pos, lang_raw, label, codec, fname, local_m4a in track_plans:
        if not local_m4a.exists() or local_m4a.stat().st_size < 10_000:
            continue
        fid = ""
        if client:
            fid = client.upload_file_resumable(str(local_m4a), folder_path, remote_name=fname, chunk_size=32 * 1024 * 1024)
        else:
            remote_m4a = f"Drive:{folder_path}/{fname}"
            subprocess.run(["rclone", "copyto", str(local_m4a), remote_m4a, "--retries", "5"], check=True)
            res_id = subprocess.run(["rclone", "lsjson", remote_m4a], capture_output=True, text=True)
            arr = json.loads(res_id.stdout) if res_id.returncode == 0 and res_id.stdout.strip() else []
            fid = arr[0].get("ID", "") if arr else ""
        if fid and fid != "ok":
            out_tracks.append({
                "index": pos,
                "lang": lang_raw,
                "label": label,
                "codec": codec,
                "force_ext": codec.lower() not in BROWSER_NATIVE_CODECS,
                "file_id": fid,
                "drive_id": "drive_primary",
                "url": f"/stream-audio/drive_primary/{fid}",
            })
            print(f"  [OK] {label} ({codec} -> AAC 192k) -> {fid}", flush=True)

    shutil.rmtree(TMP_DIR, ignore_errors=True)
    if out_tracks:
        res = api_post("/api/sync/audio-tracks", {"media_id": media_id, "tracks": out_tracks})
        print(f"[REGISTERED] {title}: {len(out_tracks)} tracks -> {res}", flush=True)
        return True
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--discover", action="store_true")
    ap.add_argument("--single", type=str, default="")
    args = ap.parse_args()
    if args.discover:
        print(json.dumps(discover_pending(), separators=(",", ":")))
        return
    if args.single:
        ok = process_single(json.loads(args.single))
        if not ok:
            sys.exit(1)
        return
    for it in discover_pending():
        try:
            process_single(it)
        except Exception as e:
            print(f"[WARN] {it.get('title')}: {e}", flush=True)


if __name__ == "__main__":
    main()
