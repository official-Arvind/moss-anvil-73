#!/usr/bin/env python3
"""
J CINEMA — Zero-Bandwidth Google Drive Server-Side Migration Engine
- Copies J Cinema files directly between two Google Drives inside Google's servers (0 bytes download/upload)
- Temporary least-privilege reader share on source J Cinema folder -> server-side files.copy -> auto-revoke in finally
- Strict cryptographic verification on every file (size + MD5 checksum + destination ownership + not trashed)
- All-or-nothing safety gate: wipes source ONLY when 100% of targeted files pass verification
- Supports scopes: everything, movies, shows, custom (arbitrary Movies + Shows selection)
"""

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from live_logger import LiveLogShipper

API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "")
FOLDER_MIME = "application/vnd.google-apps.folder"
_SHIPPER = None


def log(msg: str, force: bool = False):
    print(msg, flush=True)
    if _SHIPPER is not None:
        _SHIPPER.log(msg, force=force)


def fmt_bytes(n: int) -> str:
    v = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024.0 or unit == "TB":
            return f"{v:.2f} {unit}" if unit in ("GB", "TB") else f"{v:.1f} {unit}"
        v /= 1024.0
    return f"{v:.1f} B"


def api_get_json(url: str, headers: dict = None, timeout: int = 45):
    hdrs = {"User-Agent": "JCinema-Cloud/6.0"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class QuotaExceededError(RuntimeError):
    pass


class DriveAPI:
    def __init__(self, drive_row: dict):
        self.id = drive_row["id"]
        self.name = drive_row.get("name") or self.id
        self.email = (drive_row.get("email") or "").strip().lower()
        self.client_id = drive_row["client_id"]
        self.client_secret = drive_row["client_secret"]
        self.refresh_token = drive_row["refresh_token"]
        self.root_folders = drive_row.get("root_folders") or "J Cinema"
        self.access_token = ""
        self.token_at = 0.0
        self._folder_cache = {}
        self.refresh_access_token()

    def refresh_access_token(self):
        data = urllib.parse.urlencode({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "refresh_token": self.refresh_token,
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
        self.token_at = time.time()

    def ensure_token(self):
        if not self.access_token or (time.time() - self.token_at) > 2400:
            self.refresh_access_token()

    def req_json(self, method: str, url: str, body: dict = None, max_retries: int = 8, fail_fast_quota: bool = False):
        for attempt in range(1, max_retries + 1):
            self.ensure_token()
            headers = {
                "Authorization": f"Bearer {self.access_token}",
                "User-Agent": "JCinema-Migrator/1.0",
            }
            data = None
            if body is not None:
                data = json.dumps(body).encode("utf-8")
                headers["Content-Type"] = "application/json; charset=UTF-8"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=60) as r:
                    raw = r.read()
                    if not raw:
                        return {}
                    return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as e:
                err_body = ""
                try:
                    err_body = e.read().decode("utf-8", "ignore")
                except Exception:
                    pass
                code = e.code
                low = err_body.lower()
                if code == 401 and attempt < max_retries:
                    self.refresh_access_token()
                    continue
                if "storagequotaexceeded" in low or "dailylimitexceeded" in low or "teamdrivefilelimitexceeded" in low:
                    raise QuotaExceededError(f"Google Drive quota exceeded ({code}): {err_body[:300]}")
                is_user_rate = code == 403 and any(k in low for k in ("userratelimitexceeded", "ratelimitexceeded", "sharingratelimitexceeded"))
                if fail_fast_quota and is_user_rate and attempt >= 2:
                    raise RuntimeError(f"Drive API {method} {code}: {err_body[:400]}")
                retryable = code in (429, 500, 502, 503, 504) or (
                    code == 403 and any(k in low for k in ("userratelimitexceeded", "ratelimitexceeded", "backenderror", "sharingratelimitexceeded"))
                )
                if retryable and attempt < max_retries:
                    wait_s = 3 if (fail_fast_quota and is_user_rate) else min(3 * (2 ** (attempt - 1)), 60)
                    log(f"  [retry {attempt}/{max_retries}] HTTP {code} on {method}, sleeping {wait_s}s...")
                    time.sleep(wait_s)
                    continue
                raise RuntimeError(f"Drive API {method} {code}: {err_body[:400]}")
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                if attempt < max_retries:
                    wait_s = min(3 * attempt, 30)
                    log(f"  [retry {attempt}/{max_retries}] Network error: {e}, sleeping {wait_s}s...")
                    time.sleep(wait_s)
                    continue
                raise

    def get_about(self) -> dict:
        d = self.req_json(
            "GET",
            "https://www.googleapis.com/drive/v3/about?fields=user(emailAddress,displayName),storageQuota(limit,usage,usageInDrive)",
        )
        q = d.get("storageQuota") or {}
        u = d.get("user") or {}
        limit = int(q.get("limit") or 0)
        usage = int(q.get("usage") or 0)
        email = (u.get("emailAddress") or self.email).strip().lower()
        if email:
            self.email = email
        return {
            "email": email,
            "limit": limit,
            "usage": usage,
            "free": max(0, limit - usage) if limit > 0 else 0,
        }

    def find_child_folder(self, name: str, parent_id: str = "root"):
        cache_key = (parent_id, name)
        if cache_key in self._folder_cache:
            return self._folder_cache[cache_key]
        safe = name.replace("\\", "\\\\").replace("'", "\\'")
        q = f"name = '{safe}' and '{parent_id}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false"
        url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode({
            "q": q,
            "fields": "files(id,name)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": "5",
        })
        res = self.req_json("GET", url)
        files = res.get("files") or []
        if files:
            self._folder_cache[cache_key] = files[0]["id"]
            return files[0]["id"]
        return None

    def ensure_folder(self, name: str, parent_id: str = "root") -> str:
        existing = self.find_child_folder(name, parent_id)
        if existing:
            return existing
        created = self.req_json(
            "POST",
            "https://www.googleapis.com/drive/v3/files?supportsAllDrives=true&fields=id",
            {"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
        )
        fid = created["id"]
        self._folder_cache[(parent_id, name)] = fid
        return fid

    def ensure_path(self, rel_dir: str, base_folder_id: str) -> str:
        cur = base_folder_id
        for part in [p for p in (rel_dir or "").strip("/").split("/") if p]:
            cur = self.ensure_folder(part, cur)
        return cur

    def list_children(self, folder_id: str) -> list:
        out = []
        page_token = None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken,files(id,name,mimeType,size,md5Checksum,owners(emailAddress))",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
                "pageSize": "1000",
            }
            if page_token:
                params["pageToken"] = page_token
            url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params)
            res = self.req_json("GET", url)
            out.extend(res.get("files") or [])
            page_token = res.get("nextPageToken")
            if not page_token:
                break
        return out

    def walk_tree(self, folder_id: str, rel_prefix: str = ""):
        """Returns (files, folders_bottom_up) inside folder_id."""
        files = []
        folders = []
        children = self.list_children(folder_id)
        for ch in children:
            name = ch["name"]
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if ch.get("mimeType") == FOLDER_MIME:
                sub_files, sub_folders = self.walk_tree(ch["id"], rel)
                files.extend(sub_files)
                folders.extend(sub_folders)
                folders.append({"id": ch["id"], "rel": rel})
            else:
                files.append({
                    "id": ch["id"],
                    "name": name,
                    "rel_dir": rel_prefix,
                    "rel_path": rel,
                    "size": int(ch.get("size") or 0),
                    "md5Checksum": ch.get("md5Checksum") or "",
                    "mimeType": ch.get("mimeType") or "",
                })
        return files, folders

    def grant_temp_reader(self, file_id: str, target_email: str) -> str:
        # Strict least-privilege: ONLY private user-to-user reader share (NEVER public "anyone" links!)
        if not target_email or "@" not in target_email:
            raise RuntimeError("Refusing to share without a verified destination Google email (public link sharing is disabled).")
        res = self.req_json(
            "POST",
            f"https://www.googleapis.com/drive/v3/files/{file_id}/permissions?sendNotificationEmail=false&supportsAllDrives=true&fields=id",
            {"type": "user", "role": "reader", "emailAddress": target_email},
        )
        log(f"Granted temporary private reader access to {target_email} (perm={res.get('id')})", force=True)
        return res["id"]

    def revoke_permission(self, file_id: str, perm_id: str):
        if not perm_id:
            return
        try:
            self.req_json(
                "DELETE",
                f"https://www.googleapis.com/drive/v3/files/{file_id}/permissions/{perm_id}?supportsAllDrives=true",
                max_retries=3,
            )
            log(f"Revoked temporary share permission ({perm_id})", force=True)
        except Exception as e:
            log(f"Note: permission revoke skipped (folder may already be wiped): {e}")

    def find_existing_file(self, parent_id: str, name: str):
        safe = name.replace("\\", "\\\\").replace("'", "\\'")
        q = f"name = '{safe}' and '{parent_id}' in parents and mimeType != '{FOLDER_MIME}' and trashed = false"
        url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode({
            "q": q,
            "fields": "files(id,name,size,md5Checksum,trashed,owners(emailAddress))",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "pageSize": "5",
        })
        res = self.req_json("GET", url)
        files = res.get("files") or []
        return files[0] if files else None

    def copy_file(self, src_file_id: str, dst_parent_id: str, name: str) -> dict:
        return self.req_json(
            "POST",
            f"https://www.googleapis.com/drive/v3/files/{src_file_id}/copy?supportsAllDrives=true&fields=id,name,size,md5Checksum,trashed,owners(emailAddress)",
            {"name": name, "parents": [dst_parent_id]},
            max_retries=4,
            fail_fast_quota=True,
        )

    def get_file_meta(self, file_id: str) -> dict:
        return self.req_json(
            "GET",
            f"https://www.googleapis.com/drive/v3/files/{file_id}?supportsAllDrives=true&fields=id,name,size,md5Checksum,trashed,owners(emailAddress)",
        )

    def delete_permanently(self, file_id: str):
        self.req_json(
            "DELETE",
            f"https://www.googleapis.com/drive/v3/files/{file_id}?supportsAllDrives=true",
        )


def resolve_jcinema_root_name(drive_row: dict) -> str:
    # Always canonical "J Cinema" folder (root_folders in D1 often stores "Movies,Shows" sub-names)
    return "J Cinema"


def collect_target_files(src: DriveAPI, src_root_id: str, scope: str, selected_items: list):
    """Returns (target_files, candidate_folders_bottom_up, all_files_in_root_count)."""
    if scope == "everything":
        files, folders = src.walk_tree(src_root_id, "")
        return files, folders, len(files)

    if scope in ("movies", "shows"):
        sub_name = "Movies" if scope == "movies" else "Shows"
        sub_id = src.find_child_folder(sub_name, src_root_id)
        if not sub_id:
            return [], [], 0
        files, folders = src.walk_tree(sub_id, sub_name)
        folders.append({"id": sub_id, "rel": sub_name})
        return files, folders, -1

    if scope == "custom":
        files = []
        folders = []
        seen_file_ids = set()
        section_ids = {}
        for sec in ("Movies", "Shows"):
            sid = src.find_child_folder(sec, src_root_id)
            if sid:
                section_ids[sec] = sid

        # Cache direct children of Movies and Shows for fast lookup
        section_children = {sec: src.list_children(sid) for sec, sid in section_ids.items()}

        for sel in (selected_items or []):
            sec = sel.get("section") or "Movies"
            if sec not in section_ids:
                continue
            ch_list = section_children.get(sec, [])
            by_id = {c["id"]: c for c in ch_list}
            by_name = {c["name"]: c for c in ch_list}

            # Case A: explicit file_ids array (grouped movie + its -1080p / -4K siblings)
            if sel.get("file_ids"):
                for fid in sel["file_ids"]:
                    c = by_id.get(fid)
                    if not c:
                        continue
                    if c.get("mimeType") == FOLDER_MIME:
                        sf, sfol = src.walk_tree(c["id"], f"{sec}/{c['name']}")
                        for f in sf:
                            if f["id"] not in seen_file_ids:
                                seen_file_ids.add(f["id"])
                                files.append(f)
                        folders.extend(sfol)
                        folders.append({"id": c["id"], "rel": f"{sec}/{c['name']}"})
                    else:
                        if c["id"] not in seen_file_ids:
                            seen_file_ids.add(c["id"])
                            files.append({
                                "id": c["id"],
                                "name": c["name"],
                                "rel_dir": sec,
                                "rel_path": f"{sec}/{c['name']}",
                                "size": int(c.get("size") or 0),
                                "md5Checksum": c.get("md5Checksum") or "",
                                "mimeType": c.get("mimeType") or "",
                            })
                continue

            # Case B: single id or name (folder or file)
            target = by_id.get(sel.get("id")) or by_name.get(sel.get("name"))
            if not target:
                continue
            if target.get("mimeType") == FOLDER_MIME:
                sf, sfol = src.walk_tree(target["id"], f"{sec}/{target['name']}")
                for f in sf:
                    if f["id"] not in seen_file_ids:
                        seen_file_ids.add(f["id"])
                        files.append(f)
                folders.extend(sfol)
                folders.append({"id": target["id"], "rel": f"{sec}/{target['name']}"})
            else:
                if target["id"] not in seen_file_ids:
                    seen_file_ids.add(target["id"])
                    files.append({
                        "id": target["id"],
                        "name": target["name"],
                        "rel_dir": sec,
                        "rel_path": f"{sec}/{target['name']}",
                        "size": int(target.get("size") or 0),
                        "md5Checksum": target.get("md5Checksum") or "",
                        "mimeType": target.get("mimeType") or "",
                    })
        return files, folders, -1

    raise ValueError(f"Unsupported migration scope: {scope}")


def verify_destination_file(dst: DriveAPI, src_file: dict, dst_file_id: str) -> tuple:
    """Independently re-queries destination file and checks size, MD5, trashed, and ownership."""
    meta = dst.get_file_meta(dst_file_id)
    if meta.get("trashed"):
        return False, "destination file is trashed"
    dst_size = int(meta.get("size") or 0)
    src_size = int(src_file.get("size") or 0)
    if src_size != dst_size:
        return False, f"size mismatch (src={src_size} vs dst={dst_size})"
    src_md5 = (src_file.get("md5Checksum") or "").strip().lower()
    dst_md5 = (meta.get("md5Checksum") or "").strip().lower()
    if src_md5 and dst_md5 and src_md5 != dst_md5:
        return False, f"MD5 mismatch (src={src_md5} vs dst={dst_md5})"
    owners = [o.get("emailAddress", "").strip().lower() for o in (meta.get("owners") or []) if o.get("emailAddress")]
    if dst.email and owners and dst.email not in owners:
        return False, f"ownership check failed (expected {dst.email}, got {owners})"
    return True, "verified"


def load_spec(args) -> dict:
    if args.spec_json:
        return json.loads(args.spec_json)
    job_arg = (args.job_id or os.environ.get("MIGRATE_JOB") or "").strip()
    if not job_arg:
        raise RuntimeError("Missing --job-id or --spec-json")
    if job_arg.startswith("job:"):
        jid = job_arg[4:]
        res = api_get_json(
            f"{API_BASE}/api/sync/transfer-job/{jid}",
            headers={"X-Sync-Secret": SYNC_SECRET},
        )
        raw = base64.b64decode(res["urls_b64"]).decode("utf-8")
        return json.loads(raw)
    return json.loads(base64.b64decode(job_arg).decode("utf-8"))


def run_migration(spec: dict):
    global _SHIPPER
    src_id = spec["src_drive_id"]
    dst_id = spec["dst_drive_id"]
    scope = (spec.get("scope") or "everything").lower()
    selected_items = spec.get("selected_items") or []
    wipe_source = bool(spec.get("wipe_source", True))
    dry_run = bool(spec.get("dry_run", False))

    if src_id == dst_id:
        raise RuntimeError("Source and destination drives must be different!")

    drives_res = api_get_json(
        f"{API_BASE}/api/sync/drives",
        headers={"X-Sync-Secret": SYNC_SECRET},
    )
    by_id = {d["id"]: d for d in (drives_res.get("drives") or [])}
    if src_id not in by_id:
        raise RuntimeError(f"Source drive '{src_id}' not found or disabled in D1")
    if dst_id not in by_id:
        raise RuntimeError(f"Destination drive '{dst_id}' not found or disabled in D1")

    src = DriveAPI(by_id[src_id])
    dst = DriveAPI(by_id[dst_id])

    _SHIPPER = LiveLogShipper(
        job_name=f"Drive Migration: {src.name} -> {dst.name} [{scope}]",
        movie_title=f"Migrate {src.name} -> {dst.name} ({scope})",
    )
    _SHIPPER.update(force=True, status="running", phase="preflight", percent=0)

    src_about = src.get_about()
    dst_about = dst.get_about()
    log(f"=== J CINEMA ZERO-BANDWIDTH DRIVE MIGRATION ===", force=True)
    log(f"Source:      {src.name} ({src_about['email']}) — Used {fmt_bytes(src_about['usage'])}", force=True)
    log(f"Destination: {dst.name} ({dst_about['email']}) — Free {fmt_bytes(dst_about['free'])}", force=True)
    log(f"Scope:       {scope} | Wipe Source: {wipe_source} | Dry Run: {dry_run}", force=True)

    src_root_name = resolve_jcinema_root_name(by_id[src_id])
    dst_root_name = resolve_jcinema_root_name(by_id[dst_id])
    src_root_id = src.find_child_folder(src_root_name, "root")
    if not src_root_id:
        log(f"No '{src_root_name}' folder found on {src.name}. Nothing to migrate.", force=True)
        _SHIPPER.update(force=True, status="done", phase="nothing to migrate", percent=100)
        return

    log(f"Scanning '{src_root_name}' on {src.name}...", force=True)
    target_files, candidate_folders, all_root_count = collect_target_files(src, src_root_id, scope, selected_items)
    total_files = len(target_files)
    total_bytes = sum(f["size"] for f in target_files)
    log(f"Found {total_files} file(s) ({fmt_bytes(total_bytes)}) to migrate.", force=True)

    if total_files == 0:
        log("Zero matching files found for selected scope. Exiting cleanly.", force=True)
        _SHIPPER.update(force=True, status="done", phase="complete", percent=100)
        return

    # Quota pre-check on destination (leave 500 MB safety buffer)
    if dst_about["limit"] > 0 and dst_about["free"] < (total_bytes + 500 * 1024 * 1024):
        raise QuotaExceededError(
            f"Not enough free space on {dst.name}! Needed {fmt_bytes(total_bytes)}, available {fmt_bytes(dst_about['free'])}."
        )

    if dry_run:
        for i, f in enumerate(target_files, 1):
            log(f"  [DRY-RUN {i}/{total_files}] {f['rel_path']} ({fmt_bytes(f['size'])})")
        log("Dry run finished — no files copied or wiped.", force=True)
        _SHIPPER.update(force=True, status="done", phase="dry-run complete", percent=100)
        return

    # Ensure destination J Cinema folder exists (merges into existing folder cleanly)
    dst_root_id = dst.ensure_folder(dst_root_name, "root")
    dst.ensure_folder("Movies", dst_root_id)
    dst.ensure_folder("Shows", dst_root_id)

    perm_id = None
    src_root_wiped = False
    copied_records = []
    failed_records = []

    try:
        # Step 1: Temporary least-privilege reader share on Source J Cinema folder
        _SHIPPER.update(force=True, phase="sharing", percent=5)
        perm_id = src.grant_temp_reader(src_root_id, dst.email)
        time.sleep(1.5)  # brief propagation pause for Drive ACLs

        # Step 2: Server-side copy every file (0 bytes bandwidth)
        _SHIPPER.update(force=True, phase="copying", percent=10)
        copied_count = 0
        skipped_count = 0
        consecutive_rate_limits = 0
        for idx, f in enumerate(target_files, 1):
            pct = 10 + int((idx / max(total_files, 1)) * 55)
            dst_parent_id = dst.ensure_path(f["rel_dir"], dst_root_id)
            existing = dst.find_existing_file(dst_parent_id, f["name"])
            if existing:
                same_size = int(existing.get("size") or 0) == f["size"]
                same_md5 = (
                    not f["md5Checksum"]
                    or not existing.get("md5Checksum")
                    or existing.get("md5Checksum", "").lower() == f["md5Checksum"].lower()
                )
                if same_size and same_md5:
                    skipped_count += 1
                    copied_records.append((f, existing["id"]))
                    log(f"  [{idx}/{total_files}] SKIP (already on dest): {f['rel_path']} ({fmt_bytes(f['size'])})")
                    _SHIPPER.update(phase=f"copying {idx}/{total_files}", percent=pct)
                    continue
                else:
                    # Partial/stale file on destination -> remove before clean copy
                    log(f"  [{idx}/{total_files}] Replacing mismatched file on dest: {f['rel_path']}")
                    dst.delete_permanently(existing["id"])

            file_perm_id = None
            try:
                t0 = time.time()
                try:
                    res = dst.copy_file(f["id"], dst_parent_id, f["name"])
                except RuntimeError as ce:
                    if " 404:" in str(ce) or "notFound" in str(ce):
                        # Folder ACL propagation can lag on large folders — grant instant direct file-level reader permission
                        file_perm_id = src.grant_temp_reader(f["id"], dst.email)
                        time.sleep(0.5)
                        res = dst.copy_file(f["id"], dst_parent_id, f["name"])
                    else:
                        raise
                dt = time.time() - t0
                copied_count += 1
                consecutive_rate_limits = 0
                copied_records.append((f, res["id"]))
                log(f"  [{idx}/{total_files}] COPIED in {dt:.1f}s (server-side): {f['rel_path']} ({fmt_bytes(f['size'])})")
                _SHIPPER.update(phase=f"copying {idx}/{total_files}", percent=pct)
            except QuotaExceededError as qe:
                log(f"ABORT: {qe}", force=True)
                failed_records.append((f, str(qe)))
                break
            except Exception as e:
                err_s = str(e)
                log(f"  [{idx}/{total_files}] COPY FAILED: {f['rel_path']} -> {err_s}", force=True)
                failed_records.append((f, err_s))
                if "userRateLimitExceeded" in err_s or "dailyLimitExceeded" in err_s:
                    consecutive_rate_limits += 1
                    if consecutive_rate_limits >= 3:
                        remaining = total_files - idx
                        log(
                            f"ABORT: Hit Google Drive 750 GB / 24h copy quota (3 consecutive userRateLimitExceeded). "
                            f"Stopping early ({len(copied_records)} copied/verified, {remaining} remaining). "
                            f"Re-run after ~24h to finish remaining files safely.",
                            force=True,
                        )
                        break
                else:
                    consecutive_rate_limits = 0
            finally:
                if file_perm_id:
                    src.revoke_permission(f["id"], file_perm_id)

        # Step 3: Independent Cryptographic Verification of EVERY copied file
        _SHIPPER.update(force=True, phase="verifying", percent=68)
        log(f"\n=== VERIFYING {len(copied_records)}/{total_files} FILES ON {dst.name} ===", force=True)
        verified_pairs = []
        for idx, (f, dst_fid) in enumerate(copied_records, 1):
            ok, reason = verify_destination_file(dst, f, dst_fid)
            if ok:
                verified_pairs.append((f, dst_fid))
                log(f"  [VERIFIED {idx}/{len(copied_records)}] {f['rel_path']} (size={f['size']}, md5={f['md5Checksum'][:10] or 'n/a'})")
            else:
                log(f"  [VERIFY FAILED] {f['rel_path']} -> {reason}", force=True)
                failed_records.append((f, f"verify: {reason}"))
            pct = 68 + int((idx / max(len(copied_records), 1)) * 17)
            _SHIPPER.update(phase=f"verifying {idx}/{len(copied_records)}", percent=pct)

        if failed_records or len(verified_pairs) != total_files:
            log(
                f"\nSAFETY GATE TRIGGERED: {len(failed_records)} file(s) failed copy/verification. "
                f"Source drive '{src.name}' was NOT wiped. Fix/retry safely (already copied files will be skipped).",
                force=True,
            )
            _SHIPPER.update(force=True, status="failed", phase="verification failed — source untouched")
            sys.exit(1)

        log(f"\n100% VERIFIED ({len(verified_pairs)}/{total_files} files, {fmt_bytes(total_bytes)}) on {dst.name}!", force=True)

        # Step 4: Wipe verified files/folders from Source Drive
        if wipe_source:
            _SHIPPER.update(force=True, phase="wiping source", percent=88)
            log(f"\n=== WIPING VERIFIED FILES FROM {src.name} ===", force=True)
            if scope == "everything" and all_root_count == len(verified_pairs):
                # Revoke permission first, then permanently delete the entire J Cinema folder on Source
                src.revoke_permission(src_root_id, perm_id)
                perm_id = None
                src.delete_permanently(src_root_id)
                src_root_wiped = True
                log(f"Permanently wiped entire '{src_root_name}' folder from {src.name} (freed {fmt_bytes(total_bytes)})!", force=True)
            else:
                for idx, (f, _) in enumerate(verified_pairs, 1):
                    src.delete_permanently(f["id"])
                    log(f"  [WIPED {idx}/{len(verified_pairs)}] {f['rel_path']}")
                # Prune now-empty subfolders bottom-up
                for fol in candidate_folders:
                    if not src.list_children(fol["id"]):
                        src.delete_permanently(fol["id"])
                        log(f"  [PRUNED EMPTY FOLDER] {fol['rel']}")
                # If root J Cinema folder is now completely empty, remove it too
                if not src.list_children(src_root_id):
                    src.revoke_permission(src_root_id, perm_id)
                    perm_id = None
                    src.delete_permanently(src_root_id)
                    src_root_wiped = True
                    log(f"Permanently removed now-empty '{src_root_name}' folder from {src.name}!", force=True)
        else:
            log("Wipe source disabled — source files kept intact.", force=True)

        _SHIPPER.update(force=True, status="done", phase="complete", percent=100)
        log(
            f"\nMIGRATION COMPLETE: {copied_count} copied, {skipped_count} skipped, "
            f"{len(verified_pairs)} verified ({fmt_bytes(total_bytes)}), source wiped={wipe_source}.",
            force=True,
        )
    finally:
        if perm_id and not src_root_wiped:
            src.revoke_permission(src_root_id, perm_id)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--job-id", type=str, default="")
    ap.add_argument("--spec-json", type=str, default="")
    args = ap.parse_args()
    spec = load_spec(args)
    run_migration(spec)


if __name__ == "__main__":
    main()
