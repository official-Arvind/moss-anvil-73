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
import tarfile
import zipfile
from live_logger import LiveLogShipper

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
        self.shipper = LiveLogShipper(job_name="transfer", movie_title="")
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
        self.shipper.update(
            force=force,
            movie_title=self.state.get("filename") or "",
            status=self.state.get("status", "running"),
            phase=self.state.get("phase", ""),
            percent=self.state.get("percent", 0.0),
            speed=self.state.get("speed", ""),
            eta=self.state.get("eta", ""),
        )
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



ARCHIVE_EXTS = (
    ".zip", ".rar", ".7z", ".tar", ".tar.gz", ".tgz",
    ".tar.bz2", ".tbz2", ".tar.xz", ".txz", ".gz", ".bz2", ".xz", ".iso"
)

def is_archive_file(fname: str, fpath: str = "") -> bool:
    fl = (fname or "").lower()
    if any(fl.endswith(ext) for ext in ARCHIVE_EXTS):
        return True
    if fpath and os.path.isfile(fpath):
        try:
            if zipfile.is_zipfile(fpath) or tarfile.is_tarfile(fpath):
                return True
        except Exception:
            pass
    return False

def ensure_jcinema_folder(folder: str) -> str:
    f = (folder or "Movies").strip().strip("/")
    if not f:
        return "J Cinema/Movies"
    if f.lower() == "j cinema" or f.lower().startswith("j cinema/"):
        return f
    return f"J Cinema/{f}"

def compute_organized_subfolder(base_folder: str, filename: str) -> str:
    """Enforce strict 2-folder Drive structure:
    - Movies -> J Cinema/Movies (flat, no per-movie subfolders)
    - Shows  -> J Cinema/Shows/<Show Name> (one subfolder per show, no Season XX nesting)
    """
    base_low = (base_folder or "").strip().lower()
    stem = os.path.splitext(filename)[0]
    clean = re.sub(r"[._]+", " ", stem)
    sm = re.search(r"(?i)\bS(\d{1,2})\s*E(\d{1,3})\b", clean)
    if not sm:
        sm = re.search(r"(?i)\bSeason\s*(\d{1,2})\s*Episode\s*(\d{1,3})\b", clean)
    if sm or any(k in base_low for k in ("shows", "series")):
        show_raw = clean[:sm.start()].strip(" -–—[]()") if sm else re.split(
            r"(?i)\b(2160p|1080p|720p|480p|4k|web[- ]?dl|webrip|bluray|hevc|x264|x265|10bit|hdr|hindi|english|dual)\b",
            clean
        )[0].strip(" -–—[]()")
        show_raw = re.sub(r"(?i)\b(19\d{2}|20\d{2})\b", "", show_raw).strip(" -–—[]()")
        show_name = sanitize_filename(re.sub(r"\s+", " ", show_raw).strip() or "Unknown Show")
        return f"J Cinema/Shows/{show_name}"
    return "J Cinema/Movies"

