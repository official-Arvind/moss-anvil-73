// J CINEMA — Stremio Addon Protocol v3 Engine (v6.1.0)
// Supports both public (/stremio/*) and token-scoped (/stremio/:token/*) installs.
// Rich category catalogs, genre filters, search, pagination, Metahub logos, codec/HDR tags & subtitles.

const STREMIO_CORS = {
  "Content-Type": "application/json; charset=utf-8",
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "*",
  "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
};

const STREMIO_GENRES = [
  "Marvel",
  "DC",
  "Star Wars",
  "Anime",
  "Wizarding World",
  "Fast & Furious",
  "John Wick",
  "Hollywood",
  "Bollywood",
  "South Indian",
  "Cartoon",
  "K-Drama",
  "Action",
  "Adventure",
  "Sci-Fi",
  "Comedy",
  "Drama",
  "Thriller",
  "Crime",
  "Horror",
  "Romance",
  "Animation",
  "Web Series",
  "Documentary",
];

const SMART_TAG_RULES = [
  ["Marvel", /\b(marvel|avengers|iron man|spider[- ]?man|thor|captain america|loki|deadpool|wolverine|guardians of the galaxy|doctor strange|black panther|ant[- ]?man|shang[- ]?chi|eternals|hulk|venom|daredevil|punisher|moon knight|wandavision|visionquest|hawkeye|ms\.?\s*marvel|she[- ]?hulk|agatha|x[- ]?men|fantastic four|thunderbolts|blade|echo|secret invasion|falcon|winter soldier)\b/i],
  ["DC", /\b(dc\b|batman|dark knight|joker|superman|man of steel|wonder woman|aquaman|the flash|flash\b|shazam|justice league|suicide squad|peacemaker|the penguin|penguin\b|green lantern|gotham|harley quinn|blue beetle|black adam|supergirl|smallville|arrow\b)\b/i],
  ["Star Wars", /\b(star wars|mandalorian|andor|ahsoka|obi[- ]?wan|boba fett|clone wars|acolyte|bad batch|rogue one)\b/i],
  ["Anime", /\b(anime|naruto|one piece|attack on titan|demon slayer|kimetsu|jujutsu kaisen|solo leveling|dragon ball|death note|bleach|chainsaw man|hunter x hunter|my hero academia|shin[- ]?chan|doraemon|spy x family|vinland saga|blue lock|frieren|dandadan|kaiju no)/i],
  ["Wizarding World", /\b(harry potter|fantastic beasts|hogwarts|dumbledore)\b/i],
  ["Fast & Furious", /\b(fast\s*&\s*furious|fast and furious|fast x|hobbs\s*&\s*shaw|tokyo drift|f9\b)\b/i],
  ["John Wick", /\b(john wick|ballerina)\b/i],
];

function inferSmartTags(title) {
  const hay = `${title || ""}`;
  const out = [];
  for (const [tag, rx] of SMART_TAG_RULES) {
    if (rx.test(hay)) out.push(tag);
  }
  return out;
}

function itemAllTags(genresRaw, title = "", filePath = "") {
  const base = parseGenres(genresRaw).filter((g) => !/^(nsfw|18\+|adult)$/i.test(String(g).trim()));
  const seen = new Set(base.map((x) => String(x).toLowerCase()));
  for (const t of inferSmartTags(title, filePath)) {
    if (!seen.has(t.toLowerCase())) {
      base.push(t);
      seen.add(t.toLowerCase());
    }
  }
  return base;
}

function detectResolutionLabel(filePath = "") {
  const clean = String(filePath || "").replace(/4khdhub/gi, "");
  if (/(?<![a-z0-9])(2160p?|4k)(?![a-z0-9])/i.test(clean)) return "4K UHD";
  if (/1080p/i.test(clean)) return "1080p";
  if (/(?<![a-z0-9])uhd(?![a-z0-9])/i.test(clean)) return "4K UHD";
  if (/720p/i.test(clean)) return "720p";
  if (/480p/i.test(clean)) return "480p";
  if (/360p/i.test(clean)) return "360p";
  return "Original";
}

