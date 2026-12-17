#!/usr/bin/env python3
"""
Cloud URL -> Google Drive transfer worker with live progress reporting to GitHub Issue #1.
- Downloads via aria2c (16 connections, browser UA, retries)
- Auto-extracts ZIP / 7z / RAR when enabled
- Uploads via rclone move with anti-429 Drive pacing + resumable retries
- Parses live aria2c and rclone --stats-one-line output every ~3s for /admin progress bar
"""

import base64
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile

REPO = os.environ.get("GITHUB_REPOSITORY", "official-Arvind/cinema-nas-worker")
TOKEN = os.environ.get("GITHUB_TOKEN", "")
RUN_ID = str(os.environ.get("GITHUB_RUN_ID", "0"))
ISSUE_NUM = 1

ARIA_RE = re.compile(
    r"\[#\S+\s+([0-9.]+[A-Za-z]+)/([0-9.]+[A-Za-z]+)\((\d+)%\).*?DL:([0-9.]+[A-Za-z]+)(?:.*?ETA:(\S+?))?\]"
)
# Matches BOTH rclone --stats-one-line and standard stats lines
RCLONE_RE = re.compile(
    r"([0-9.]+\s*[A-Za-z]+)\s*/\s*([0-9.]+\s*[A-Za-z]+),\s*(\d+)%,\s*([0-9.]+\s*[A-Za-z]+/s),\s*ETA\s+(\S+)"
)