def extract_universal_archive(fpath: str, out_dir: str) -> bool:
    """Extract ANY archive format (.zip, .rar, .7z, .tar.*, .gz, .bz2, .xz, .iso) into out_dir."""
    fl = fpath.lower()
    os.makedirs(out_dir, exist_ok=True)
    if any(fl.endswith(ext) for ext in (".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz")) or tarfile.is_tarfile(fpath):
        try:
            with tarfile.open(fpath, "r:*") as tf:
                for member in tf.getmembers():
                    if member.name.startswith("/") or ".." in member.name:
                        continue
                    tf.extract(member, out_dir)
            return True
        except Exception:
            pass
    if fl.endswith(".zip") or zipfile.is_zipfile(fpath):
        if subprocess.run(["unzip", "-o", "-q", fpath, "-d", out_dir]).returncode == 0:
            return True
    if subprocess.run(["7z", "x", "-y", f"-o{out_dir}", fpath], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
        return True
    if fl.endswith(".rar") and shutil.which("unrar"):
        if subprocess.run(["unrar", "x", "-o+", "-idq", fpath, out_dir]).returncode == 0:
            return True
    return False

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


def run_streamed(cmd, on_line, shipper=None):
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        errors="replace",
    )
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        if shipper is not None:
            shipper.log(line)
        on_line(line)
    if shipper is not None:
        shipper.flush()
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
    folder = ensure_jcinema_folder(os.environ.get("TARGET_FOLDER", "J Cinema/Movies"))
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
        url = url.replace("[", "%5B").replace("]", "%5D").replace(" ", "%20")
        fname_hint = guess_name(url, custom_name)
        print(f"\n=== Transfer [{idx}/{len(items)}]: {fname_hint} ===", flush=True)
        print(f"[source] URL: {url}", flush=True)
        print(f"[target] Dest: {dest_dir}", flush=True)
        rep.shipper.set_movie(fname_hint)
        rep.shipper.log(f"=== Transfer [{idx}/{len(items)}]: {fname_hint} ===", force=True)
        rep.shipper.log(f"[source] {url}")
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
            print(f"[filename] Resolved: {fname_hint}", flush=True)
            rep.shipper.set_movie(fname_hint)
            rep.shipper.log(f"[filename] {fname_hint}", force=True)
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

        rc = run_streamed(aria, on_aria, rep.shipper)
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
            rc = run_streamed(aria_single, on_aria, rep.shipper)

        if rc != 0:
            print(f"[download] aria2c single failed (rc={rc}); trying curl fallback...", flush=True)
            shutil.rmtree(item_dir, ignore_errors=True)
            os.makedirs(item_dir, exist_ok=True)
            curl_out = os.path.join(item_dir, effective_out or f"file_{idx}_{int(time.time())}.bin")
            curl_proc = subprocess.run(
                [
                    "curl", "-g", "-sS", "-f", "-L",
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
                err_detail = (curl_proc.stderr or "").strip()[:300]
                msg_f = f"[FAIL] Download failed for {fname_hint} (curl rc={curl_proc.returncode}, HTTP {http_code}): {err_detail}"
                print(msg_f, flush=True)
                rep.shipper.log(msg_f, force=True)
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
                if not os.path.isfile(fpath):
                    continue
                if fname.lower().endswith(".zip") or zipfile.is_zipfile(fpath):
                    if drive_creds:
                        try:
                            client = GDriveClient(drive_creds)
                            with zipfile.ZipFile(fpath, "r") as zf:
                                members = [m for m in zf.infolist() if not m.is_dir() and not os.path.basename(m.filename).startswith(".")]
                                print(f"[ZIP-STREAM] Archive with {len(members)} file(s) -> extracting & uploading 1-by-1", flush=True)
                                for m_idx, info in enumerate(members, 1):
                                    clean_rel = info.filename.lstrip("/").replace("..", "")
                                    fn = os.path.basename(clean_rel)
                                    if not fn or is_archive_file(fn):
                                        continue
                                    sub_folder = compute_organized_subfolder(folder, fn)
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
                            print("[archive] Extracted & deleted local archive cleanly.", flush=True)
                            streamed_zip_done = True
                            ok += 1
                        except Exception as e:
                            print(f"[FAIL] Streamed ZIP extract/upload error for {fname}: {type(e).__name__}: {e}", flush=True)
                            rep.shipper.log(f"[FAIL] ZIP error ({fname}): {type(e).__name__}: {e}", force=True)
                            fail += 1
                            rep.push(force=True, phase="failed", message=f"ZIP transfer failed: {e}")
                            streamed_zip_done = True
                    else:
                        if extract_universal_archive(fpath, item_dir):
                            os.remove(fpath)
                elif is_archive_file(fname, fpath):
                    print("[archive] Detected compressed archive -> auto-extracting...", flush=True)
                    rep.push(force=True, filename=fname, phase="extracting", percent=50.0, speed="", eta="", message="Extracting archive...")
                    if extract_universal_archive(fpath, item_dir):
                        os.remove(fpath)
                        print("[archive] Extracted & deleted local archive cleanly.", flush=True)
                        for root_d, _, fnames in os.walk(item_dir):
                            for nfn in list(fnames):
                                np = os.path.join(root_d, nfn)
                                if os.path.isfile(np) and is_archive_file(nfn, np):
                                    if extract_universal_archive(np, root_d):
                                        os.remove(np)

        if streamed_zip_done:
            shutil.rmtree(item_dir, ignore_errors=True)
            continue

        # Upload to Google Drive via true resumable Drive v3 uploader (organized in J Cinema/<Cat>/<Title>/)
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
                        if fn.endswith(".aria2") or fn.startswith("."):
                            continue
                        full_p = os.path.join(root_d, fn)
                        if extract_zips and is_archive_file(fn, full_p):
                            os.remove(full_p)
                            continue
                        sub_folder = compute_organized_subfolder(folder, fn)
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
