#!/usr/bin/env python3
"""
J CINEMA — GitHub Actions Browser-Native Multi-Audio Extractor
Scans catalog items from /api/catalog, checks multi-audio MKV/MP4 files via ffprobe,
extracts every audio stream into lightweight 128k AAC .m4a files on Drive (.jcinema_audio/<media_id>/),
and registers them at POST /api/sync/audio-tracks so Chrome/Android/Safari switch languages 100% in-browser!
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.request

API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "")
MAX_ITEMS = int(os.environ.get("MAX_ITEMS", "10"))
TMP_DIR = pathlib.Path("/tmp/jcinema_audio")

LANG_MAP = {
    "hin": "Hindi", "hi": "Hindi", "eng": "English", "en": "English",
    "jpn": "Japanese", "ja": "Japanese", "tam": "Tamil", "ta": "Tamil",
    "tel": "Telugu", "te": "Telugu", "mal": "Malayalam", "ml": "Malayalam",
    "kan": "Kannada", "kn": "Kannada", "ben": "Bengali", "bn": "Bengali",
    "kor": "Korean", "ko": "Korean", "spa": "Spanish", "es": "Spanish",
    "fre": "French", "fra": "French", "fr": "French", "ger": "German",
    "deu": "German", "de": "German", "chi": "Chinese", "zho": "Chinese",
    "zh": "Chinese", "und": "Original",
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

def get_rclone_file_id(remote_path):
    res = subprocess.run(["rclone", "lsjson", remote_path], capture_output=True, text=True)
    if res.returncode != 0 or not res.stdout.strip():
        return ""
    arr = json.loads(res.stdout)
    return arr[0].get("ID", "") if arr else ""

def process_media(item):
    media_id = item["id"]
    drive_id = item.get("drive_id") or "drive_primary"
    gdrive_id = str(item.get("gdrive_file_id") or "")
    raw_path = item.get("file_path") or item.get("raw_path") or ""
    if drive_id == "gphotos" or gdrive_id.startswith("http") or raw_path.startswith("GooglePhotos/"):
        return False
    if not raw_path:
        return False
    # Check if already extracted
    try:
        existing = api_get(f"/api/audio-tracks/{media_id}")
        if existing.get("tracks") and len(existing["tracks"]) >= 2:
            print(f"[SKIP] {item.get('title')} ({media_id}) already has {len(existing['tracks'])} browser audio tracks")
            return False
    except Exception:
        pass

    stream_url = f"{API_BASE}/stream/{media_id}?variant=original"
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=index,codec_name,channels:stream_tags=language,title",
         "-of", "json", stream_url],
        capture_output=True, text=True, timeout=60,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        print(f"[PROBE FAIL] {item.get('title')}: {probe.stderr[:160]}")
        return False
    streams = json.loads(probe.stdout).get("streams") or []
    if len(streams) < 2:
        print(f"[1-TRACK] {item.get('title')} has only {len(streams)} audio track(s) -> skipping")
        return False

    print(f"[MULTI-AUDIO] {item.get('title')} ({media_id}) has {len(streams)} audio tracks! Extracting AAC...")
    shutil.rmtree(TMP_DIR, ignore_errors=True)
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    ext = pathlib.PurePosixPath(raw_path).suffix or ".mkv"
    local_in = TMP_DIR / f"input{ext}"
    dl = subprocess.run(
        ["rclone", "copyto", f"Drive:{raw_path}", str(local_in),
         "--drive-chunk-size", "256M", "--multi-thread-streams", "8"],
        capture_output=True, text=True,
    )
    if dl.returncode != 0:
        print(f"[DL FAIL] Drive:{raw_path}: {dl.stderr[:200]}")
        return False

    out_tracks = []
    for pos, st in enumerate(streams):
        tags = st.get("tags") or {}
        lang_raw = (tags.get("language") or "und").lower().split("-")[0]
        lang_name = LANG_MAP.get(lang_raw, lang_raw.upper() if lang_raw != "und" else f"Track {pos + 1}")
        title_tag = (tags.get("title") or "").strip()
        ch = int(st.get("channels") or 2)
        ch_str = "5.1" if ch == 6 else ("7.1" if ch == 8 else "2.0")
        label = f"{lang_name} ({title_tag}) • AAC" if (title_tag and lang_name.lower() not in title_tag.lower()) else f"{lang_name} • {ch_str} → AAC"

        fname = f"track_{pos}_{lang_raw}.m4a"
        local_m4a = TMP_DIR / fname
        cmd = [
            "ffmpeg", "-hide_banner", "-y", "-nostdin",
            "-i", str(local_in),
            "-vn", "-sn", "-map", f"0:a:{pos}",
            "-c:a", "aac", "-ac", "2", "-b:a", "128k",
            "-movflags", "+faststart",
            str(local_m4a),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 or not local_m4a.exists():
            print(f"  [ERR] track {pos}: {r.stderr[-160:]}")
            continue
        remote_m4a = f"Drive:.jcinema_audio/{media_id}/{fname}"
        subprocess.run(["rclone", "copyto", str(local_m4a), remote_m4a, "--retries", "3"], check=True)
        fid = get_rclone_file_id(remote_m4a)
        if fid:
            out_tracks.append({
                "index": pos,
                "lang": lang_raw,
                "label": label,
                "file_id": fid,
                "drive_id": "drive_primary",
                "url": f"/stream-audio/drive_primary/{fid}",
            })
            print(f"  [OK] {label} -> {fid}")

    shutil.rmtree(TMP_DIR, ignore_errors=True)
    if len(out_tracks) >= 2:
        res = api_post("/api/sync/audio-tracks", {"media_id": media_id, "tracks": out_tracks})
        print(f"[REGISTERED] {item.get('title')}: {res}")
        return True
    return False

def main():
    cat = api_get("/api/catalog")
    items = cat.get("items") or []
    print(f"Loaded {len(items)} catalog items")
    done = 0
    for it in items:
        if done >= MAX_ITEMS:
            break
        try:
            if process_media(it):
                done += 1
        except Exception as e:
            print(f"[WARN] {it.get('title')}: {e}")
    print(f"Finished! Extracted multi-audio tracks for {done} item(s).")

if __name__ == "__main__":
    main()
