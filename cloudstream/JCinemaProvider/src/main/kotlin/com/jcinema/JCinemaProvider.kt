package com.jcinema

import android.media.MediaCodecList
import android.os.Build
import com.fasterxml.jackson.annotation.JsonProperty
import com.fasterxml.jackson.module.kotlin.jacksonObjectMapper
import com.lagradost.cloudstream3.*
import com.lagradost.cloudstream3.utils.*

data class JCSubtitle(
    @JsonProperty("id") val id: String = "",
    @JsonProperty("lang") val lang: String = "en",
    @JsonProperty("label") val label: String = "English",
)

data class JCItem(
    @JsonProperty("id") val id: String = "",
    @JsonProperty("media_type") val mediaType: String = "movie",
    @JsonProperty("title") val title: String = "",
    @JsonProperty("show_name") val showName: String = "",
    @JsonProperty("season") val season: Int = 0,
    @JsonProperty("episode") val episode: Int = 0,
    @JsonProperty("year") val year: Int = 0,
    @JsonProperty("file_path") val filePath: String = "",
    @JsonProperty("gdrive_file_id") val gdriveFileId: String = "",
    @JsonProperty("opt_file_id") val optFileId: String = "",
    @JsonProperty("uhd_h264_file_id") val uhdH264FileId: String = "",
    @JsonProperty("uhd_h264_size") val uhdH264Size: Long = 0L,
    @JsonProperty("uhd_hevc_file_id") val uhdHevcFileId: String = "",
    @JsonProperty("uhd_hevc_size") val uhdHevcSize: Long = 0L,
    @JsonProperty("poster") val poster: String = "",
    @JsonProperty("backdrop") val backdrop: String = "",
    @JsonProperty("overview") val overview: String = "",
    @JsonProperty("rating") val rating: Double = 0.0,
    @JsonProperty("genres") val genres: String = "[]",
    @JsonProperty("subtitles") val subtitles: List<JCSubtitle> = emptyList(),
)

data class JCCatalogResponse(
    @JsonProperty("items") val items: List<JCItem> = emptyList(),
)

class JCinemaProvider : MainAPI() {
    override var mainUrl = "https://hub.rojgardirect.com"

    companion object {
        @Volatile private var cachedAuthHeader: String = ""
        @Volatile private var cachedAuthExpMs: Long = 0L
        @Volatile private var directUnavailableUntilMs: Long = 0L
        @Volatile private var cachedCatalog: List<JCItem> = emptyList()
        @Volatile private var cachedCatalogAtMs: Long = 0L
        private const val CATALOG_TTL_MS = 60_000L
        private const val MIN_TOKEN_REMAINING_MS = 900_000L // Require >= 15 min remaining
        private val mapper = jacksonObjectMapper()
    }

    private suspend fun getReadonlyAuthHeader(sampleItemId: String, baseHeaders: Map<String, String>): String {
        val now = System.currentTimeMillis()
        if (cachedAuthHeader.isNotBlank() && cachedAuthExpMs > now + MIN_TOKEN_REMAINING_MS) {
            return cachedAuthHeader
        }
        if (directUnavailableUntilMs > now) {
            return ""
        }
        return runCatching {
            val respText = app.get(
                "$mainUrl/api/stream-session/$sampleItemId?variant=opt",
                headers = baseHeaders,
                timeout = 4
            ).text
            val node = mapper.readTree(respText)
            if (node.path("mode").asText("") == "direct") {
                val auth = node.path("headers").path("Authorization").asText("")
                val exp = node.path("expires_at").asLong(0L)
                if (auth.startsWith("Bearer ") && exp > now + 300_000L) {
                    cachedAuthHeader = auth
                    cachedAuthExpMs = exp
                    directUnavailableUntilMs = 0L
                    return@runCatching auth
                }
            }
            directUnavailableUntilMs = now + 180_000L
            ""
        }.getOrElse {
            directUnavailableUntilMs = now + 60_000L
            ""
        }
    }
    override var name = "J Cinema"
    override val hasMainPage = true
    override var lang = "en"
    override val supportedTypes = setOf(TvType.Movie, TvType.TvSeries, TvType.Anime, TvType.Cartoon, TvType.NSFW)
    override val mainPage = mainPageOf(
        "all" to "J Cinema",
    )

    private fun isHardwareCodecName(codecName: String): Boolean {
        val n = codecName.lowercase()
        return !n.startsWith("omx.google.") &&
            !n.startsWith("c2.android.") &&
            !n.startsWith("c2.google.") &&
            !n.startsWith("omx.ffmpeg.") &&
            !n.contains(".sw.") &&
            !n.contains("_sw") &&
            !n.contains("-sw") &&
            !n.contains(".software")
    }

