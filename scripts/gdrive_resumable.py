#!/usr/bin/env python3
"""
True Resumable Google Drive v3 Uploader (anti-429 / anti-Sorry-WAF).
- Reads OAuth credentials directly from ~/.config/rclone/rclone.conf
- Preserves the resumable upload_uri across HTTP 429 ("Sorry... automated queries") and 5xx errors
- Queries `Content-Range: bytes */TOTAL` (308 Resume Incomplete) after backoff and resumes from the exact saved byte offset
- Streams from disk with live byte-accurate progress callbacks
"""

import configparser
import http.client
import json
import mimetypes
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024.0 or unit == "TiB":
            return f"{n:.3f} {unit}" if unit in ("GiB", "TiB") else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} B"


def _fmt_eta(sec: float) -> str:
    if sec <= 0 or sec > 86400 * 7:
        return "0s"
    sec = int(sec)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h}h{m}m"
    if m:
        return f"{m}m{s}s"
    return f"{s}s"


def load_rclone_drive_section(remote_name: str, conf_path: str = None):
    conf_path = conf_path or os.path.expanduser("~/.config/rclone/rclone.conf")
    if not os.path.exists(conf_path):
        return None
    cp = configparser.RawConfigParser()
    cp.read(conf_path, encoding="utf-8")
    if not cp.has_section(remote_name):
        return None
    sec = dict(cp.items(remote_name))
    if sec.get("type", "").strip().lower() != "drive":
        return None
    token_raw = sec.get("token", "").strip()
    if not token_raw:
        return None
    token_obj = json.loads(token_raw)
    return {
        "client_id": sec.get("client_id", "").strip(),
        "client_secret": sec.get("client_secret", "").strip(),
        "refresh_token": token_obj.get("refresh_token", ""),
        "access_token": token_obj.get("access_token", ""),
        "root_folder_id": sec.get("root_folder_id", "").strip() or "root",
        "team_drive": sec.get("team_drive", "").strip(),
    }