function isUhdItem(item) {
  return detectResolutionLabel(item?.file_path || "") === "4K UHD" || !!item?.uhd_h264_file_id || !!item?.uhd_hevc_file_id;
}

function sJson(obj, status = 200) {
  return new Response(JSON.stringify(obj), { status, headers: STREMIO_CORS });
}

function fmtSize(bytes) {
  const b = Number(bytes || 0);
  if (b <= 0) return "";
  if (b >= 1e9) return (b / 1e9).toFixed(2) + " GB";
  return (b / 1e6).toFixed(0) + " MB";
}

function showSlug(name) {
  return "jc_show_" + (name || "show").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "");
}

function parseGenres(g) {
  if (!g) return [];
  if (Array.isArray(g)) return g;
  try {
    const p = JSON.parse(g);
    if (Array.isArray(p)) return p;
  } catch {}
  return String(g).split(",").map((s) => s.trim()).filter(Boolean);
}

function parseQualityBadges(filePath = "") {
  const p = String(filePath || "");
  const badges = [];
  const resLbl = detectResolutionLabel(p);
  if (resLbl !== "Original") badges.push(resLbl);

  if (/\b(dv|dovi|dolby\.?vision)\b/i.test(p)) badges.push("DV");
  if (/hdr10\+/i.test(p)) badges.push("HDR10+");
  else if (/\bhdr\b/i.test(p)) badges.push("HDR");

  if (/atmos/i.test(p)) badges.push("Atmos");
  else if (/ddp\.?5\.1|eac3|5\.1/i.test(p)) badges.push("5.1");

  if (/hevc|h\.?265|x265/i.test(p)) badges.push("HEVC");
  else if (/av1/i.test(p)) badges.push("AV1");

  if (/dual/i.test(p)) badges.push("Dual Audio");
  else if (/hindi/i.test(p)) badges.push("Hindi");

  return badges;
}

function matchesStremioFilter(genres, catId, genreFilter, item = null) {
  const low = genres.map((g) => String(g).toLowerCase());
  const normCat = String(catId || "").replace(/^jcinema-series-/, "jcinema-");
  if (normCat === "jcinema-4k" && !(item && isUhdItem(item))) return false;
  if (normCat === "jcinema-marvel" && !low.includes("marvel")) return false;
  if (normCat === "jcinema-dc" && !low.includes("dc")) return false;
  if (normCat === "jcinema-star-wars" && !low.includes("star wars")) return false;
  if (normCat === "jcinema-wizarding" && !low.includes("wizarding world")) return false;
  if (normCat === "jcinema-kdrama" && !low.includes("k-drama")) return false;
  if (normCat === "jcinema-south" && !low.includes("south indian")) return false;
  if (normCat === "jcinema-nsfw" && !low.includes("nsfw") && !low.includes("18+") && !low.includes("adult")) return false;
  if (normCat === "jcinema-hollywood" && !low.includes("hollywood")) return false;
  if (normCat === "jcinema-bollywood" && !low.includes("bollywood") && !low.includes("south indian")) return false;
  if (normCat === "jcinema-cartoon" && !low.includes("cartoon") && !low.includes("animation")) return false;
  if (normCat === "jcinema-anime" && !low.includes("anime")) return false;
  if (genreFilter) {
    const gf = genreFilter.toLowerCase().trim();
    if (!low.some((g) => g === gf || g.includes(gf))) return false;
  }
  return true;
}

let _MEM_STREMIO_CAT = null;

function safeDecode(s) {
  try {
    return decodeURIComponent(String(s || "").replace(/\+/g, " "));
  } catch {
    return String(s || "").replace(/\+/g, " ");
  }
}

function proxyNsfwArt(raw) {
  const u = String(raw || "").trim();
  if (!u) return "";
  try {
    const parsed = new URL(u);
    if (parsed.protocol === "https:" && /(?:^|\.)eporner\.com$/i.test(parsed.hostname)) {
      return `https://hub.rojgardirect.com/api/img-proxy?u=${encodeURIComponent(u)}`;
    }
  } catch {}
  return u;
}

