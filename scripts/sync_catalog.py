#!/usr/bin/env python3
"""
J CINEMA v6.1 — Multi-Drive Native Google Drive v3 + Google Photos Shared Albums + Cinemeta IMDB tt* Catalog Syncer
"""
import hashlib, html, json, os, pathlib, re, sys, urllib.parse, urllib.request

VIDEO_EXTS = {".mkv", ".mp4", ".m4v", ".mov", ".webm", ".avi"}
SUB_EXTS = {".srt", ".vtt"}
SKIP_ROOT_FOLDERS = {
    "redmi", "ruby", "dcim", "whatsapp", "snapchat", "instagram",
    "yolo_videos", "sigma ( men ) 🗿", "google earth", "backups", "backup"
}
API_BASE = os.environ.get("CINEMA_API_BASE", "https://hub.rojgardirect.com").rstrip("/")
SYNC_SECRET = os.environ.get("SYNC_SECRET", "")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"

CINEMETA_CACHE, TVMAZE_CACHE, ITUNES_CACHE = {}, {}, {}

def clean_bom(s: str) -> str:
    return re.sub(r"\s{2,}", " ", re.sub(r"[\u200b-\u200f\ufeff]", "", str(s or ""))).strip()

def make_id(key: str) -> str:
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]

def http_json(url: str, method="GET", body=None, headers=None, timeout=25):
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        if isinstance(body, bytes):
            data = body
        else:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))

def get_access_token(drive):
    body = urllib.parse.urlencode({
        "client_id": drive["client_id"],
        "client_secret": drive["client_secret"],
        "refresh_token": drive["refresh_token"],
        "grant_type": "refresh_token",
    }).encode()
    d = http_json("https://oauth2.googleapis.com/token", method="POST", body=body,
                  headers={"Content-Type": "application/x-www-form-urlencoded"})
    return d["access_token"]

def gdrive_about(tok):
    d = http_json("https://www.googleapis.com/drive/v3/about?fields=user(emailAddress),storageQuota",
                  headers={"Authorization": f"Bearer {tok}"})
    q = d.get("storageQuota") or {}
    total = int(q.get("limit") or 0)
    used = int(q.get("usage") or 0)
    return {"total_bytes": total, "used_bytes": used, "free_bytes": max(0, total - used)}

def gdrive_list_root(tok, parent_id="root"):
    out = []
    page_token = None
    while True:
        params = {
            "q": f"'{parent_id}' in parents and trashed=false",
            "fields": "nextPageToken,files(id,name,mimeType,size)",
            "pageSize": 200,
        }
        if page_token:
            params["pageToken"] = page_token
        d = http_json("https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params),
                      headers={"Authorization": f"Bearer {tok}"})
        out.extend(d.get("files") or [])
        page_token = d.get("nextPageToken")
        if not page_token:
            break
    return out