    private fun isKnownWeakTv(): Boolean {
        val sig = "${Build.HARDWARE} ${Build.BOARD} ${Build.MODEL} ${Build.DEVICE}"
        return Regex("""RTD2841|TCL.*32S|AFTM|AFTT""", RegexOption.IGNORE_CASE).containsMatchIn(sig)
    }

    private fun deviceSupportsHardwareCodec(mime: String, require4k: Boolean): Boolean = runCatching {
        val list = MediaCodecList(MediaCodecList.REGULAR_CODECS)
        list.codecInfos.any { info ->
            if (info.isEncoder) return@any false
            if (!isHardwareCodecName(info.name)) return@any false
            if (info.supportedTypes.none { it.equals(mime, ignoreCase = true) }) return@any false
            if (!require4k) return@any true
            val caps = info.getCapabilitiesForType(mime)?.videoCapabilities
            caps?.isSizeSupported(3840, 2160) == true
        }
    }.getOrDefault(false)

    private fun preferHevc4k(): Boolean {
        // Older Android 9 and below TVs (e.g. TCL 32S6500S / RTD2841) run H.264 more reliably unless Android 10+ HW 4K HEVC is confirmed
        if (Build.VERSION.SDK_INT < 29 || isKnownWeakTv()) return false
        return deviceSupportsHardwareCodec("video/hevc", require4k = true)
    }

    private fun parseGenres(raw: String?): List<String> {
        if (raw.isNullOrBlank()) return emptyList()
        val trimmed = raw.trim()
        if (trimmed.startsWith("[")) {
            return AppUtils.tryParseJson<List<String>>(trimmed)?.filter { it.isNotBlank() } ?: emptyList()
        }
        return trimmed.split(",").map { it.trim() }.filter { it.isNotBlank() }
    }

    private suspend fun fetchCatalog(forceFresh: Boolean = false): List<JCItem> {
        val now = System.currentTimeMillis()
        if (!forceFresh && cachedCatalog.isNotEmpty() && (now - cachedCatalogAtMs) < CATALOG_TTL_MS) {
            return cachedCatalog
        }
        val fetched = runCatching {
            val text = app.get(
                "$mainUrl/api/catalog?t=$now",
                headers = mapOf("Cache-Control" to "no-cache, no-store"),
                timeout = 12
            ).text
            AppUtils.tryParseJson<JCCatalogResponse>(text)?.items ?: emptyList()
        }.getOrNull()
        if (!fetched.isNullOrEmpty()) {
            cachedCatalog = fetched
            cachedCatalogAtMs = now
            return fetched
        }
        return cachedCatalog
    }

    private fun toMovieCard(m: JCItem): SearchResponse {
        return newMovieSearchResponse(m.title, "$mainUrl/jc/movie/${m.id}", TvType.Movie) {
            this.posterUrl = m.poster.ifBlank { null }
            this.year = if (m.year > 0) m.year else null
        }
    }

    private fun toSeriesCard(showName: String, eps: List<JCItem>): SearchResponse {
        val first = eps.first()
        return newTvSeriesSearchResponse(showName, "$mainUrl/jc/series/${java.net.URLEncoder.encode(showName, "UTF-8")}", TvType.TvSeries) {
            this.posterUrl = first.poster.ifBlank { null }
            this.year = if (first.year > 0) first.year else null
        }
    }

    override suspend fun getMainPage(page: Int, request: MainPageRequest): HomePageResponse {
        if (page > 1) return newHomePageResponse(emptyList(), hasNext = false)
        val items = fetchCatalog(forceFresh = true)
        val movies = items.filter { it.mediaType == "movie" }
            .sortedWith(compareByDescending<JCItem> { it.year }.thenBy { it.title })
        val seriesMap = items.filter { it.mediaType == "episode" }
            .groupBy { it.showName.ifBlank { "Unknown Show" } }
            .entries
            .sortedWith(compareByDescending<Map.Entry<String, List<JCItem>>> { it.value.first().year }.thenBy { it.key })

        val lists = mutableListOf<HomePageList>()
        if (movies.isNotEmpty()) {
            lists.add(HomePageList("Latest Movies", movies.map { toMovieCard(it) }))
        }
        if (seriesMap.isNotEmpty()) {
            lists.add(HomePageList("TV Series", seriesMap.map { (name, eps) -> toSeriesCard(name, eps) }))
        }

        val tagBuckets = linkedMapOf<String, LinkedHashMap<String, SearchResponse>>()
        val priorityTags = listOf("Bollywood", "Hollywood", "Cartoon", "Anime", "Action", "Sci-Fi", "Drama", "Thriller", "Comedy", "NSFW")
        for (m in movies) {
            val card = toMovieCard(m)
            for (g in parseGenres(m.genres)) {
                tagBuckets.getOrPut(g) { linkedMapOf() }.putIfAbsent(card.url, card)
            }
        }
        for ((showName, eps) in seriesMap) {
            val first = eps.first()
            val card = toSeriesCard(showName, eps)
            for (g in parseGenres(first.genres)) {
                tagBuckets.getOrPut(g) { linkedMapOf() }.putIfAbsent(card.url, card)
            }
        }

        val orderedTags = priorityTags.filter { tagBuckets.containsKey(it) } +
            tagBuckets.keys.filter { it !in priorityTags }.sorted()
        for (tag in orderedTags) {
            val cards = tagBuckets[tag]?.values?.toList()
            if (!cards.isNullOrEmpty()) {
                lists.add(HomePageList(tag, cards))
            }
        }

        return newHomePageResponse(lists, hasNext = false)
    }