class GDriveClient:
    def __init__(self, creds: dict):
        self.creds = creds
        self.access_token = creds.get("access_token", "")
        self.token_fetched_at = 0.0
        self.refresh_access_token()

    def refresh_access_token(self):
        cid = self.creds.get("client_id")
        csec = self.creds.get("client_secret")
        rtok = self.creds.get("refresh_token")
        if not (cid and csec and rtok):
            # Fallback: let existing access_token be used if present
            if self.access_token:
                self.token_fetched_at = time.time()
                return
            raise RuntimeError("Missing client_id/client_secret/refresh_token in rclone.conf")
        data = urllib.parse.urlencode({
            "client_id": cid,
            "client_secret": csec,
            "refresh_token": rtok,
            "grant_type": "refresh_token",
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://oauth2.googleapis.com/token",
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            obj = json.loads(r.read().decode("utf-8"))
        self.access_token = obj["access_token"]
        self.token_fetched_at = time.time()

    def ensure_token(self):
        if time.time() - self.token_fetched_at > 2400:
            self.refresh_access_token()

    def api_json(self, method: str, url: str, body: dict = None):
        self.ensure_token()
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=UTF-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=45) as r:
            return json.loads(r.read().decode("utf-8"))

    def ensure_folder_path(self, folder_path: str) -> str:
        parent_id = self.creds.get("team_drive") or self.creds.get("root_folder_id") or "root"
        parts = [p for p in (folder_path or "").strip("/").split("/") if p]
        for part in parts:
            safe_part = part.replace("\\", "\\\\").replace("'", "\\'")
            q = (
                f"name = '{safe_part}' and '{parent_id}' in parents "
                f"and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            )
            url = (
                "https://www.googleapis.com/drive/v3/files?"
                + urllib.parse.urlencode({
                    "q": q,
                    "fields": "files(id,name)",
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                    "pageSize": "5",
                })
            )
            res = self.api_json("GET", url)
            files = res.get("files") or []
            if files:
                parent_id = files[0]["id"]
            else:
                created = self.api_json(
                    "POST",
                    "https://www.googleapis.com/drive/v3/files?supportsAllDrives=true&fields=id",
                    {
                        "name": part,
                        "mimeType": "application/vnd.google-apps.folder",
                        "parents": [parent_id],
                    },
                )
                parent_id = created["id"]
        return parent_id

    def find_existing_file(self, parent_id: str, filename: str):
        safe_name = filename.replace("\\", "\\\\").replace("'", "\\'")
        q = f"name = '{safe_name}' and '{parent_id}' in parents and trashed = false"
        url = (
            "https://www.googleapis.com/drive/v3/files?"
            + urllib.parse.urlencode({
                "q": q,
                "fields": "files(id,name,size)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "pageSize": "5",
            })
        )
        res = self.api_json("GET", url)
        files = res.get("files") or []
        return files[0] if files else None

    def start_resumable_session(self, parent_id: str, filename: str, total_size: int, existing_id: str = None) -> str:
        self.ensure_token()
        mime_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if existing_id:
            url = f"https://www.googleapis.com/upload/drive/v3/files/{existing_id}?uploadType=resumable&supportsAllDrives=true"
            method = "PATCH"
            meta = {"name": filename}
        else:
            url = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&supportsAllDrives=true"
            method = "POST"
            meta = {"name": filename, "parents": [parent_id]}
        body = json.dumps(meta).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type,
            "X-Upload-Content-Length": str(total_size),
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
        }
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=45) as r:
            loc = r.headers.get("Location")
            if not loc:
                raise RuntimeError("No resumable Location header returned by Google Drive")
            return loc

    def query_upload_offset(self, upload_uri: str, total_size: int):
        """Ask Google Drive how many bytes are safely persisted for this upload_uri.
        Returns (done_bool, next_offset).
        """
        parsed = urllib.parse.urlsplit(upload_uri)
        path_q = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        ctx = ssl.create_default_context()
        conn = http.client.HTTPSConnection(parsed.netloc, timeout=45, context=ctx)
        try:
            conn.request(
                "PUT",
                path_q,
                body=b"",
                headers={
                    "Content-Length": "0",
                    "Content-Range": f"bytes */{total_size}",
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36",
                },
            )
            resp = conn.getresponse()
            resp.read()
            if resp.status in (200, 201):
                return True, total_size
            if resp.status == 308:
                rng = resp.getheader("Range")
                if rng and "-" in rng:
                    last_byte = int(rng.split("-")[-1])
                    return False, last_byte + 1
                return False, 0
            if resp.status in (404, 410):
                return False, -1  # session expired
            raise RuntimeError(f"Offset probe returned HTTP {resp.status}")
        finally:
            conn.close()

    def upload_file_resumable(
        self,
        local_path: str,
        folder_path: str,
        remote_name: str = None,
        on_progress=None,
        chunk_size: int = 64 * 1024 * 1024,
        max_retries: int = 25,
    ):
        filename = remote_name or os.path.basename(local_path)
        total_size = os.path.getsize(local_path)
        parent_id = self.ensure_folder_path(folder_path)
        existing = self.find_existing_file(parent_id, filename)
        existing_id = None
        if existing:
            if str(existing.get("size", "")) == str(total_size):
                print(f"[gdrive] Already exists with identical size ({total_size} bytes): {filename}", flush=True)
                if on_progress:
                    on_progress(100.0, _fmt_bytes(total_size), _fmt_bytes(total_size), "0 B/s", "0s", "Already in Drive")
                return existing["id"]
            existing_id = existing["id"]

        upload_uri = self.start_resumable_session(parent_id, filename, total_size, existing_id=existing_id)
        offset = 0
        consecutive_errors = 0
        start_time = time.time()
        last_prog_time = 0.0
        ctx = ssl.create_default_context()

        print(f"[gdrive] Starting resumable upload: {filename} ({_fmt_bytes(total_size)}, chunk={chunk_size // (1024*1024)} MiB)", flush=True)

        with open(local_path, "rb") as f:
            while offset < total_size:
                end = min(offset + chunk_size, total_size) - 1
                length = end - offset + 1
                parsed = urllib.parse.urlsplit(upload_uri)
                path_q = parsed.path + (f"?{parsed.query}" if parsed.query else "")

                try:
                    conn = http.client.HTTPSConnection(parsed.netloc, timeout=180, context=ctx)
                    conn.putrequest("PUT", path_q)
                    conn.putheader("Content-Length", str(length))
                    conn.putheader("Content-Range", f"bytes {offset}-{end}/{total_size}")
                    conn.putheader("Content-Type", "application/octet-stream")
                    conn.putheader("User-Agent", "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36")
                    conn.endheaders()

                    f.seek(offset)
                    sent = 0
                    buf_size = 2 * 1024 * 1024
                    while sent < length:
                        to_read = min(buf_size, length - sent)
                        buf = f.read(to_read)
                        if not buf:
                            break
                        conn.send(buf)
                        sent += len(buf)
                        now = time.time()
                        if on_progress and (now - last_prog_time) >= 3.0:
                            last_prog_time = now
                            cur_done = offset + sent
                            elapsed = max(now - start_time, 0.1)
                            speed_bps = cur_done / elapsed
                            pct = round(cur_done * 100.0 / max(total_size, 1), 1)
                            eta = _fmt_eta((total_size - cur_done) / max(speed_bps, 1.0))
                            on_progress(pct, _fmt_bytes(cur_done), _fmt_bytes(total_size), _fmt_bytes(speed_bps) + "/s", eta, "")

                    resp = conn.getresponse()
                    resp_body = resp.read(2048)
                    status = resp.status
                    rng_hdr = resp.getheader("Range")
                    conn.close()

                    if status in (200, 201):
                        elapsed = max(time.time() - start_time, 0.1)
                        avg_spd = _fmt_bytes(total_size / elapsed) + "/s"
                        print(f"[gdrive] Upload 100% COMPLETE! {filename} ({_fmt_bytes(total_size)}) avg {avg_spd}", flush=True)
                        if on_progress:
                            on_progress(100.0, _fmt_bytes(total_size), _fmt_bytes(total_size), avg_spd, "0s", "")
                        try:
                            return json.loads(resp_body.decode("utf-8", "ignore")).get("id", "ok")
                        except Exception:
                            return "ok"

                    if status == 308:
                        consecutive_errors = 0
                        if rng_hdr and "-" in rng_hdr:
                            offset = int(rng_hdr.split("-")[-1]) + 1
                        else:
                            offset = end + 1
                        pct = round(offset * 100.0 / max(total_size, 1), 1)
                        elapsed = max(time.time() - start_time, 0.1)
                        speed_bps = offset / elapsed
                        eta = _fmt_eta((total_size - offset) / max(speed_bps, 1.0))
                        print(f"[gdrive] Chunk OK -> {pct}% ({_fmt_bytes(offset)} / {_fmt_bytes(total_size)}) @ {_fmt_bytes(speed_bps)}/s ETA {eta}", flush=True)
                        if on_progress:
                            on_progress(pct, _fmt_bytes(offset), _fmt_bytes(total_size), _fmt_bytes(speed_bps) + "/s", eta, "")
                        # Brief gentle pause between 64M chunks to stay below Google's automated-query WAF
                        time.sleep(0.8)
                        continue

                    if status in (429, 500, 502, 503, 504):
                        consecutive_errors += 1
                        if consecutive_errors > max_retries:
                            raise RuntimeError(f"Exceeded {max_retries} retries on HTTP {status}")
                        wait_s = min(35 * consecutive_errors, 150)
                        print(f"[gdrive] HTTP {status} at {_fmt_bytes(offset)} / {_fmt_bytes(total_size)} — keeping session & sleeping {wait_s}s (retry {consecutive_errors}/{max_retries})", flush=True)
                        if on_progress:
                            pct = round(offset * 100.0 / max(total_size, 1), 1)
                            on_progress(pct, _fmt_bytes(offset), _fmt_bytes(total_size), "0 B/s", f"retry in {wait_s}s", f"Drive rate limit (HTTP {status}) — resuming from {pct}% in {wait_s}s...")
                        time.sleep(wait_s)
                        done, new_offset = self.query_upload_offset(upload_uri, total_size)
                        if done:
                            return "ok"
                        if new_offset == -1:
                            print("[gdrive] Session expired; creating fresh resumable session", flush=True)
                            upload_uri = self.start_resumable_session(parent_id, filename, total_size, existing_id=existing_id)
                            offset = 0
                        else:
                            print(f"[gdrive] Resuming cleanly at exact byte {new_offset} ({_fmt_bytes(new_offset)})!", flush=True)
                            offset = new_offset
                        continue

                    if status in (404, 410):
                        print(f"[gdrive] HTTP {status} session gone; restarting session", flush=True)
                        upload_uri = self.start_resumable_session(parent_id, filename, total_size, existing_id=existing_id)
                        offset = 0
                        continue

                    raise RuntimeError(f"Unexpected HTTP {status}: {resp_body[:300]!r}")

                except (http.client.HTTPException, OSError, TimeoutError) as e:
                    consecutive_errors += 1
                    if consecutive_errors > max_retries:
                        raise
                    wait_s = min(20 * consecutive_errors, 120)
                    print(f"[gdrive] Network error at {_fmt_bytes(offset)}: {e} — sleeping {wait_s}s & probing offset", flush=True)
                    time.sleep(wait_s)
                    try:
                        done, new_offset = self.query_upload_offset(upload_uri, total_size)
                        if done:
                            return "ok"
                        if new_offset >= 0:
                            offset = new_offset
                    except Exception:
                        pass

        return "ok"
