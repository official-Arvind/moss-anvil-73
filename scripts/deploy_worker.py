#!/usr/bin/env python3
"""Deploy worker/{worker,ui_cinema,ui_admin}.js to Cloudflare Workers (cinema-nas).

Works both locally (reading ~/.cloudflare_creds.json + ~/.agent_tmp/cinema_cloud/state.json)
and in GitHub Actions (reading CF_EMAIL, CF_API_KEY, CF_ACCOUNT_ID, CF_ZONE_ID, CF_D1_ID, CF_KV_ID).
"""
import argparse
import configparser
import json
import os
import secrets
import subprocess
import sys
import urllib.error
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER_DIR = os.path.join(ROOT, "worker")
MODULES = ["worker.js", "stremio.js", "adapter_101.js", "ui_cinema.js", "ui_admin.js"]
WORKER_NAME = os.environ.get("CF_WORKER_NAME", "cinema-nas")
CUSTOM_HOST = os.environ.get("CF_CUSTOM_HOST", "hub.rojgardirect.com")


def load_cfg():
    creds = {}
    cp_path = os.path.expanduser("~/.cloudflare_creds.json")
    if os.path.exists(cp_path):
        creds = json.load(open(cp_path))
    state = {}
    st_path = os.path.expanduser("~/.agent_tmp/cinema_cloud/state.json")
    if os.path.exists(st_path):
        state = json.load(open(st_path))
    return {
        "email": os.environ.get("CF_EMAIL") or creds.get("email", ""),
        "api_key": os.environ.get("CF_API_KEY") or creds.get("global_api_key", ""),
        "account_id": os.environ.get("CF_ACCOUNT_ID") or state.get("account_id") or creds.get("account_id", ""),
        "zone_id": os.environ.get("CF_ZONE_ID") or state.get("zone_id") or creds.get("zone_id", ""),
        "d1_id": os.environ.get("CF_D1_ID") or state.get("d1_id", ""),
        "kv_id": os.environ.get("CF_KV_ID") or state.get("kv_id", ""),
        "sync_secret": os.environ.get("SYNC_SECRET") or state.get("sync_secret", ""),
    }