function norm(r) {
  const isOpt = Number(r.optimized || 0) === 1 && Boolean(r.stream_file_id) && r.stream_file_id !== r.raw_file_id && r.stream_file_id !== r.uhd_h264_file_id && r.stream_file_id !== r.uhd_hevc_file_id;
  return {
    ...r,
    poster: proxyNsfwArt(r.poster_url || ""),
    backdrop: proxyNsfwArt(r.backdrop_url || ""),
    opt_file_id: isOpt ? (r.stream_file_id || "") : "",
    gdrive_file_id: r.raw_file_id || r.stream_file_id || "",
    opt_size: isOpt ? Number(r.stream_size || 0) : 0,
    size_bytes: Number(r.raw_size || r.stream_size || 0),
    file_path: r.raw_path || "",
  };
}

function normalizeSubLang(lang) {
  const l = String(lang || "eng").toLowerCase().trim();
  const map = {
    en: "eng", eng: "eng", english: "eng",
    hi: "hin", hin: "hin", hindi: "hin",
    ja: "jpn", jpn: "jpn", japanese: "jpn",
    ko: "kor", kor: "kor", korean: "kor",
    ta: "tam", tam: "tam", tamil: "tam",
    te: "tel", tel: "tel", telugu: "tel",
    ml: "mal", mal: "mal", malayalam: "mal",
    kn: "kan", kan: "kan", kannada: "kan",
    bn: "ben", ben: "ben", bengali: "ben",
    es: "spa", spa: "spa",
    fr: "fre", fre: "fre", fra: "fre",
    de: "ger", ger: "ger", deu: "ger",
    zh: "zho", zho: "zho", chi: "zho",
  };
  return map[l] || (l.length === 3 ? l : "eng");
}

async function getStremioCatalogItems(env) {
  if (_MEM_STREMIO_CAT && _MEM_STREMIO_CAT.exp > Date.now()) {
    return _MEM_STREMIO_CAT.items;
  }
  const { results: rawItems } = await env.DB.prepare(
    "SELECT * FROM media_items WHERE COALESCE(hidden, 0) = 0 ORDER BY CASE WHEN media_type = 'movie' THEN 0 ELSE 1 END, year DESC, show_name ASC, season ASC, episode ASC, title ASC"
  ).all();
  const ZERO_TOLERANCE_RE = /\b(csam|cp\s*(?:vid\w*|link\w*|pack|mega|folder|porn|sex|nude)|child\s*(?:porn|sex|abuse|exploit\w*|nude|erotic\w*)|kiddie\s*porn|pedophil\w*|paedophil\w*|under\s*age\s*(?:sex|nude|porn|girl|boy|vid\w*)?|minor\s*(?:sex|nude|porn|explicit|girl|boy)|pre[\s-]*teen\s*(?:sex|nude|porn|girl|boy|vid\w*)?|loli(?:con)?|shota(?:con)?|toddlercon|jailbait|grooming|sextortion|revenge\s*porn|non[\s-]*consensual|ncii|hidden\s*cam(?:era)?|spy\s*cam|upskirt|downblouse|creepshot|voyeur\s*cam|deepfake\s*(?:porn|nude|sex)|nudify|rape|raped|raping|gang\s*rape|sexual\s*assault|forced\s*sex|drugged\s*(?:sex|girl|woman|sleep)|unconscious\s*sex|snuff\s*(?:film|video)|beheading|gore\s*video|bestiality|zoophil\w*|necrophil\w*)\b/i;
  const isNsfw = (r) => {
    const fp = String(r.raw_path || r.file_path || "").toLowerCase().replace(/\\/g, "/");
    if (fp.startsWith("nsfw/") || fp.includes("/nsfw/") || fp.startsWith("18+/") || fp.startsWith("adult/")) return true;
    if (ZERO_TOLERANCE_RE.test(`${fp} ${r.title || ""} ${r.overview || ""}`)) return true;
    try {
      const arr = JSON.parse(String(r.genres || "[]"));
      if (Array.isArray(arr) && arr.some((g) => ["nsfw", "18+", "adult"].includes(String(g).trim().toLowerCase()))) return true;
    } catch {
      const parts = String(r.genres || "").toLowerCase().split(",").map((s) => s.trim());
      if (parts.some((g) => ["nsfw", "18+", "adult"].includes(g))) return true;
    }
    return false;
  };
  const items = (rawItems || []).filter((r) => !isNsfw(r)).map(norm);
  _MEM_STREMIO_CAT = { items, exp: Date.now() + 30_000 };
  return items;
}