    override suspend fun search(query: String): List<SearchResponse> {
        val q = query.lowercase().trim()
        if (q.isBlank()) return emptyList()
        val items = fetchCatalog()
        val scored = mutableListOf<Pair<Int, SearchResponse>>()

        items.filter { it.mediaType == "movie" }.forEach { m ->
            val t = m.title.lowercase()
            val score = when {
                t == q -> 0
                t.startsWith(q) -> 1
                t.contains(q) -> 2
                m.year.toString() == q -> 3
                m.genres.lowercase().contains(q) -> 4
                else -> 99
            }
            if (score < 99) scored.add(score to toMovieCard(m))
        }

        items.filter { it.mediaType == "episode" }
            .groupBy { it.showName.ifBlank { "Unknown Show" } }
            .forEach { (showName, eps) ->
                val s = showName.lowercase()
                val score = when {
                    s == q -> 0
                    s.startsWith(q) -> 1
                    s.contains(q) -> 2
                    eps.first().genres.lowercase().contains(q) -> 4
                    else -> 99
                }
                if (score < 99) scored.add(score to toSeriesCard(showName, eps))
            }

        return scored.sortedWith(compareBy({ it.first }, { it.second.name })).map { it.second }
    }

    override suspend fun load(url: String): LoadResponse? {
        val items = fetchCatalog()
        if (url.contains("/jc/movie/")) {
            val id = url.substringAfter("/jc/movie/")
            val m = items.find { it.id == id } ?: return null
            val tagList = parseGenres(m.genres)
            return newMovieLoadResponse(m.title, url, TvType.Movie, "$mainUrl/jc/id/${m.id}") {
                this.posterUrl = m.poster.ifBlank { null }
                this.backgroundPosterUrl = m.backdrop.ifBlank { m.poster.ifBlank { null } }
                this.plot = m.overview.ifBlank { null }
                this.year = if (m.year > 0) m.year else null
                if (tagList.isNotEmpty()) this.tags = tagList
            }
        }
        if (url.contains("/jc/series/")) {
            val showName = java.net.URLDecoder.decode(url.substringAfter("/jc/series/"), "UTF-8")
            val eps = items.filter { it.mediaType == "episode" && it.showName == showName }
                .sortedWith(compareBy({ it.season }, { it.episode }))
            if (eps.isEmpty()) return null
            val first = eps.first()
            val tagList = parseGenres(first.genres)
            val csEps = eps.map { ep ->
                newEpisode("$mainUrl/jc/id/${ep.id}") {
                    this.name = ep.title
                    this.season = if (ep.season > 0) ep.season else 1
                    this.episode = if (ep.episode > 0) ep.episode else 1
                    this.posterUrl = ep.backdrop.ifBlank { ep.poster.ifBlank { null } }
                    this.description = ep.overview.ifBlank { null }
                }
            }
            return newTvSeriesLoadResponse(showName, url, TvType.TvSeries, csEps) {
                this.posterUrl = first.poster.ifBlank { null }
                this.backgroundPosterUrl = first.backdrop.ifBlank { first.poster.ifBlank { null } }
                this.plot = first.overview.ifBlank { null }
                this.year = if (first.year > 0) first.year else null
                if (tagList.isNotEmpty()) this.tags = tagList
            }
        }
        return null
    }

