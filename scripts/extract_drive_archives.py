#!/usr/bin/env python3
"""
Extract any archive files (.zip, .rar, .7z, .tar.*, .gz, .bz2, .xz, .iso)
from 'J Cinema Archives' (and any archives inside 'J Cinema/') across all enabled Google Drives:
- Downloads archive at datacenter speed to local temp dir
- Extracts universally via unzip / 7z / tar / unrar
- Uploads every extracted video file directly to strict 2-folder layout:
    * Movies -> J Cinema/Movies (flat)
    * Shows  -> J Cinema/Shows/<Show Name> (flat inside show folder)
- Permanently deletes the source archive on Google Drive ONLY after >= 1 video file is verified uploaded
- Permanently deletes empty 'J Cinema Archives' folder after all archives inside it are processed
- Sanitized public-safe logs (never logs filenames, emails, or tokens)
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.parse
import urllib.request
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gdrive_resumable import GDriveClient

API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "")
VIDEO_EXTS = {".mkv", ".mp4", ".avi", ".mov", ".webm", ".m4v", ".ts", ".flv", ".wmv"}
ARCHIVE_EXTS = (".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".gz", ".bz2", ".xz", ".iso")


def http_json(url, method="GET", headers=None, body=None, timeout=30):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    hdrs = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"}; hdrs.update(headers or {}); req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def is_archive(name: str) -> bool:
    low = (name or "").lower()
    return any(low.endswith(ext) for ext in ARCHIVE_EXTS)


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", name)
    return re.sub(r"\s+", " ", name).strip(" .")


def compute_target_folder(filename: str) -> str:
    """Strict 2-folder rule: Movies -> J Cinema/Movies, Shows -> J Cinema/Shows/<Show Name>."""
    stem = os.path.splitext(filename)[0]
    clean = re.sub(r"[._]+", " ", stem)
    sm = re.search(r"(?i)\bS(\d{1,2})\s*E(\d{1,3})\b", clean)
    if not sm:
        sm = re.search(r"(?i)\bSeason\s*(\d{1,2})\s*Episode\s*(\d{1,3})\b", clean)
    if sm:
        show_raw = clean[:sm.start()].strip(" -–—[]()")
        show_raw = re.sub(r"(?i)\b(19\d{2}|20\d{2})\b", "", show_raw).strip(" -–—[]()")
        show_name = sanitize_filename(re.sub(r"\s+", " ", show_raw).strip() or "Unknown Show")
        return f"J Cinema/Shows/{show_name}"
    return "J Cinema/Movies"


def extract_universal(archive_path: str, out_dir: str) -> bool:
    os.makedirs(out_dir, exist_ok=True)
    fl = archive_path.lower()
    if any(fl.endswith(e) for e in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")) or tarfile.is_tarfile(archive_path):
        try:
            with tarfile.open(archive_path, "r:*") as tf:
                for m in tf.getmembers():
                    if m.name.startswith("/") or ".." in m.name:
                        continue
                    tf.extract(m, out_dir)
            return True
        except Exception:
            pass
    if fl.endswith(".zip") or zipfile.is_zipfile(archive_path):
        if subprocess.run(["unzip", "-o", "-q", archive_path, "-d", out_dir]).returncode == 0:
            return True
    if subprocess.run(["7z", "x", "-y", f"-o{out_dir}", archive_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        return True
    if fl.endswith(".rar"):
        if subprocess.run(["unrar", "x", "-o+", archive_path, out_dir], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
            return True
    return False


def gdrive_list(tok: str, q: str):
    items, pt = [], None
    while True:
        params = {"q": q, "fields": "nextPageToken,files(id,name,mimeType,size)", "pageSize": 200}
        if pt:
            params["pageToken"] = pt
        url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params)
        r = http_json(url, headers={"Authorization": f"Bearer {tok}"})
        items.extend(r.get("files") or [])
        pt = r.get("nextPageToken")
        if not pt:
            break
    return items


def gdrive_download_file(tok: str, file_id: str, dest_path: str):
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=120) as resp, open(dest_path, "wb") as out:
        while True:
            chunk = resp.read(8 * 1024 * 1024)
            if not chunk:
                break
            out.write(chunk)


def gdrive_delete_permanent(tok: str, file_id: str):
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}"
    req = urllib.request.Request(url, method="DELETE", headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()


def main():
    if not SYNC_SECRET:
        raise SystemExit("SYNC_SECRET missing")

    meta = http_json(f"{API_BASE}/api/sync/drives", headers={"X-Sync-Secret": SYNC_SECRET})
    drives = meta.get("drives") or []
    print(f"Loaded {len(drives)} enabled Drive(s).", flush=True)

    work_root = "/tmp/jc_extract"
    total_extracted_videos = 0
    total_deleted_archives = 0

    # Always keep a handle to Primary Drive (5 TB) so low-quota secondary drives extract cleanly into Primary Drive
    primary_drive = next((x for x in drives if x.get("id") == "drive_primary"), drives[0] if drives else None)
    primary_client = GDriveClient({
        "client_id": primary_drive["client_id"],
        "client_secret": primary_drive["client_secret"],
        "refresh_token": primary_drive["refresh_token"],
    }) if primary_drive else None

    for idx, d in enumerate(drives, start=1):
        print(f"=== Processing Drive #{idx} ===", flush=True)
        client = GDriveClient({
            "client_id": d["client_id"],
            "client_secret": d["client_secret"],
            "refresh_token": d["refresh_token"],
        })
        upload_client = primary_client or client
        client.ensure_token(); tok = client.access_token

        # Find 'J Cinema Archives' folder(s) at root (and legacy '_Archives' if any inside J Cinema)
        arc_folders = gdrive_list(tok, "name = 'J Cinema Archives' and mimeType = 'application/vnd.google-apps.folder' and trashed = false")
        jc_roots = gdrive_list(tok, "name = 'J Cinema' and mimeType = 'application/vnd.google-apps.folder' and trashed = false")
        if jc_roots:
            legacy = gdrive_list(tok, f"'{jc_roots[0]['id']}' in parents and name = '_Archives' and mimeType = 'application/vnd.google-apps.folder' and trashed = false")
            arc_folders.extend(legacy)

        print(f"  Found {len(arc_folders)} archive folder(s).", flush=True)
        for af in arc_folders:
            children = gdrive_list(tok, f"'{af['id']}' in parents and trashed = false")
            archives = [c for c in children if c.get("mimeType") != "application/vnd.google-apps.folder" and is_archive(c.get("name", ""))]
            print(f"  Archive folder contains {len(archives)} archive file(s).", flush=True)

            for arc in archives:
                sz_mb = int(arc.get("size") or 0) / (1024 * 1024)
                print(f"  -> Downloading archive ({sz_mb:.1f} MB)...", flush=True)
                shutil.rmtree(work_root, ignore_errors=True)
                os.makedirs(work_root, exist_ok=True)

                ext = "".join(pathlib.PurePosixPath(arc["name"]).suffixes[-2:]).lower() or ".zip"
                local_arc = os.path.join(work_root, f"archive{ext}")
                extract_dir = os.path.join(work_root, "out")

                client.ensure_token(); tok = client.access_token
                gdrive_download_file(tok, arc["id"], local_arc)
                print("  -> Extracting archive...", flush=True)
                ok = extract_universal(local_arc, extract_dir)
                # Remove local archive immediately to keep disk headroom high
                if os.path.exists(local_arc):
                    os.remove(local_arc)

                if not ok:
                    print("  [ERROR] Extraction failed; keeping remote archive intact.", flush=True)
                    shutil.rmtree(work_root, ignore_errors=True)
                    continue

                # Find all extracted video files
                vids = []
                for root_d, _, files in os.walk(extract_dir):
                    for fn in sorted(files):
                        fp = os.path.join(root_d, fn)
                        if pathlib.PurePosixPath(fn).suffix.lower() in VIDEO_EXTS and os.path.getsize(fp) > 10 * 1024 * 1024:
                            vids.append((fp, fn))

                print(f"  -> Found {len(vids)} playable video file(s) inside archive.", flush=True)
                if not vids:
                    print("  [WARN] No video files found; keeping remote archive intact.", flush=True)
                    shutil.rmtree(work_root, ignore_errors=True)
                    continue

                uploaded_ok = 0
                for fp, fn in vids:
                    target_folder = compute_target_folder(fn)
                    v_mb = os.path.getsize(fp) / (1024 * 1024)
                    kind = "Shows" if target_folder.startswith("J Cinema/Shows/") else "Movies"
                    print(f"  -> Uploading extracted video ({v_mb:.1f} MB) -> {kind}...", flush=True)
                    fid = upload_client.upload_file_resumable(fp, target_folder, remote_name=fn)
                    if fid:
                        uploaded_ok += 1
                        total_extracted_videos += 1
                    # Free local disk immediately after each file uploads
                    os.remove(fp)

                if uploaded_ok == len(vids):
                    client.ensure_token(); tok = client.access_token
                    gdrive_delete_permanent(tok, arc["id"])
                    total_deleted_archives += 1
                    print(f"  -> Verified {uploaded_ok}/{len(vids)} uploaded; permanently deleted source archive.", flush=True)
                else:
                    print(f"  [WARN] Only {uploaded_ok}/{len(vids)} uploaded; keeping remote archive.", flush=True)

                shutil.rmtree(work_root, ignore_errors=True)

            # Delete archive folder permanently if now empty
            client.ensure_token(); tok = client.access_token
            remaining = gdrive_list(tok, f"'{af['id']}' in parents and trashed = false")
            if not remaining:
                gdrive_delete_permanent(tok, af["id"])
                print("  -> Permanently deleted empty archive folder.", flush=True)
            else:
                print(f"  -> Archive folder still has {len(remaining)} item(s); keeping.", flush=True)

    print(f"Done! Extracted & uploaded {total_extracted_videos} video(s), permanently deleted {total_deleted_archives} archive(s).", flush=True)


if __name__ == "__main__":
    main()