export function invalidateStremioCache() {
  _MEM_STREMIO_CAT = null;
}

export async function handleStremio(request, env, url, subPath, token) {
  const origin = url.origin;
  const tokQ = token ? `?token=${encodeURIComponent(token)}` : "";

  const reqRow = await env.DB.prepare("SELECT value FROM meta_stats WHERE key='require_stream_token'").first();
  const tokRow = await env.DB.prepare("SELECT value FROM meta_stats WHERE key='stream_token'").first();
  const requireTok = (reqRow?.value || "0") === "1";
  const validTok = tokRow?.value || "";
  if (requireTok && (!token || token !== validTok)) {
    return sJson({ error: "Unauthorized Stremio token. Copy your private install URL from J Cinema Admin." }, 401);
  }

  const allCatalogItems = await getStremioCatalogItems(env);

  // 1. manifest.json
  if (subPath === "/manifest.json" || subPath === "/") {
    const dynTagSet = new Set(STREMIO_GENRES.map((g) => g.toLowerCase()));
    const dynGenres = [...STREMIO_GENRES];
    for (const it of allCatalogItems) {
      for (const t of itemAllTags(it.genres, it.show_name || it.title, it.file_path)) {
        const tl = String(t || "").trim().toLowerCase();
        if (!tl || tl === "nsfw" || tl === "18+" || tl === "adult" || tl === "web series" || tl === "series") continue;
        if (!dynTagSet.has(tl)) {
          dynTagSet.add(tl);
          dynGenres.push(String(t).trim());
        }
      }
    }
    return sJson({
      id: "com.rojgardirect.jcinema",
      version: "6.4.1",
      name: "J Cinema",
      description: "4K UHD & 1080p Cloud Cinema — Marvel, DC, Star Wars, South Cinema, Anime, Hollywood, Bollywood & Series. Legal/DMCA: hub.rojgardirect.com/dmca · dmca@rojgardirect.com",
      logo: `${origin}/logo.svg`,
      background: `${origin}/logo.svg`,
      resources: ["catalog", "meta", "stream"],
      types: ["movie", "series"],
      idPrefixes: ["jc_", "tt"],
      catalogs: [
        {
          type: "movie",
          id: "jcinema-movies",
          name: "J Cinema Movies",
          extra: [
            { name: "genre", isRequired: false, options: dynGenres },
            { name: "search", isRequired: false },
            { name: "skip", isRequired: false },
          ],
        },
        {
          type: "series",
          id: "jcinema-series",
          name: "J Cinema Series",
          extra: [
            { name: "genre", isRequired: false, options: dynGenres },
            { name: "search", isRequired: false },
            { name: "skip", isRequired: false },
          ],
        },
        {
          type: "movie",
          id: "jcinema-hollywood",
          name: "J Cinema • Hollywood",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-bollywood",
          name: "J Cinema • Bollywood & Indian",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-cartoon",
          name: "J Cinema • Cartoon & Animation",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-4k",
          name: "J Cinema • 4K Ultra HD",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-marvel",
          name: "J Cinema • Marvel",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-dc",
          name: "J Cinema • DC",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-south",
          name: "J Cinema • South Indian",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-kdrama",
          name: "J Cinema • K-Drama",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-wizarding",
          name: "J Cinema • Wizarding World",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "movie",
          id: "jcinema-anime",
          name: "J Cinema • Anime",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "series",
          id: "jcinema-series-marvel",
          name: "J Cinema Series • Marvel",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "series",
          id: "jcinema-series-star-wars",
          name: "J Cinema Series • Star Wars",
          extra: [{ name: "skip", isRequired: false }],
        },
        {
          type: "series",
          id: "jcinema-series-kdrama",
          name: "J Cinema Series • K-Drama",
          extra: [{ name: "skip", isRequired: false }],
        },
      ],
      behaviorHints: {
        adult: false,
        p2p: false,
        configurable: false,
      },
    });
  }

  const items = allCatalogItems;

  // 2. catalog/:type/:id(.json | /extra.json)
  const catMatch = subPath.match(/^\/catalog\/(movie|series)\/([^/]+?)(?:\/([^/]+))?\.json$/);
  if (catMatch) {
    const [, type, catId, extraStr] = catMatch;
    let search = "";
    let genreFilter = "";
    let skip = 0;
    if (extraStr) {
      for (const pair of extraStr.split("&")) {
        const eq = pair.indexOf("=");
        if (eq < 0) continue;
        const k = safeDecode(pair.slice(0, eq)).trim().toLowerCase();
        const v = safeDecode(pair.slice(eq + 1)).trim();
        if (k === "search") search = v.toLowerCase();
        else if (k === "genre") genreFilter = v;
        else if (k === "skip") skip = Math.max(0, parseInt(v, 10) || 0);
      }
    }

    if (type === "movie") {
      const metas = items
        .filter((x) => x.media_type === "movie")
        .filter((x) => matchesStremioFilter(itemAllTags(x.genres, x.title, x.file_path), catId, genreFilter, x))
        .filter((x) => {
          if (!search) return true;
          const hay = `${x.title || ""} ${x.year || ""} ${itemAllTags(x.genres, x.title, x.file_path).join(" ")} ${x.imdb_id || ""}`.toLowerCase();
          return hay.includes(search);
        })
        .sort((a, b) => (Number(b.year || 0) - Number(a.year || 0)) || String(a.title || "").localeCompare(String(b.title || "")))
        .slice(skip, skip + 500)
        .map((x) => {
          const hasImdb = x.imdb_id && x.imdb_id.startsWith("tt");
          return {
            id: hasImdb ? x.imdb_id : `jc_m_${x.id}`,
            type: "movie",
            name: x.title,
            poster: x.poster || undefined,
            posterShape: "poster",
            background: x.backdrop || x.poster || undefined,
            logo: hasImdb ? `https://images.metahub.space/logo/medium/${x.imdb_id}/img` : undefined,
            description: x.overview || undefined,
            releaseInfo: x.year ? String(x.year) : undefined,
            imdbRating: x.rating ? String(Number(x.rating).toFixed(1)) : undefined,
            genres: itemAllTags(x.genres, x.title, x.file_path),
          };
        });
      return sJson({ metas });
    }

    const showsMap = new Map();
    for (const ep of items.filter((x) => x.media_type === "episode")) {
      const key = ep.show_name || "Unknown Show";
      if (!showsMap.has(key)) {
        showsMap.set(key, {
          name: key,
          imdb_id: ep.imdb_id || "",
          poster: ep.poster || "",
          backdrop: ep.backdrop || "",
          overview: ep.overview || "",
          year: ep.year || 0,
          rating: ep.rating || 0,
          genres: itemAllTags(ep.genres, ep.show_name || ep.title, ep.file_path),
        });
      } else {
        const s = showsMap.get(key);
        if (!s.imdb_id && ep.imdb_id) s.imdb_id = ep.imdb_id;
        if (!s.poster && ep.poster) s.poster = ep.poster;
        if (!s.backdrop && ep.backdrop) s.backdrop = ep.backdrop;
      }
    }
    const metas = [...showsMap.values()]
      .filter((s) => matchesStremioFilter(s.genres, catId, genreFilter))
      .filter((s) => {
        if (!search) return true;
        const hay = `${s.name} ${s.year || ""} ${s.genres.join(" ")} ${s.imdb_id || ""}`.toLowerCase();
        return hay.includes(search);
      })
      .sort((a, b) => (Number(b.year || 0) - Number(a.year || 0)) || a.name.localeCompare(b.name))
      .slice(skip, skip + 500)
      .map((s) => {
        const hasImdb = s.imdb_id && s.imdb_id.startsWith("tt");
        return {
          id: hasImdb ? s.imdb_id : showSlug(s.name),
          type: "series",
          name: s.name,
          poster: s.poster || undefined,
          posterShape: "poster",
          background: s.backdrop || s.poster || undefined,
          logo: hasImdb ? `https://images.metahub.space/logo/medium/${s.imdb_id}/img` : undefined,
          description: s.overview || undefined,
          releaseInfo: s.year ? String(s.year) : undefined,
          imdbRating: s.rating ? String(Number(s.rating).toFixed(1)) : undefined,
          genres: s.genres,
        };
      });
    return sJson({ metas });
  }

  // 3. meta/:type/:id.json
  const metaMatch = subPath.match(/^\/meta\/(movie|series)\/([^/]+)\.json$/);
  if (metaMatch) {
    const [, type, rawId] = metaMatch;
    const id = safeDecode(rawId);

    if (type === "movie") {
      const item = items.find(
        (x) => x.media_type === "movie" && (x.imdb_id === id || `jc_m_${x.id}` === id || x.id === id)
      );
      if (!item) return sJson({ meta: null });
      const hasImdb = item.imdb_id && item.imdb_id.startsWith("tt");
      return sJson({
        meta: {
          id,
          type: "movie",
          name: item.title,
          poster: item.poster || undefined,
          background: item.backdrop || item.poster || undefined,
          logo: hasImdb ? `https://images.metahub.space/logo/medium/${item.imdb_id}/img` : undefined,
          description: item.overview || undefined,
          releaseInfo: item.year ? String(item.year) : undefined,
          runtime: item.duration_sec ? `${Math.round(item.duration_sec / 60)} min` : undefined,
          imdbRating: item.rating ? String(Number(item.rating).toFixed(1)) : undefined,
          genres: parseGenres(item.genres),
        },
      });
    }

    const eps = items
      .filter((x) => x.media_type === "episode" && (x.imdb_id === id || showSlug(x.show_name) === id.toLowerCase()))
      .sort((a, b) => (Number(a.season || 1) - Number(b.season || 1)) || (Number(a.episode || 1) - Number(b.episode || 1)));
    if (!eps.length) return sJson({ meta: null });
    const first = eps[0];
    const hasImdb = first.imdb_id && first.imdb_id.startsWith("tt");
    return sJson({
      meta: {
        id,
        type: "series",
        name: first.show_name,
        poster: first.poster || undefined,
        background: first.backdrop || first.poster || undefined,
        logo: hasImdb ? `https://images.metahub.space/logo/medium/${first.imdb_id}/img` : undefined,
        description: first.overview || undefined,
        releaseInfo: first.year ? String(first.year) : undefined,
        imdbRating: first.rating ? String(Number(first.rating).toFixed(1)) : undefined,
        genres: parseGenres(first.genres),
        videos: eps.map((ep) => ({
          id: ep.imdb_id && ep.imdb_id.startsWith("tt")
            ? `${ep.imdb_id}:${ep.season || 1}:${ep.episode || 1}`
            : `jc_e_${ep.id}`,
          title: String(ep.title || "").replace(/^S\d{1,2}E\d{1,3}\s*[—–-]\s*/i, "") || `Episode ${ep.episode || 1}`,
          season: Number(ep.season || 1),
          episode: Number(ep.episode || 1),
          released: ep.year ? `${ep.year}-01-01T00:00:00.000Z` : undefined,
          thumbnail: ep.backdrop || ep.poster || undefined,
          overview: ep.overview || undefined,
        })),
      },
    });
  }

  // 4. stream/:type/:id.json
  const streamMatch = subPath.match(/^\/stream\/(movie|series)\/([^/]+)\.json$/);
  if (streamMatch) {
    const [, type, rawId] = streamMatch;
    const id = safeDecode(rawId);
    let matched = null;

    if (type === "movie") {
      matched = items.find(
        (x) => x.media_type === "movie" && (x.imdb_id === id || `jc_m_${x.id}` === id || x.id === id)
      );
    } else {
      const epParts = id.split(":");
      if (id.startsWith("jc_e_")) {
        const bare = id.slice(5);
        matched = items.find((x) => x.id === bare);
      } else if (epParts.length >= 3) {
        const imdb = epParts[0];
        const sNum = parseInt(epParts[1], 10);
        const eNum = parseInt(epParts[2], 10);
        matched = items.find(
          (x) =>
            x.media_type === "episode" &&
            (x.imdb_id === imdb || showSlug(x.show_name) === imdb.toLowerCase()) &&
            Number(x.season || 1) === sNum &&
            Number(x.episode || 1) === eNum
        );
      }
    }

    if (!matched) return sJson({ streams: [] });

    const { results: subs } = await env.DB.prepare(
      "SELECT id, lang, label FROM subtitles WHERE media_id = ?"
    ).bind(matched.id).all();
    const stremioSubs = (subs || []).map((s) => ({
      id: s.id,
      lang: normalizeSubLang(s.lang),
      url: `${origin}/sub/${encodeURIComponent(s.id)}${tokQ}`,
    }));

    const streams = [];
    const binge = matched.media_type === "episode" ? `jcinema-${showSlug(matched.show_name)}` : undefined;
    const filename = (matched.file_path || "").split("/").pop() || `${matched.title}.mp4`;
    const fpClean = String(matched.file_path || "").replace(/4khdhub/gi, "");
    const badges = parseQualityBadges(fpClean);
    const badgeLine = badges.length ? badges.join(" • ") : "Original";
    const actualRes = detectResolutionLabel(fpClean);
    const topQuality = actualRes;

    const has4kHevc = !!(matched.uhd_hevc_file_id);
    const has4kH264 = !!(matched.uhd_h264_file_id);
    const is4kSource = actualRes === "4K UHD" || has4kHevc || has4kH264;
    const isAv1Source = /(?:\.|\s|-|_)av1(?:\.|\s|-|_|$)/i.test(fpClean);
    const ua = request.headers.get("User-Agent") || "";
    const olderTv = /Android\s+[5-9]\b|RTD2841|TCL.*32S|AFTM|AFTT|Tizen\s+[2-4]|Web0S\/[1-3]/i.test(ua);
    const addParam = (v) => tokQ ? `${tokQ}&${v}` : `?${v}`;
    const subTag = stremioSubs.length ? ` • ${stremioSubs.length} Sub(s)` : "";

    const make4kStream = (codecKey, codecLabel, bytes, note) => ({
      name: `J Cinema\n4K ${codecLabel}`,
      description: `${matched.title}\n4K Ultra HD • ${codecLabel} MP4 (${note}) • ${fmtSize(bytes)}${subTag}`,
      url: `${origin}/stream/${encodeURIComponent(matched.id)}${addParam(`variant=${codecKey}&fullrange=1`)}`,
      subtitles: stremioSubs,
      behaviorHints: {
        notWebReady: false,
        videoSize: bytes || undefined,
        filename: `${matched.title} (4K ${codecLabel}).mp4`,
        bingeGroup: binge ? `${binge}-4k-${codecKey}` : undefined,
      },
    });

    let stream4kPrimary = null;
    let stream4kAlt = null;
    if (has4kHevc || has4kH264) {
      const hevcStream = has4kHevc
        ? make4kStream("4k_hevc", "HEVC", Number(matched.uhd_hevc_size || matched.size_bytes) || 0, "Modern TV / HDR")
        : null;
      const h264Stream = has4kH264
        ? make4kStream("4k_h264", "H.264", Number(matched.uhd_h264_size || matched.size_bytes) || 0, "Universal Compat")
        : null;
      if (olderTv) {
        stream4kPrimary = h264Stream;
        stream4kAlt = hevcStream;
      } else {
        stream4kPrimary = hevcStream || h264Stream;
        stream4kAlt = hevcStream && h264Stream ? h264Stream : null;
      }
    } else if (is4kSource && matched.gdrive_file_id) {
      const ext = filename.split(".").pop()?.toUpperCase() || "MKV";
      const rawBytes = Number(matched.size_bytes || 0);
      const rawCodec = /hevc|h\.?265|x265/i.test(fpClean) ? "HEVC "
        : (/(?:^|[.\s_-])av1(?:[.\s_-]|$)/i.test(fpClean) ? "AV1 "
        : (/(?:^|[.\s_-])vp9(?:[.\s_-]|$)/i.test(fpClean) ? "VP9 "
        : (/h\.?264|x264|(?:^|[.\s_-])avc(?:[.\s_-]|$)/i.test(fpClean) ? "H.264 " : "")));
      stream4kPrimary = {
        name: `J Cinema\n4K ${rawCodec}Original`,
        description: `${matched.title}\n${badgeLine} (${ext}) • ${fmtSize(rawBytes)}${subTag}`,
        url: `${origin}/stream/${encodeURIComponent(matched.id)}${addParam("variant=original&fullrange=1")}`,
        subtitles: stremioSubs,
        behaviorHints: {
          notWebReady: ext !== "MP4",
          videoSize: rawBytes || undefined,
          filename,
          bingeGroup: binge ? `${binge}-4k` : undefined,
        },
      };
    }

    let stream1080 = null;
    if (matched.opt_file_id) {
      const optBytes = Number(matched.opt_size || matched.size_bytes || 0);
      stream1080 = {
        name: "J Cinema\n1080p",
        description: `${matched.title}\n1080p Full HD • Faststart MP4 • ${fmtSize(optBytes)}${subTag}`,
        url: `${origin}/stream/${encodeURIComponent(matched.id)}${addParam("variant=opt&fullrange=1")}`,
        subtitles: stremioSubs,
        behaviorHints: {
          notWebReady: false,
          videoSize: optBytes || undefined,
          filename: `${matched.title} (1080p).mp4`,
          bingeGroup: binge ? `${binge}-1080p` : undefined,
        },
      };
    } else if (!is4kSource && matched.gdrive_file_id) {
      const ext = filename.split(".").pop()?.toUpperCase() || "MKV";
      const rawBytes = Number(matched.size_bytes || 0);
      stream1080 = {
        name: `J Cinema\n${topQuality}`,
        description: `${matched.title}\n${badgeLine} (${ext}) • ${fmtSize(rawBytes)}${subTag}`,
        url: `${origin}/stream/${encodeURIComponent(matched.id)}${addParam("variant=original&fullrange=1")}`,
        subtitles: stremioSubs,
        behaviorHints: {
          notWebReady: ext !== "MP4",
          videoSize: rawBytes || undefined,
          filename,
          bingeGroup: binge ? `${binge}-orig` : undefined,
        },
      };
    }

    // Prioritize 1080p H.264 first on older TVs (RTD2841 / Android 5-9 cannot smoothly decode 4K H.264 High@L5.1) or un-transcoded AV1; otherwise 4K first -> 1080p -> alternate 4K codec
    const prefer1080First = olderTv || (isAv1Source && !has4kHevc && !has4kH264);
    if (prefer1080First && stream1080) {
      streams.push(stream1080);
      if (stream4kPrimary) streams.push(stream4kPrimary);
      if (stream4kAlt) streams.push(stream4kAlt);
    } else {
      if (stream4kPrimary) streams.push(stream4kPrimary);
      if (stream1080) streams.push(stream1080);
      if (stream4kAlt) streams.push(stream4kAlt);
    }
    return sJson({ streams });
  }

  return sJson({ error: "Not found" }, 404);
}