class ProgressReporter:
    def __init__(self, target: str, total_items: int):
        self.last_push = 0.0
        self.state = {
            "run_id": RUN_ID,
            "status": "running",
            "phase": "starting",
            "item_index": 1,
            "item_total": total_items,
            "filename": "",
            "target": target,
            "percent": 0.0,
            "downloaded": "",
            "total": "",
            "speed": "",
            "eta": "",
            "message": "Worker started...",
            "updated_at": "",
        }

    def push(self, force: bool = False, **kwargs):
        self.state.update(kwargs)
        now = time.time()
        if not force and (now - self.last_push) < 3.0:
            return
        self.last_push = now
        self.state["updated_at"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not TOKEN or REPO != "official-Arvind/cinema-nas-worker":
            return
        try:
            url = f"https://api.github.com/repos/{REPO}/issues/{ISSUE_NUM}"
            cur_map = {}
            try:
                greq = urllib.request.Request(
                    url,
                    headers={
                        "Authorization": f"Bearer {TOKEN}",
                        "Accept": "application/vnd.github+json",
                        "User-Agent": "cinema-nas-worker",
                    },
                )
                with urllib.request.urlopen(greq, timeout=6) as r:
                    body = json.loads(r.read()).get("body") or "{}"
                    parsed = json.loads(body)
                    if isinstance(parsed, dict):
                        cur_map = parsed
            except Exception:
                pass
            cur_map[RUN_ID] = self.state
            if len(cur_map) > 12:
                for k in sorted(cur_map.keys())[:-12]:
                    cur_map.pop(k, None)
            payload = json.dumps({"body": json.dumps(cur_map)}).encode("utf-8")
            preq = urllib.request.Request(
                url,
                data=payload,
                headers={
                    "Authorization": f"Bearer {TOKEN}",
                    "Accept": "application/vnd.github+json",
                    "Content-Type": "application/json",
                    "User-Agent": "cinema-nas-worker",
                },
                method="PATCH",
            )
            with urllib.request.urlopen(preq, timeout=8) as r:
                r.read()
        except Exception as e:
            print(f"[progress warn] {e}", flush=True)


def load_d1_drive_creds(remote_or_id: str):
    """Fetch OAuth credentials for any Drive linked in J CINEMA Admin Panel."""
    api_base = os.environ.get("CINEMA_API_BASE", "").strip().rstrip("/")
    sync_sec = os.environ.get("SYNC_SECRET", "").strip()
    if not api_base or not sync_sec:
        return None
    try:
        req = urllib.request.Request(
            f"{api_base}/api/sync/drives",
            headers={"X-Sync-Secret": sync_sec, "User-Agent": "JCinema-Transfer/1.0"},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        drives = data.get("drives") or []
        key = (remote_or_id or "").strip().lower()
        picked = None
        for d in drives:
            if key in (str(d.get("id") or "").lower(), str(d.get("name") or "").lower(), str(d.get("email") or "").lower()):
                picked = d
                break
        if not picked and key in ("", "auto", "drive") and drives:
            picked = drives[0]
        if picked and picked.get("refresh_token") and picked.get("client_id"):
            print("[drive] Authenticated linked Drive credential.", flush=True)
            return {
                "client_id": picked["client_id"],
                "client_secret": picked.get("client_secret", ""),
                "refresh_token": picked["refresh_token"],
                "access_token": "",
                "root_folder_id": "root",
                "team_drive": "",
            }
    except Exception as e:
        print(f"[drive warn] D1 lookup failed: {e}", flush=True)
    return None


def probe_remote_filename(url: str, ua: str) -> str:
    """Extract clean filename from Content-Disposition (prevents ENAMETOOLONG on signed URLs)."""
    for method, extra_hdr in (("HEAD", {}), ("GET", {"Range": "bytes=0-0"})):
        try:
            hdrs = {"User-Agent": ua, **extra_hdr}
            req = urllib.request.Request(url, method=method, headers=hdrs)
            with urllib.request.urlopen(req, timeout=15) as r:
                cd = r.headers.get("Content-Disposition") or ""
                if cd:
                    m = re.search(r"filename\*=UTF-8''([^;\r\n]+)", cd, re.I)
                    if m:
                        return os.path.basename(urllib.parse.unquote(m.group(1)).strip(' "\''))
                    m = re.search(r'filename="([^"]+)"', cd, re.I) or re.search(r"filename=([^;\r\n]+)", cd, re.I)
                    if m:
                        return os.path.basename(urllib.parse.unquote(m.group(1)).strip(' "\''))
                break
        except Exception:
            continue
    return ""


def sanitize_filename(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name or "").strip().strip(".")
    if len(name) > 180:
        stem, ext = os.path.splitext(name)
        name = stem[:170] + ext[:10]
    return name


def guess_name(url: str, custom_name: str) -> str:
    if custom_name:
        return custom_name
    path = urllib.parse.unquote(urllib.parse.urlsplit(url).path)
    base = os.path.basename(path)
    return base if base else url[:60]


def run_streamed(cmd, on_line):
    is_public = (REPO != "official-Arvind/cinema-nas-worker")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        errors="replace",
    )
    last_pub_log = 0.0
    for line in proc.stdout:
        if not is_public:
            sys.stdout.write(line)
            sys.stdout.flush()
        else:
            # Redact raw URLs/filenames on public runner; emit only safe % progress every 10s
            m = re.search(r"\((\d+%?)\).*?DL:([^\s\]]+)", line)
            now = time.time()
            if m and (now - last_pub_log) >= 10.0:
                last_pub_log = now
                print(f"[download] {m.group(1)} @ {m.group(2)}", flush=True)
        on_line(line)
    return proc.wait()


def resolve_urls_b64(raw_val: str) -> str:
    val = (raw_val or "").strip()
    if val.startswith("job:"):
        job_id = val[4:].strip()
        api_base = os.environ.get("CINEMA_API_BASE", "").strip().rstrip("/")
        sync_sec = os.environ.get("SYNC_SECRET", "").strip()
        req = urllib.request.Request(
            f"{api_base}/api/sync/transfer-job/{job_id}",
            headers={"X-Sync-Secret": sync_sec, "User-Agent": "JCinema-Transfer/1.0"},
        )
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        print("[job] Retrieved private transfer payload from vault.", flush=True)
        return str(data.get("urls_b64") or "")
    return val


def main():
    b64_payload = resolve_urls_b64(os.environ["URLS_B64"])
    raw_text = base64.b64decode(b64_payload).decode("utf-8", "ignore")
    remote = os.environ.get("TARGET_REMOTE", "Drive").strip() or "Drive"
    folder = os.environ.get("TARGET_FOLDER", "Movies").strip().strip("/")
    extract_zips = os.environ.get("EXTRACT_ZIPS", "true").strip().lower() in ("true", "1", "yes")
    dest_dir = f"{remote}:{folder}" if folder else f"{remote}:"

    items = []
    for raw in raw_text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            u, n = [p.strip() for p in line.split("|", 1)]
            items.append((u, n))
        else:
            items.append((line, ""))

    rep = ProgressReporter(dest_dir, len(items))
    rep.push(force=True, phase="starting", message=f"Queued {len(items)} item(s) -> {dest_dir}")

    ok, fail = 0, 0
    work_root = "/tmp/nas_work"
    os.makedirs(work_root, exist_ok=True)
    ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

    for idx, (url, custom_name) in enumerate(items, 1):
        fname_hint = guess_name(url, custom_name)
        print(f"\n=== Transfer item [{idx}/{len(items)}] ===", flush=True)
        item_dir = os.path.join(work_root, f"item_{idx}")
        shutil.rmtree(item_dir, ignore_errors=True)
        os.makedirs(item_dir, exist_ok=True)

        # Always download via aria2c first (16x parallel, resumable, clean Drive upload retry)
        rep.push(
            force=True, item_index=idx, filename=fname_hint,
            phase="downloading", percent=0.0, downloaded="", total="", speed="", eta="",
            message=f"Downloading {fname_hint}..."
        )
        aria = [
            "aria2c", "-x", "16", "-s", "16", "-k", "1M",
            "--file-allocation=none",
            "--allow-overwrite=true",
            "--auto-file-renaming=false",
            "--content-disposition-default-utf8=true",
            "--check-certificate=false",
            "--max-tries=5",
            "--retry-wait=3",
            f"--user-agent={ua}",
            "--console-log-level=notice",
            "--summary-interval=2",
            "-d", item_dir, url
        ]
        probed_name = sanitize_filename(probe_remote_filename(url, ua))
        effective_out = ""
        if custom_name:
            effective_out = sanitize_filename(custom_name)
            if not os.path.splitext(effective_out)[1] and probed_name and os.path.splitext(probed_name)[1]:
                effective_out += os.path.splitext(probed_name)[1]
        elif probed_name:
            effective_out = probed_name
        else:
            raw_base = os.path.basename(urllib.parse.unquote(urllib.parse.urlsplit(url).path))
            if len(raw_base) > 160 or not raw_base:
                effective_out = f"video_{idx}_{int(time.time())}.mkv"
        if effective_out:
            fname_hint = effective_out
            aria.extend(["-o", effective_out])

        def on_aria(line):
            m = ARIA_RE.search(line)
            if m:
                rep.push(
                    phase="downloading",
                    downloaded=m.group(1),
                    total=m.group(2),
                    percent=float(m.group(3)),
                    speed=m.group(4) + "/s",
                    eta=m.group(5) or "",
                    message=f"Downloading {fname_hint}",
                )

        rc = run_streamed(aria, on_aria)
        if rc != 0:
            print(f"[download] aria2c -x16 failed (rc={rc}); retrying single-connection...", flush=True)
            shutil.rmtree(item_dir, ignore_errors=True)
            os.makedirs(item_dir, exist_ok=True)
            aria_single = [
                "aria2c", "-x", "1", "-s", "1",
                "--file-allocation=none",
                "--allow-overwrite=true",
                "--auto-file-renaming=false",
                "--content-disposition-default-utf8=true",
                "--check-certificate=false",
                "--max-tries=3",
                "--retry-wait=2",
                f"--user-agent={ua}",
                "--console-log-level=notice",
                "--summary-interval=2",
                "-d", item_dir, url
            ]
            if effective_out:
                aria_single.extend(["-o", effective_out])
            rc = run_streamed(aria_single, on_aria)

        if rc != 0:
            print(f"[download] aria2c single failed (rc={rc}); trying curl fallback...", flush=True)
            shutil.rmtree(item_dir, ignore_errors=True)
            os.makedirs(item_dir, exist_ok=True)
            curl_out = os.path.join(item_dir, effective_out or f"file_{idx}_{int(time.time())}.bin")
            curl_proc = subprocess.run(
                [
                    "curl", "-sS", "-f", "-L",
                    "--retry", "3", "--retry-delay", "2",
                    "-A", ua,
                    "-w", "%{http_code}",
                    "-o", curl_out,
                    url,
                ],
                capture_output=True,
                text=True,
            )
            http_code = (curl_proc.stdout or "").strip() or "unknown"
            if curl_proc.returncode == 0 and os.path.exists(curl_out) and os.path.getsize(curl_out) > 0:
                print(f"[download] curl fallback succeeded (HTTP {http_code})", flush=True)
                rc = 0
            else:
                print(f"[FAIL] Download failed after all fallbacks (curl rc={curl_proc.returncode}, HTTP {http_code})", flush=True)
                rc = curl_proc.returncode or 1

        if rc != 0:
            fail += 1
            rep.push(force=True, phase="failed", message=f"Download failed (rc={rc}) for {fname_hint}")
            shutil.rmtree(item_dir, ignore_errors=True)
            continue

        downloaded_files = [f for f in os.listdir(item_dir) if not f.endswith(".aria2")]
        if downloaded_files:
            fname_hint = downloaded_files[0]

        from gdrive_resumable import GDriveClient, load_rclone_drive_section
        drive_creds = load_d1_drive_creds(remote) or load_rclone_drive_section(remote)

        streamed_zip_done = False
        if extract_zips:
            for fname in list(downloaded_files):
                fpath = os.path.join(item_dir, fname)
                if os.path.isfile(fpath) and (fname.lower().endswith(".zip") or zipfile.is_zipfile(fpath)):
                    if drive_creds:
                        # Stream-extract & upload ONE member at a time so huge 4K season ZIPs never double disk usage!
                        try:
                            client = GDriveClient(drive_creds)
                            with zipfile.ZipFile(fpath, "r") as zf:
                                members = [m for m in zf.infolist() if not m.is_dir() and not os.path.basename(m.filename).startswith(".")]
                                print(f"[ZIP-STREAM] Archive with {len(members)} file(s) -> extracting & uploading 1-by-1", flush=True)
                                for m_idx, info in enumerate(members, 1):
                                    clean_rel = info.filename.lstrip("/").replace("..", "")
                                    fn = os.path.basename(clean_rel)
                                    rel_dir = os.path.dirname(clean_rel)
                                    sub_folder = folder if not rel_dir else (f"{folder}/{rel_dir}" if folder else rel_dir)
                                    rep.push(force=True, filename=fn, phase="extracting", percent=0.0, speed="", eta="", message=f"Extracting [{m_idx}/{len(members)}] {fn}...")
                                    ext_tmp = os.path.join(item_dir, "_ext_one")
                                    shutil.rmtree(ext_tmp, ignore_errors=True)
                                    os.makedirs(ext_tmp, exist_ok=True)
                                    extracted_p = zf.extract(info, ext_tmp)
                                    def on_gd_prog(pct, done_s, tot_s, spd_s, eta_s, extra_msg, _fn=fn, _sf=sub_folder, _mi=m_idx, _mt=len(members)):
                                        rep.push(
                                            phase="uploading",
                                            filename=_fn,
                                            downloaded=done_s,
                                            total=tot_s,
                                            percent=float(pct),
                                            speed=spd_s,
                                            eta=eta_s,
                                            message=extra_msg or f"Uploading [{_mi}/{_mt}] {_fn} -> {remote}:{_sf}",
                                        )
                                    client.upload_file_resumable(extracted_p, sub_folder, remote_name=fn, on_progress=on_gd_prog)
                                    shutil.rmtree(ext_tmp, ignore_errors=True)
                            os.remove(fpath)
                            streamed_zip_done = True
                            ok += 1
                        except Exception as e:
                            print(f"[FAIL] Streamed ZIP extract/upload error: {e}", flush=True)
                            fail += 1
                            rep.push(force=True, phase="failed", message=f"ZIP transfer failed: {e}")
                            streamed_zip_done = True
                    else:
                        rep.push(force=True, filename=fname, phase="extracting", percent=100.0, speed="", eta="", message=f"Extracting {fname}...")
                        urc = subprocess.run(["unzip", "-o", "-q", fpath, "-d", item_dir]).returncode
                        if urc == 0:
                            os.remove(fpath)
                elif os.path.isfile(fpath) and fname.lower().endswith((".7z", ".rar")):
                    rep.push(force=True, filename=fname, phase="extracting", percent=100.0, speed="", eta="", message=f"Extracting {fname}...")
                    urc = subprocess.run(["7z", "x", "-y", f"-o{item_dir}", fpath]).returncode
                    if urc == 0:
                        os.remove(fpath)

        if streamed_zip_done:
            shutil.rmtree(item_dir, ignore_errors=True)
            continue

        # Upload to Google Drive via true resumable Drive v3 uploader (survives HTTP 429 without restarting!)
        rep.push(
            force=True, item_index=idx, filename=fname_hint,
            phase="uploading", percent=0.0, downloaded="", total="", speed="", eta="",
            message=f"Uploading {fname_hint} -> {dest_dir}"
        )

        if drive_creds:
            try:
                client = GDriveClient(drive_creds)
                files_to_upload = []
                for root_d, _, fnames in os.walk(item_dir):
                    for fn in sorted(fnames):
                        if fn.endswith(".aria2"):
                            continue
                        full_p = os.path.join(root_d, fn)
                        rel_dir = os.path.relpath(root_d, item_dir)
                        sub_folder = folder if rel_dir == "." else (f"{folder}/{rel_dir}" if folder else rel_dir)
                        files_to_upload.append((full_p, sub_folder, fn))

                for full_p, sub_folder, fn in files_to_upload:
                    def on_gd_prog(pct, done_s, tot_s, spd_s, eta_s, extra_msg, _fn=fn, _sf=sub_folder):
                        rep.push(
                            phase="uploading",
                            filename=_fn,
                            downloaded=done_s,
                            total=tot_s,
                            percent=float(pct),
                            speed=spd_s,
                            eta=eta_s,
                            message=extra_msg or f"Uploading {_fn} -> {remote}:{_sf}",
                        )
                    client.upload_file_resumable(full_p, sub_folder, remote_name=fn, on_progress=on_gd_prog)
                ok += 1
            except Exception as e:
                print(f"[FAIL] Resumable Drive upload error: {e}", flush=True)
                fail += 1
                rep.push(force=True, phase="failed", message=f"Drive upload failed: {e}")
        else:
            def on_up(line):
                m = RCLONE_RE.search(line)
                if m:
                    rep.push(
                        phase="uploading",
                        downloaded=m.group(1),
                        total=m.group(2),
                        percent=float(m.group(3)),
                        speed=m.group(4),
                        eta=m.group(5),
                        message=f"Uploading {fname_hint} -> {dest_dir}",
                    )

            up = run_streamed(
                [
                    "rclone", "move", item_dir, dest_dir,
                    "--drive-chunk-size", "512M",
                    "--tpslimit", "1",
                    "--tpslimit-burst", "2",
                    "--drive-pacer-min-sleep", "500ms",
                    "--drive-pacer-burst", "10",
                    "--bwlimit", "40M",
                    "--transfers", "1",
                    "--retries", "5",
                    "--low-level-retries", "10",
                    "--retries-sleep", "30s",
                    "--stats=2s",
                    "--stats-one-line",
                    "-v",
                ],
                on_up,
            )
            if up == 0:
                ok += 1
            else:
                fail += 1
                rep.push(force=True, phase="failed", message=f"Drive upload failed (rc={up})")

        shutil.rmtree(item_dir, ignore_errors=True)

    final_status = "success" if (fail == 0 and ok > 0) else ("failed" if ok == 0 else "partial")
    rep.push(
        force=True,
        status=final_status,
        phase="done" if final_status == "success" else "failed",
        percent=100.0 if final_status == "success" else rep.state["percent"],
        speed="",
        eta="",
        message=f"Done! {ok} uploaded, {fail} failed -> {dest_dir}",
    )
    print(f"\nDONE! Success={ok} Failed={fail}", flush=True)
    if fail > 0 and ok == 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