    override suspend fun loadLinks(
        data: String,
        isCasting: Boolean,
        subtitleCallback: (SubtitleFile) -> Unit,
        callback: (ExtractorLink) -> Unit
    ): Boolean {
        val cleanData = java.net.URLDecoder.decode(data.trim().trim('"'), "UTF-8")
            .substringBefore("?")
            .substringBefore("#")
            .substringAfterLast("/")
            .trim()
        var items = fetchCatalog()
        var item = items.find { it.id == data || it.id == cleanData }
            ?: items.find { data.contains(it.id) }
        if (item == null) {
            items = fetchCatalog(forceFresh = true)
            item = items.find { it.id == data || it.id == cleanData }
                ?: items.find { data.contains(it.id) }
        }
        if (item == null) return false

        item.subtitles.forEach { sub ->
            subtitleCallback.invoke(
                newSubtitleFile(sub.label.ifBlank { sub.lang }, "$mainUrl/sub/${sub.id}")
            )
        }

        val fp = item.filePath
        val fpClean = fp.replace(Regex("""4khdhub""", RegexOption.IGNORE_CASE), "")
        val has4kHevc = item.uhdHevcFileId.isNotBlank()
        val has4kH264 = item.uhdH264FileId.isNotBlank()
        val is4kSource = Regex("""\b(2160p|4k|uhd)\b""", RegexOption.IGNORE_CASE).containsMatchIn(fpClean) || has4kHevc || has4kH264
        val heapMb = (Runtime.getRuntime().maxMemory() / (1024L * 1024L)).coerceAtLeast(64L)
        val defaultHdrs = mapOf("Accept" to "*/*", "User-Agent" to "CloudStream-ExoPlayer/3.0 (SDK-${Build.VERSION.SDK_INT}; Heap-${heapMb}MB)")

        val roAuth = getReadonlyAuthHeader(item.id, defaultHdrs)
        val hasDirect = roAuth.isNotBlank()

        suspend fun emitStream(label: String, fileId: String, variant: String, quality: Int, direct: Boolean) {
            val sUrl = if (direct && fileId.isNotBlank()) {
                "https://content.googleapis.com/drive/v3/files/$fileId?alt=media&supportsAllDrives=true"
            } else {
                "$mainUrl/stream/${item.id}?variant=$variant&fullrange=1"
            }
            val sHdrs = if (direct && fileId.isNotBlank()) {
                defaultHdrs.toMutableMap().apply { put("Authorization", roAuth) }
            } else {
                defaultHdrs
            }
            callback.invoke(
                newExtractorLink(
                    source = this.name,
                    name = label,
                    url = sUrl,
                    type = ExtractorLinkType.VIDEO
                ) {
                    this.quality = quality
                    this.referer = if (direct) "" else mainUrl
                    this.headers = sHdrs
                }
            )
        }

        val useHevc4k = preferHevc4k()
        var emitted = false
        val primary4kSpec: Triple<String, String, String>? = when {
            has4kHevc && useHevc4k -> Triple("J Cinema • 4K HEVC", item.uhdHevcFileId, "4k_hevc")
            has4kH264 -> Triple("J Cinema • 4K H.264", item.uhdH264FileId, "4k_h264")
            is4kSource && useHevc4k && item.gdriveFileId.isNotBlank() -> Triple("J Cinema • 4K Original", item.gdriveFileId, "original")
            else -> null
        }

        // 1) Primary fast-start Direct Google Edge links (~1s play-to-frame)
        if (primary4kSpec != null) {
            val (lbl, fid, vr) = primary4kSpec
            emitStream(lbl, fid, vr, Qualities.P2160.value, direct = hasDirect)
            emitted = true
        }

        if (item.optFileId.isNotBlank()) {
            emitStream("J Cinema • Full HD", item.optFileId, "opt", Qualities.P1080.value, direct = hasDirect)
            emitted = true
        } else if (item.gdriveFileId.isNotBlank() && !emitted) {
            emitStream(
                "J Cinema • Original",
                item.gdriveFileId,
                "original",
                if (is4kSource) Qualities.P2160.value else Qualities.P1080.value,
                direct = hasDirect
            )
            emitted = true
        }

        // 2) Non-expiring Cloudflare Edge proxy backups (auto-refreshes OAuth so >55-min movies NEVER die with HTTP 401!)
        if (hasDirect) {
            if (primary4kSpec != null) {
                val (lbl, fid, vr) = primary4kSpec
                emitStream("$lbl (Edge)", fid, vr, Qualities.P2160.value, direct = false)
            }
            if (item.optFileId.isNotBlank()) {
                emitStream("J Cinema • Full HD (Edge)", item.optFileId, "opt", Qualities.P1080.value, direct = false)
            } else if (item.gdriveFileId.isNotBlank() && primary4kSpec == null) {
                emitStream(
                    "J Cinema • Original (Edge)",
                    item.gdriveFileId,
                    "original",
                    if (is4kSource) Qualities.P2160.value else Qualities.P1080.value,
                    direct = false
                )
            }
        }
        return emitted
    }
}