def cf_api(cfg, method, path, body=None, content_type="application/json"):
    headers = {
        "X-Auth-Email": cfg["email"],
        "X-Auth-Key": cfg["api_key"],
        "Content-Type": content_type,
    }
    data = body if isinstance(body, (bytes, bytearray)) else (json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(f"https://api.cloudflare.com/client/v4{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return {"success": False, "status": e.code, "body": e.read().decode()}


def load_local_secrets(cfg):
    cp = configparser.ConfigParser()
    cp.read(os.path.expanduser("~/.config/rclone/rclone.conf"))
    drive = cp["Drive"]
    tok = json.loads(drive["token"])
    gh_tok = subprocess.check_output(["gh", "auth", "token"], text=True).strip()
    admin_secret = secrets.token_hex(32)
    auth_path = os.path.expanduser("~/.nas_server/admin_auth.json")
    if os.path.exists(auth_path):
        try:
            admin_secret = json.load(open(auth_path)).get("session_secret") or admin_secret
        except Exception:
            pass
    return [
        {"type": "secret_text", "name": "GOOGLE_CLIENT_ID", "text": drive["client_id"].strip()},
        {"type": "secret_text", "name": "GOOGLE_CLIENT_SECRET", "text": drive["client_secret"].strip()},
        {"type": "secret_text", "name": "GOOGLE_REFRESH_TOKEN", "text": tok["refresh_token"].strip()},
        {"type": "secret_text", "name": "SYNC_SECRET", "text": cfg["sync_secret"]},
        {"type": "secret_text", "name": "ADMIN_SESSION_SECRET", "text": admin_secret},
        {"type": "secret_text", "name": "GITHUB_TOKEN", "text": gh_tok},
    ]



def upload_frontend_assets(cfg):
    import urllib.parse
    dist = os.path.join(ROOT, "frontend", "dist")
    if not os.path.isdir(dist):
        print("No frontend/dist directory found, skipping static asset KV upload.")
        return
    count = 0
    for rdir, _, files in os.walk(dist):
        for fn in files:
            full = os.path.join(rdir, fn)
            rel = os.path.relpath(full, dist).replace("\\", "/")
            key = urllib.parse.quote(f"ui:{rel}", safe="")
            data = open(full, "rb").read()
            res = cf_api(
                cfg,
                "PUT",
                f"/accounts/{cfg['account_id']}/storage/kv/namespaces/{cfg['kv_id']}/values/{key}",
                body=data,
                content_type="application/octet-stream",
            )
            if not res.get("success"):
                print(f"KV upload failed for ui:{rel}: {res}", file=sys.stderr)
                sys.exit(1)
            count += 1
            print(f"  Uploaded ui:{rel} ({len(data)} B)")
    print(f"Uploaded {count} J CINEMA frontend assets to Cloudflare Edge KV.")

def bind_custom_domain(cfg):
    # Remove any conflicting CNAME/A/AAAA record for hub.rojgardirect.com (e.g. old phone-nas tunnel)
    dns = cf_api(cfg, "GET", f"/zones/{cfg['zone_id']}/dns_records?name={CUSTOM_HOST}")
    for rec in (dns.get("result") or []):
        if rec.get("type") == "CNAME" and "cfargotunnel.com" in (rec.get("content") or ""):
            print(f"Removing old tunnel DNS record {rec['id']} ({rec['content']})...")
            cf_api(cfg, "DELETE", f"/zones/{cfg['zone_id']}/dns_records/{rec['id']}")

    res = cf_api(cfg, "PUT", f"/accounts/{cfg['account_id']}/workers/domains", {
        "environment": "production",
        "hostname": CUSTOM_HOST,
        "service": WORKER_NAME,
        "zone_id": cfg["zone_id"],
    })
    if not res.get("success"):
        print("Custom domain bind response:", json.dumps(res))
    else:
        print(f"Bound custom domain https://{CUSTOM_HOST} -> {WORKER_NAME}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--init-secrets", action="store_true")
    ap.add_argument("--bind-domain", action="store_true")
    args = ap.parse_args()

    cfg = load_cfg()
    for k in ("email", "api_key", "account_id", "zone_id", "d1_id", "kv_id"):
        if not cfg[k]:
            print(f"Missing config: {k}", file=sys.stderr)
            sys.exit(1)

    bindings = [
        {"type": "d1", "name": "DB", "id": cfg["d1_id"]},
        {"type": "kv_namespace", "name": "KV", "namespace_id": cfg["kv_id"]},
    ]
    if args.init_secrets:
        bindings.extend(load_local_secrets(cfg))

    metadata = {
        "main_module": "worker.js",
        "compatibility_date": "2025-05-01",
        "bindings": bindings,
        "keep_bindings": [] if args.init_secrets else ["secret_text"],
    }

    boundary = "----CinemaNASBoundary" + uuid.uuid4().hex
    parts = []

    def add_part(name, filename, ctype, data):
        disp = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        parts.append(
            f"--{boundary}\r\nContent-Disposition: {disp}\r\nContent-Type: {ctype}\r\n\r\n".encode()
            + data + b"\r\n"
        )

    add_part("metadata", None, "application/json", json.dumps(metadata).encode())
    for mod in MODULES:
        with open(os.path.join(WORKER_DIR, mod), "rb") as f:
            add_part(mod, mod, "application/javascript+module", f.read())

    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    res = cf_api(
        cfg,
        "PUT",
        f"/accounts/{cfg['account_id']}/workers/scripts/{WORKER_NAME}",
        body=body,
        content_type=f"multipart/form-data; boundary={boundary}",
    )
    if not res.get("success"):
        print("Deploy FAILED:", json.dumps(res, indent=2), file=sys.stderr)
        sys.exit(1)
    if os.environ.get("SKIP_KV_ASSETS") != "1":
        upload_frontend_assets(cfg)
    print(f"Deployed {WORKER_NAME} successfully (etag={res['result'].get('etag', 'n/a')})")

    if args.bind_domain:
        bind_custom_domain(cfg)


if __name__ == "__main__":
    main()
