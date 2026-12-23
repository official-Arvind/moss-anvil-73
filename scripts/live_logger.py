#!/usr/bin/env python3
"""
Lightweight live log + movie title shipper to J Cinema Cloudflare Edge KV (/api/sync/run-log).
Streams real-time stdout/progress lines to the Admin Panel Live Log viewer while GitHub Actions runs.
"""
import datetime
import json
import os
import re
import time
import urllib.request

API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").strip().rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "").strip()
RUN_ID = str(os.environ.get("GITHUB_RUN_ID", "")).strip()


class LiveLogShipper:
    def __init__(self, job_name: str = "main", movie_title: str = ""):
        self.job_name = (job_name or "main").strip()[:120]
        self.job_slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", self.job_name).strip("_")[:64] or "main"
        self.movie_title = (movie_title or "").strip()[:140]
        self.buf = []
        self.last_flush = 0.0
        self.meta = {
            "status": "running",
            "phase": "starting",
            "percent": 0.0,
            "speed": "",
            "eta": "",
        }

    def set_movie(self, title: str):
        if title:
            self.movie_title = title.strip()[:140]

    def log(self, line: str, force: bool = False):
        ts = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M:%S")
        clean = (line or "").rstrip("\r\n")
        if clean:
            self.buf.append(f"[{ts}] {clean}")
            if len(self.buf) > 120:
                self.buf = self.buf[-120:]
        if force or (time.time() - self.last_flush) >= 15.0:
            self.flush()

    def update(self, force: bool = False, **kwargs):
        if "movie_title" in kwargs and kwargs["movie_title"]:
            self.movie_title = str(kwargs.pop("movie_title")).strip()[:140]
        self.meta.update(kwargs)
        if force or (time.time() - self.last_flush) >= 15.0:
            self.flush()

    def flush(self):
        if not RUN_ID or not SYNC_SECRET or not API_BASE:
            self.buf.clear()
            return
        self.last_flush = time.time()
        lines = self.buf[:]
        self.buf.clear()
        payload = {
            "run_id": RUN_ID,
            "job_name": self.job_name,
            "job_slug": self.job_slug,
            "movie_title": self.movie_title,
            "status": self.meta.get("status", "running"),
            "phase": self.meta.get("phase", ""),
            "percent": self.meta.get("percent", 0.0),
            "speed": self.meta.get("speed", ""),
            "eta": self.meta.get("eta", ""),
            "lines": lines,
        }
        try:
            req = urllib.request.Request(
                f"{API_BASE}/api/sync/run-log",
                data=json.dumps(payload).encode("utf-8"),
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "X-Sync-Secret": SYNC_SECRET,
                    "User-Agent": "JCinema-Runner/1.0",
                },
            )
            with urllib.request.urlopen(req, timeout=6) as r:
                r.read()
        except Exception:
            self.last_flush = time.time() + 30.0  # back off 45s total on transient errors