def gdrive_ensure_folder(tok, parent_id, name):
    safe_name = name.replace("'", "\\'")
    params = {
        "q": f"'{parent_id}' in parents and name='{safe_name}' and mimeType='application/vnd.google-apps.folder' and trashed=false",
        "fields": "files(id,name)",
        "pageSize": 5,
    }
    d = http_json("https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params),
                  headers={"Authorization": f"Bearer {tok}"})
    files = d.get("files") or []
    if files:
        return files[0]["id"]
    created = http_json(
        "https://www.googleapis.com/drive/v3/files?fields=id,name",
        method="POST",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        body={"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]},
    )
    return created["id"]

def gdrive_move_file(tok, file_id, old_parent_id, new_parent_id):
    if old_parent_id == new_parent_id:
        return
    params = {"addParents": new_parent_id, "removeParents": old_parent_id, "fields": "id,parents"}
    http_json(
        f"https://www.googleapis.com/drive/v3/files/{file_id}?" + urllib.parse.urlencode(params),
        method="PATCH",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        body={},
    )

def gdrive_list_recursive(tok, folder_id, prefix=""):
    out = []
    page_token = None
    while True:
        params = {
            "q": f"'{folder_id}' in parents and trashed=false",
            "fields": "nextPageToken,files(id,name,mimeType,size)",
            "pageSize": 200,
        }
        if page_token:
            params["pageToken"] = page_token
        d = http_json("https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params),
                      headers={"Authorization": f"Bearer {tok}"})
        for f in d.get("files") or []:
            rel = f"{prefix}/{f['name']}" if prefix else f["name"]
            if f.get("mimeType") == "application/vnd.google-apps.folder":
                if f["name"].lower() in SKIP_ROOT_FOLDERS or f["name"].startswith("."):
                    continue
                out.extend(gdrive_list_recursive(tok, f["id"], rel))
            else:
                out.append({"ID": f["id"], "Name": f["name"], "Path": rel, "Size": int(f.get("size") or 0)})
        page_token = d.get("nextPageToken")
        if not page_token:
            break
    return out

def gdrive_download_text(tok, file_id):
    req = urllib.request.Request(
        f"https://www.googleapis.com/drive/v3/files/{urllib.parse.quote(file_id)}?alt=media",
        headers={"Authorization": f"Bearer {tok}", "User-Agent": UA}
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read().decode("utf-8", errors="replace")

def strip_html(text: str) -> str:
    return clean_bom(html.unescape(re.sub(r"<[^>]+>", "", text or "")))

LEET_MAP = str.maketrans("013457", "oieast")

def decode_leetspeak(s: str) -> str:
    out = []
    for tok in s.split():
        # Decode mixed letter+digit tokens that aren't resolutions, codecs, or episode tags
        if (re.search(r"[A-Za-z]", tok) and re.search(r"[0-9]", tok)
                and not re.match(r"^(2160p|1080p|720p|480p|360p|4k|8k|x264|x265|h264|h265|10bit|5\.1|7\.1|s\d+e\d+|e\d+|s\d+|\d+gb|\d+mb)$", tok, re.I)):
            dec = tok.translate(LEET_MAP)
            # Fix common '1' -> 'l' in words like B1ur4y -> Bluray, M4s414 -> Masala
            dec = re.sub(r"biuray", "bluray", dec, flags=re.I)
            dec = re.sub(r"masai[ae]", "masala", dec, flags=re.I)
            out.append(dec)
        else:
            out.append(tok)
    return " ".join(out)

TITLE_ALIASES = {
    "vaiana 2": "Moana 2",
    "badass ravikumar": "Badass Ravi Kumar",
    "deadpool and wolverine": "Deadpool & Wolverine",
    "shin chan movie 10 masala story": "Shin Chan: Masala Story",
}

def clean_name(raw: str) -> str:
    s = str(raw or "").lstrip("~").strip()
    # Strip leading site domains like CoolsAnime.Com_
    s = re.sub(r"^[A-Za-z0-9-]+\.(com|net|org|in|vip|art|vin|co)[\s._-]+", "", s, flags=re.I)
    # Strip trailing copy suffix _1 or (1)
    s = re.sub(r"[_\s]+\d+$", "", s)
    # Strip bracketed/parenthesized tags EXCEPT 4-digit years
    s = re.sub(r"\[[^\]]*\]", " ", s)
    s = re.sub(r"\((?!19\d{2}\)|20\d{2}\))[^)]*\)", " ", s)
    s = re.sub(r"[._]+", " ", s)
    s = decode_leetspeak(s)
    s = re.split(
        r"\b(2160p|1080p|720p|480p|360p|4k|uhd|web-?dl|webrip|bluray|brrip|hdrip|hdtc|pre-?hd|camrip|amzn|nf|hevc|x265|x264|h\.?264|h\.?265|10bit|hdr|dovi|multi|hindi|english|dubbed|south|dual\s+audio|uncut|unrated|extended|collector'?s?\s+edition|special\s+edition|director'?s?\s+cut|theatrical(\s+cut)?|ultimate\s+edition|anniversary\s+edition|remastered|full\s+movie|ddp|aac|imax|encore|esub|hdhub|4khdhub|original\s+reloaded)\b",
        s, flags=re.IGNORECASE,
    )[0]
    s = re.sub(r"\b(the\s+movie)\s*$", "", s, flags=re.I)
    s = re.sub(r"\s*-\s*$", "", s)
    s = re.sub(r"(\w)\s*-\s+(\w)", r"\1: \2", s)
    s = clean_bom(re.sub(r"\s+", " ", s).strip(" -_~()"))
    low = s.lower()
    for k, v in TITLE_ALIASES.items():
        if low == k or low.startswith(k + " "):
            return v
    return s

def parse_media_info(root_dir: str, rel_path: str):
    fname = pathlib.PurePosixPath(rel_path).stem
    fname_clean = re.sub(r"\s*-\s*1080p$", "", fname, flags=re.IGNORECASE).lstrip("~")
    m_ep = re.search(r"S(\d{1,2})[\s._-]*E(\d{1,3})", fname_clean, re.IGNORECASE)
    if not m_ep:
        m_ep = re.search(r"Season[\s._-]*(\d{1,2})[\s._-]*Episode[\s._-]*(\d{1,3})", fname_clean, re.IGNORECASE)
    year_m = re.search(r"(?:^|[\s._(-])(19\d{2}|20\d{2})(?:$|[\s._)-])", fname_clean)
    year = int(year_m.group(1)) if year_m else 0

    if m_ep or root_dir.lower() in ("shows", "series", "anime"):
        season = int(m_ep.group(1)) if m_ep else 1
        episode = int(m_ep.group(2)) if m_ep else 1
        before_ep = fname_clean[: m_ep.start()] if m_ep else fname_clean
        show_name = clean_name(before_ep) or clean_name(pathlib.PurePosixPath(rel_path).parts[0])
        show_name = re.sub(r"\bS\d{1,2}\b", "", show_name, flags=re.IGNORECASE).strip()
        if year:
            show_name = re.sub(rf"\b{year}\b", "", show_name).strip()
        return {"media_type": "episode", "title": clean_bom(f"{show_name} S{season:02d}E{episode:02d}"),
                "show_name": clean_bom(show_name or "Unknown Show"), "season": season, "episode": episode, "year": year}

    title = clean_name(fname_clean)
    if year:
        title = re.sub(r"\(\s*\)", "", re.sub(rf"\b{year}\b", "", title)).strip(" -_()")
    return {"media_type": "movie", "title": clean_bom(title or fname_clean), "show_name": "", "season": 0, "episode": 0, "year": year}

def fetch_cinemeta(kind: str, query: str, year: int = 0):
    c_type = "series" if kind == "episode" else "movie"
    key = (c_type, query.lower(), year)
    if key in CINEMETA_CACHE:
        return CINEMETA_CACHE[key]
    res = {}
    try:
        queries = [query]
        if ":" in query:
            queries.append(query.split(":", 1)[0].strip())
        words = query.split()
        if len(words) > 2:
            queries.append(" ".join(words[:2]))
        if len(words) > 1:
            queries.append(words[0])
        metas = []
        seen_q = set()
        for qcand in queries:
            qcand = qcand.strip()
            if not qcand or qcand.lower() in seen_q:
                continue
            seen_q.add(qcand.lower())
            data = http_json(f"https://v3-cinemeta.strem.io/catalog/{c_type}/top/search={urllib.parse.quote(qcand)}.json", timeout=15)
            metas = data.get("metas") or []
            if metas:
                break
        best = None
        if metas:
            if year:
                for m in metas[:6]:
                    if str(year) in str(m.get("releaseInfo") or ""):
                        best = m
                        break
            best = best or metas[0]
        if best:
            imdb_id = best.get("imdb_id") or best.get("id") or ""
            full = best
            if imdb_id.startswith("tt"):
                try:
                    fm = http_json(f"https://v3-cinemeta.strem.io/meta/{c_type}/{imdb_id}.json", timeout=15)
                    if fm.get("meta"):
                        full = fm["meta"]
                except Exception:
                    pass
            ym = re.search(r"(19|20)\d{2}", str(full.get("releaseInfo") or ""))
            r_str = str(full.get("imdbRating") or "")
            raw_genres = list(full.get("genres") or [])
            country = str(full.get("country") or "").lower()
            lang = str(full.get("language") or "").lower()
            g_low = {str(g).lower() for g in raw_genres}
            junk = {"hubdrive", "4khdhub", "hdhub4u", "mkv", "mp4", "1080p", "2160p", "4k", "720p", "unknown", "other"}
            auto_cats = []
            seen_cats = set()
            def _add_cat(tag):
                t = str(tag or "").strip()
                if t and t.lower() not in junk and t.lower() not in seen_cats:
                    seen_cats.add(t.lower())
                    auto_cats.append(t)
            is_anim = "animation" in g_low or any(k in query.lower() for k in ("doraemon", "shin chan", "chainsaw man", "pokemon", "naruto", "one piece"))
            is_japan = "japan" in country or "japanese" in lang
            is_india = "india" in country or any(l in lang for l in ("hindi", "telugu", "tamil", "malayalam", "kannada", "punjabi", "marathi", "bengali"))
            is_south = any(l in lang for l in ("telugu", "tamil", "malayalam", "kannada"))
            is_korean = "korea" in country or "korean" in lang
            is_western = any(c in country for c in ("united states", "usa", "uk", "united kingdom", "canada", "australia", "new zealand", "ireland", "france", "germany", "spain")) or ("english" in lang and not is_india and not is_japan and not is_korean)
            if is_anim and is_japan:
                _add_cat("Anime")
                _add_cat("Cartoon")
            elif is_anim:
                _add_cat("Cartoon")
            if is_south:
                _add_cat("South Indian")
                _add_cat("Bollywood")
            elif is_india:
                _add_cat("Bollywood")
            elif is_korean:
                _add_cat("K-Drama")
            elif is_western and not (is_anim and is_japan):
                _add_cat("Hollywood")
            if kind == "episode":
                _add_cat("Web Series")
            for g in raw_genres:
                _add_cat(g)
            res = {
                "imdb_id": imdb_id if imdb_id.startswith("tt") else "",
                "poster": full.get("poster") or best.get("poster") or "",
                "backdrop": full.get("background") or full.get("poster") or "",
                "overview": strip_html(full.get("description") or ""),
                "rating": float(r_str) if r_str.replace(".", "", 1).isdigit() else 0.0,
                "genres": auto_cats,
                "year": int(ym.group(0)) if ym else year,
            }
    except Exception as e:
        pass  # silent on public logs
    CINEMETA_CACHE[key] = res
    return res

def fetch_tvmaze_ep(show_name: str, season: int, episode: int):
    k = show_name.lower()
    if k not in TVMAZE_CACHE:
        TVMAZE_CACHE[k] = None
        try:
            TVMAZE_CACHE[k] = http_json(f"https://api.tvmaze.com/singlesearch/shows?q={urllib.parse.quote(show_name)}&embed=episodes", timeout=15)
        except Exception:
            pass
    show = TVMAZE_CACHE[k]
    if not show:
        return {}
    ep_map = {(e.get("season"), e.get("number")): e for e in ((show.get("_embedded") or {}).get("episodes") or [])}
    ep = ep_map.get((season, episode)) or {}
    return {
        "imdb_id": (show.get("externals") or {}).get("imdb") or "",
        "ep_title": clean_bom(ep.get("name") or ""),
        "ep_overview": strip_html(ep.get("summary") or show.get("summary") or ""),
        "ep_thumb": ((ep.get("image") or {}).get("original") or (show.get("image") or {}).get("original") or ""),
        "poster": (show.get("image") or {}).get("original") or "",
        "rating": float((show.get("rating") or {}).get("average") or 0),
        "genres": show.get("genres") or [],
    }

def fetch_itunes_movie(title: str):
    k = title.lower()
    if k in ITUNES_CACHE:
        return ITUNES_CACHE[k]
    res = {}
    try:
        d = http_json(f"https://itunes.apple.com/search?media=movie&limit=3&term={urllib.parse.quote(title)}", timeout=15)
        if d.get("results"):
            m = d["results"][0]
            art = (m.get("artworkUrl100") or "").replace("100x100bb", "600x900bb")
            res = {"poster": art, "backdrop": art, "overview": m.get("longDescription") or m.get("shortDescription") or ""}
    except Exception:
        pass
    ITUNES_CACHE[k] = res
    return res

def check_gphoto_video(lh3_url: str):
    """Verify if a Google Photos lh3 media URL is a streamable video and extract its real filename from =dv Content-Disposition."""
    filename = ""
    orig_sz = 0
    try:
        req = urllib.request.Request(lh3_url + "=dv", method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            ct = (r.headers.get("Content-Type") or "").lower()
            cd = r.headers.get("Content-Disposition") or ""
            m_utf8 = re.search(r"filename\*=UTF-8''([^;]+)", cd)
            if m_utf8:
                filename = urllib.parse.unquote(m_utf8.group(1))
            else:
                m_q = re.search(r'filename="([^"]+)"', cd)
                if m_q:
                    filename = m_q.group(1)
            if "video/" in ct or any(filename.lower().endswith(ext) for ext in VIDEO_EXTS):
                orig_sz = int(r.headers.get("Content-Length") or 0)
    except Exception:
        pass

    for suffix in ("=m37", "=m22", "=m18"):
        try:
            req = urllib.request.Request(lh3_url + suffix, method="HEAD", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=10) as r:
                ct = (r.headers.get("Content-Type") or "").lower()
                if "video/" in ct or "octet-stream" in ct:
                    return True, int(r.headers.get("Content-Length") or orig_sz or 0), filename
        except Exception:
            continue

    if orig_sz > 0:
        return True, orig_sz, filename
    return False, 0, ""

def scan_gphotos_album(album_url: str, album_label: str):
    print(f"Scanning Google Photos album: {album_label} ({album_url})")
    videos = []
    try:
        req = urllib.request.Request(album_url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=25) as r:
            page = r.read().decode("utf-8", errors="replace")
        lh3_list = []
        seen = set()
        for m in re.findall(r"https://lh3\.googleusercontent\.com/pw/[A-Za-z0-9_-]+", page):
            if m not in seen:
                seen.add(m)
                lh3_list.append(m)
        print(f"  Found {len(lh3_list)} media URL(s) in album; probing video metadata...")
        idx = 0
        for u in lh3_list:
            is_vid, sz, filename = check_gphoto_video(u)
            if not is_vid:
                continue
            idx += 1
            if filename:
                info = parse_media_info("Movies", filename)
            else:
                info = {"media_type": "movie", "title": clean_bom(f"Video {idx}"), "show_name": "", "season": 0, "episode": 0, "year": 0}

            query_name = info["show_name"] if info["media_type"] == "episode" else info["title"]
            cm = fetch_cinemeta(info["media_type"], query_name, info["year"])
            tv = fetch_tvmaze_ep(info["show_name"], info["season"], info["episode"]) if info["media_type"] == "episode" else {}
            it = fetch_itunes_movie(info["title"]) if (info["media_type"] == "movie" and not cm.get("poster")) else {}

            title = info["title"]
            if info["media_type"] == "episode":
                ep_name = tv.get("ep_title") or ""
                title = f"S{info['season']:02d}E{info['episode']:02d} — {ep_name}" if ep_name else f"S{info['season']:02d}E{info['episode']:02d}"

            poster = cm.get("poster") or tv.get("poster") or it.get("poster") or (u + "=w600-h900-c")
            backdrop = tv.get("ep_thumb") or cm.get("backdrop") or it.get("backdrop") or (u + "=w1280")
            overview = tv.get("ep_overview") or cm.get("overview") or it.get("overview") or ""
            rating = cm.get("rating") or tv.get("rating") or 0.0
            genres = cm.get("genres") or tv.get("genres") or []
            imdb_id = cm.get("imdb_id") or tv.get("imdb_id") or ""
            year = cm.get("year") or info["year"] or 0

            videos.append({
                "id": make_id(f"gphotos:{u}"),
                "media_type": info["media_type"],
                "title": clean_bom(title),
                "show_name": info["show_name"],
                "season": info["season"],
                "episode": info["episode"],
                "year": year,
                "file_path": f"GooglePhotos/{filename or f'Video_{idx}.mp4'}",
                "gdrive_file_id": u,
                "opt_file_id": u,
                "size_bytes": sz,
                "opt_size": sz,
                "duration_sec": 0,
                "poster": poster,
                "backdrop": backdrop,
                "overview": overview,
                "rating": rating,
                "genres": genres,
                "imdb_id": imdb_id,
                "drive_id": "gphotos",
            })
            print(f"    + [gphotos:{info['media_type']}] {info['show_name'] + ' ' if info['show_name'] else ''}{title} ({year}) | imdb={imdb_id} | file={filename[:48]}")
    except Exception as e:
        print(f"  [gphotos] error scanning {album_url}: {e}")
    return videos

def main():
    if not SYNC_SECRET:
        print("SYNC_SECRET not set!", file=sys.stderr)
        sys.exit(1)

    sync_meta = http_json(f"{API_BASE}/api/sync/drives", headers={"X-Sync-Secret": SYNC_SECRET})
    drives = sync_meta.get("drives") or []
    hidden_file_ids = set(sync_meta.get("hidden_file_ids") or [])
    print(f"Loaded {len(drives)} enabled Drive(s) from catalog API (excluded={len(hidden_file_ids)}).")

    items_out, subs_out, drive_quotas, albums_data = [], [], [], []

    for d in drives:
        drive_id = d["id"]
        cfg_folders = [f.strip() for f in (d.get("root_folders") or "Movies,Shows,Anime,Series").split(",") if f.strip()]
        cfg_lower = {f.lower() for f in cfg_folders} | {
            "movies", "shows", "anime", "series", "cartoon", "cartoons",
            "web series", "webseries", "hollywood", "bollywood", "hindi",
            "nsfw", "18+", "adult", "cinema_nas", "documentaries",
        }
        print(f"Scanning Drive ({len(cfg_folders)} configured folder(s))...")
        try:
            tok = get_access_token(d)
            ab = gdrive_about(tok)
            drive_quotas.append({"id": drive_id, **ab})
            root_entries = gdrive_list_root(tok)
        except Exception as e:
            print(f"  [ERROR] Drive OAuth failed: {type(e).__name__}")
            continue

        # STRICT 2-FOLDER ISOLATION: Auto-ensure J Cinema/Movies & J Cinema/Shows on every enabled Drive.
        # Auto-route loose video files inside J Cinema/ or J Cinema/Shows/ into the right folder/show subfolder.
        folders_to_scan = []
        root_videos = []
        try:
            jc_id = gdrive_ensure_folder(tok, "root", "J Cinema")
            movies_id = gdrive_ensure_folder(tok, jc_id, "Movies")
            shows_id = gdrive_ensure_folder(tok, jc_id, "Shows")

            # Auto-route any loose video files dropped directly in J Cinema/ root
            jc_children = gdrive_list_root(tok, jc_id)
            for sub in jc_children:
                sname = (sub.get("name") or "").strip()
                if sub.get("mimeType") == "application/vnd.google-apps.folder":
                    continue
                ext = pathlib.PurePosixPath(sname).suffix.lower()
                if ext in VIDEO_EXTS:
                    info_tmp = parse_media_info("Root", sname)
                    if info_tmp["media_type"] == "episode":
                        show_sub_id = gdrive_ensure_folder(tok, shows_id, info_tmp["show_name"] or "Unknown Show")
                        gdrive_move_file(tok, sub["id"], jc_id, show_sub_id)
                    else:
                        gdrive_move_file(tok, sub["id"], jc_id, movies_id)

            # Auto-organize any loose episode files dropped directly in J Cinema/Shows/ into J Cinema/Shows/<Show Name>/
            shows_children = gdrive_list_root(tok, shows_id)
            for sub in shows_children:
                if sub.get("mimeType") == "application/vnd.google-apps.folder":
                    continue
                sname = (sub.get("name") or "").strip()
                ext = pathlib.PurePosixPath(sname).suffix.lower()
                if ext in VIDEO_EXTS:
                    info_tmp = parse_media_info("Shows", sname)
                    show_folder_name = info_tmp.get("show_name") or "Unknown Show"
                    show_sub_id = gdrive_ensure_folder(tok, shows_id, show_folder_name)
                    gdrive_move_file(tok, sub["id"], shows_id, show_sub_id)

            folders_to_scan = [("Movies", movies_id, True), ("Shows", shows_id, True)]
            print("  [J Cinema] strict 2-folder mode active (Movies, Shows)")
        except Exception as e:
            print(f"  [ERROR] J Cinema folder setup failed: {type(e).__name__}")
            continue

        def process_files(folder_label, files, min_bytes=0):
            originals, optimized, sub_files = {}, {}, []
            for f in files:
                rel = f["Path"]
                ext = pathlib.PurePosixPath(rel).suffix.lower()
                if ext in SUB_EXTS:
                    sub_files.append((folder_label, rel, f))
                    continue
                if ext not in VIDEO_EXTS or f["Size"] < min_bytes:
                    continue
                if min_bytes > 0 and re.match(r"^(VID|IMG|PXL|MOV|DSC|MVI|SCREEN)[_\s-]?\d{6,}", pathlib.PurePosixPath(rel).stem, re.I):
                    continue
                stem = pathlib.PurePosixPath(rel).stem
                parent = str(pathlib.PurePosixPath(rel).parent)
                if re.search(r"\s*-\s*1080p$", stem, re.IGNORECASE) and ext == ".mp4":
                    base_stem = re.sub(r"\s*-\s*1080p$", "", stem, flags=re.IGNORECASE)
                    optimized[(parent, base_stem.lower())] = f
                elif re.search(r"\s*-\s*4K-H264$", stem, re.IGNORECASE) and ext == ".mp4":
                    base_stem = re.sub(r"\s*-\s*4K-H264$", "", stem, flags=re.IGNORECASE)
                    optimized[(parent, base_stem.lower() + "::4k_h264")] = f
                elif re.search(r"\s*-\s*4K-HEVC$", stem, re.IGNORECASE) and ext == ".mp4":
                    base_stem = re.sub(r"\s*-\s*4K-HEVC$", "", stem, flags=re.IGNORECASE)
                    optimized[(parent, base_stem.lower() + "::4k_hevc")] = f
                else:
                    originals[(parent, stem.lower())] = (rel, f)

            for (parent, bstem), opt_f in optimized.items():
                if "::4k_" in bstem:
                    continue
                if (parent, bstem) not in originals:
                    originals[(parent, bstem)] = (opt_f["Path"], opt_f)

            for (parent, stem_low), (rel, orig_f) in originals.items():
                opt_f = optimized.get((parent, stem_low))
                uhd_h264_f = optimized.get((parent, stem_low + "::4k_h264"))
                uhd_hevc_f = optimized.get((parent, stem_low + "::4k_hevc"))
                info = parse_media_info(folder_label, rel)
                full_path = f"{folder_label}/{rel}" if folder_label != "Root" else rel
                media_id = make_id(f"{drive_id}:{full_path}")

                query_name = info["show_name"] if info["media_type"] == "episode" else info["title"]
                cm = fetch_cinemeta(info["media_type"], query_name, info["year"])
                imdb_id = cm.get("imdb_id") or ""
                poster = cm.get("poster") or ""
                backdrop = cm.get("backdrop") or ""
                overview = cm.get("overview") or ""
                rating = cm.get("rating") or 0.0
                genres = list(cm.get("genres") or [])
                fl_low = (folder_label or "").strip().lower()
                folder_tag_map = {
                    "anime": ["Anime", "Animation"],
                    "cartoon": ["Cartoon", "Animation"],
                    "cartoons": ["Cartoon", "Animation"],
                    "web series": ["Web Series"],
                    "webseries": ["Web Series"],
                    "hollywood": ["Hollywood"],
                    "bollywood": ["Bollywood"],
                    "hindi": ["Bollywood"],
                    "nsfw": ["NSFW"],
                    "18+": ["NSFW"],
                    "adult": ["NSFW"],
                }
                extra_tags = folder_tag_map.get(fl_low)
                if extra_tags:
                    for tg in extra_tags:
                        if tg.lower() not in {g.lower() for g in genres}:
                            genres.append(tg)
                elif fl_low and fl_low not in ("root", "movies", "shows", "series", "cinema_nas"):
                    if folder_label.lower() not in {g.lower() for g in genres}:
                        genres.append(folder_label)
                year = cm.get("year") or info["year"]
                title = clean_bom(info["title"])

                if info["media_type"] == "episode":
                    tm = fetch_tvmaze_ep(info["show_name"], info["season"], info["episode"])
                    if tm.get("ep_title"):
                        title = clean_bom(f"S{info['season']:02d}E{info['episode']:02d} — {tm['ep_title']}")
                    imdb_id = imdb_id or tm.get("imdb_id") or ""
                    poster = poster or tm.get("poster") or ""
                    backdrop = tm.get("ep_thumb") or backdrop
                    overview = tm.get("ep_overview") or overview
                    rating = rating or tm.get("rating") or 0.0
                    genres = genres or tm.get("genres") or []
                elif not poster:
                    it = fetch_itunes_movie(info["title"])
                    poster = it.get("poster") or ""
                    backdrop = it.get("backdrop") or poster
                    overview = overview or it.get("overview") or ""

                pass  # redacted from public runner logs
                items_out.append({
                    "id": media_id, "media_type": info["media_type"], "title": title,
                    "show_name": clean_bom(info["show_name"]), "season": info["season"], "episode": info["episode"],
                    "year": year, "file_path": full_path, "gdrive_file_id": orig_f["ID"],
                    "opt_file_id": opt_f["ID"] if opt_f else "",
                    "size_bytes": orig_f["Size"], "opt_size": opt_f["Size"] if opt_f else 0,
                    "uhd_h264_file_id": uhd_h264_f["ID"] if uhd_h264_f else "",
                    "uhd_h264_size": uhd_h264_f["Size"] if uhd_h264_f else 0,
                    "uhd_hevc_file_id": uhd_hevc_f["ID"] if uhd_hevc_f else "",
                    "uhd_hevc_size": uhd_hevc_f["Size"] if uhd_hevc_f else 0,
                    "duration_sec": 0, "poster": poster, "backdrop": backdrop, "overview": overview,
                    "rating": rating, "genres": genres, "imdb_id": imdb_id, "drive_id": drive_id,
                })

                for _sf, srel, sf in sub_files:
                    sparent = str(pathlib.PurePosixPath(srel).parent)
                    sstem = pathlib.PurePosixPath(srel).stem.lower()
                    if sparent == parent and sstem.startswith(stem_low):
                        lang = "hi" if (".hi" in sstem or "hindi" in sstem) else "en"
                        try:
                            raw_sub = gdrive_download_text(tok, sf["ID"])
                            if not raw_sub.lstrip().startswith("WEBVTT"):
                                raw_sub = "WEBVTT\n\n" + re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", raw_sub.replace("\r\n", "\n"))
                            subs_out.append({
                                "id": make_id(f"{media_id}:{sf['ID']}"),
                                "media_id": media_id, "lang": lang,
                                "label": "Hindi" if lang == "hi" else "English",
                                "vtt_content": raw_sub,
                            })
                        except Exception:
                            pass

        for folder_name, fid, is_primary in folders_to_scan:
            files = gdrive_list_recursive(tok, fid)
            min_b = 0 if is_primary else 150 * 1024 * 1024
            if files:
                print(f"  [folder] scanned {len(files)} file(s)")
                process_files(folder_name, files, min_bytes=min_b)

        if root_videos:
            print(f"  [root] scanned {len(root_videos)} video(s)")
            process_files("Root", root_videos, min_bytes=150 * 1024 * 1024)

    # Google Photos integration removed
    for al in []:
        aurl = al.get("url") or ""
        alabel = al.get("label") or "Google Photos Album"
        if not aurl:
            continue
        gp_vids = scan_gphotos_album(aurl, alabel)
        items_out.extend(gp_vids)
        albums_data.append({"id": aurl, "url": aurl, "title": alabel, "videos": gp_vids})

    # Deduplicate exact same movie/episode (prefer Drive over gphotos, then larger size_bytes)
    best_by_key = {}
    for it in items_out:
        norm_title = re.sub(r"[^a-z0-9]+", "", (it.get("show_name") if it["media_type"] == "episode" else it.get("title") or "").lower())
        key_id = it.get("imdb_id") or norm_title
        if it["media_type"] == "episode":
            dkey = ("episode", key_id, it.get("season", 0), it.get("episode", 0))
        else:
            dkey = ("movie", key_id, it.get("year", 0))
        prev = best_by_key.get(dkey)
        if not prev:
            best_by_key[dkey] = it
        else:
            # Prefer Drive over Google Photos; if same source, prefer larger size_bytes (1080p over 480p/720p)
            prev_rank = (0 if prev.get("drive_id") == "gphotos" else 1, prev.get("size_bytes", 0))
            curr_rank = (0 if it.get("drive_id") == "gphotos" else 1, it.get("size_bytes", 0))
            if curr_rank > prev_rank:
                winner, loser = dict(it), prev
            else:
                winner, loser = dict(prev), it
            for fld in ("opt_file_id", "opt_size", "uhd_h264_file_id", "uhd_h264_size", "uhd_hevc_file_id", "uhd_hevc_size", "poster", "backdrop", "overview", "imdb_id"):
                if not winner.get(fld) and loser.get(fld):
                    winner[fld] = loser[fld]
            best_by_key[dkey] = winner
    before_n = len(items_out)
    items_out = list(best_by_key.values())
    if len(items_out) < before_n:
        print(f"Deduplicated {before_n - len(items_out)} lower-quality/duplicate copy(ies); {len(items_out)} unique item(s) remaining.")

    if hidden_file_ids:
        items_out = [
            it for it in items_out
            if it.get("gdrive_file_id") not in hidden_file_ids and it.get("opt_file_id") not in hidden_file_ids
        ]
    print(f"Pushing {len(items_out)} item(s), {len(subs_out)} sub(s), {len(drive_quotas)} drive(s)...")
    resp = http_json(
        f"{API_BASE}/api/sync/catalog", method="POST",
        headers={"X-Sync-Secret": SYNC_SECRET},
        body={
            "items": items_out, "subtitles": subs_out, "drive_quotas": drive_quotas,
            "albums_data": albums_data, "prune": True, "replace_subtitles": False,
        },
        timeout=60,
    )
    print("Sync result:", json.dumps(resp))

if __name__ == "__main__":
    main()
