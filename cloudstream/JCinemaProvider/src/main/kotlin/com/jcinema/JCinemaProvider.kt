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
        private val mapper = jacksonObjectMapper()
    }

    private suspend fun getReadonlyAuthHeader(sampleItemId: String, baseHeaders: Map<String, String>): String {
        val now = System.currentTimeMillis()
        if (cachedAuthHeader.isNotBlank() && cachedAuthExpMs > now + 300_000L) {
            return cachedAuthHeader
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
                if (auth.startsWith("Bearer ") && exp > now + 60_000L) {
                    cachedAuthHeader = auth
                    cachedAuthExpMs = exp
                    return@runCatching auth
                }
            }
            ""
        }.getOrDefault("")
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
        return !n.startsWith("omx.google.") && !n.startsWith("c2.android.") && !n.contains("sw.")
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
        // Older Android 9 and below TVs (e.g. RTD2841) run H.264 4K more reliably unless 4K HEVC hardware is confirmed on Android 10+
        if (Build.VERSION.SDK_INT < 29) return false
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

    private suspend fun fetchCatalog(): List<JCItem> {
        val ts = System.currentTimeMillis()
        val text = app.get(
            "$mainUrl/api/catalog?t=$ts",
            headers = mapOf("Cache-Control" to "no-cache, no-store"),
        ).text
        return AppUtils.tryParseJson<JCCatalogResponse>(text)?.items ?: emptyList()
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
        val items = fetchCatalog()
        val movies = items.filter { it.mediaType == "movie" }
            .sortedWith(compareByDescending<JCItem> { it.year }.thenBy { it.title })
        val seriesMap = items.filter { it.mediaType == "episode" }
            .groupBy { it.showName.ifBlank { "Unknown Show" } }

        val lists = mutableListOf<HomePageList>()
        if (movies.isNotEmpty()) {
            lists.add(HomePageList("Latest Movies", movies.map { toMovieCard(it) }))
        }
        if (seriesMap.isNotEmpty()) {
            lists.add(HomePageList("TV Series", seriesMap.map { (name, eps) -> toSeriesCard(name, eps) }))
        }

        val tagBuckets = linkedMapOf<String, MutableList<SearchResponse>>()
        val priorityTags = listOf("Bollywood", "Hollywood", "Cartoon", "Anime", "Action", "Sci-Fi", "Drama", "Thriller", "Comedy", "NSFW")
        for (m in movies) {
            for (g in parseGenres(m.genres)) {
                tagBuckets.getOrPut(g) { mutableListOf() }.add(toMovieCard(m))
            }
        }
        for ((showName, eps) in seriesMap) {
            val first = eps.first()
            for (g in parseGenres(first.genres)) {
                tagBuckets.getOrPut(g) { mutableListOf() }.add(toSeriesCard(showName, eps))
            }
        }

        val orderedTags = priorityTags.filter { tagBuckets.containsKey(it) } +
            tagBuckets.keys.filter { it !in priorityTags }.sorted()
        for (tag in orderedTags) {
            val cards = tagBuckets[tag]
            if (!cards.isNullOrEmpty()) {
                lists.add(HomePageList(tag, cards))
            }
        }

        return newHomePageResponse(lists, hasNext = false)
    }

    override suspend fun search(query: String): List<SearchResponse> {
        val q = query.lowercase().trim()
        val items = fetchCatalog()
        val out = mutableListOf<SearchResponse>()

        items.filter { m ->
            m.mediaType == "movie" && (
                m.title.lowercase().contains(q) ||
                m.genres.lowercase().contains(q) ||
                m.year.toString().contains(q)
            )
        }.forEach { out.add(toMovieCard(it)) }

        items.filter { it.mediaType == "episode" }
            .groupBy { it.showName.ifBlank { "Unknown Show" } }
            .filter { (showName, eps) ->
                showName.lowercase().contains(q) || eps.first().genres.lowercase().contains(q)
            }
            .forEach { (showName, eps) -> out.add(toSeriesCard(showName, eps)) }

        return out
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
        val items = fetchCatalog()
        val cleanData = java.net.URLDecoder.decode(data.trim().trim('"'), "UTF-8")
            .substringBefore("?")
            .substringBefore("#")
            .substringAfterLast("/")
            .trim()
        val item = items.find { it.id == data || it.id == cleanData }
            ?: items.find { data.contains(it.id) }
            ?: return false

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

        // Zero-latency direct Google India Edge builder (single token cached in RAM for 40+ min -> ~1s Play-to-Frame!)
        val roAuth = getReadonlyAuthHeader(item.id, defaultHdrs)
        fun directOrProxy(fileId: String, variant: String): Pair<String, Map<String, String>> {
            if (roAuth.isNotBlank() && fileId.isNotBlank()) {
                val directUrl = "https://content.googleapis.com/drive/v3/files/$fileId?alt=media&supportsAllDrives=true"
                val h = defaultHdrs.toMutableMap()
                h["Authorization"] = roAuth
                return directUrl to h
            }
            return "$mainUrl/stream/${item.id}?variant=$variant&fullrange=1" to defaultHdrs
        }

        // Force-allow 4K first on every 4K title (matched to device capability, software-decode friendly via CloudStream Player settings),
        // followed immediately by Best-Quality 1080p so CloudStream auto-falls back to 1080p cleanly if a TV cannot decode 4K.
        val useHevc4k = preferHevc4k()
        var emitted = false

        // 1) Primary 4K (preferred for this device; still force-emits 4K-HEVC on older TVs when 4K-H264 isn't ready yet)
        if (has4kHevc || has4kH264) {
            val pickHevc = useHevc4k && has4kHevc
            // On older TVs (!useHevc4k), ONLY emit 4K if 4K-H264 actually exists — never force 4K-HEVC (prevents decode error & fallback lag!)
            if (pickHevc && has4kHevc) {
                val (sUrl, sHdrs) = directOrProxy(item.uhdHevcFileId, "4k_hevc")
                callback.invoke(
                    newExtractorLink(
                        source = this.name,
                        name = "J Cinema • HEVC",
                        url = sUrl,
                        type = ExtractorLinkType.VIDEO
                    ) {
                        this.quality = Qualities.P2160.value
                        this.referer = mainUrl
                        this.headers = sHdrs
                    }
                )
                emitted = true
            } else if (has4kH264) {
                val (sUrl, sHdrs) = directOrProxy(item.uhdH264FileId, "4k_h264")
                callback.invoke(
                    newExtractorLink(
                        source = this.name,
                        name = "J Cinema • H.264",
                        url = sUrl,
                        type = ExtractorLinkType.VIDEO
                    ) {
                        this.quality = Qualities.P2160.value
                        this.referer = mainUrl
                        this.headers = sHdrs
                    }
                )
                emitted = true
            }
        } else if (is4kSource && useHevc4k && item.gdriveFileId.isNotBlank()) {
            val (sUrlOrig, sHdrsOrig) = directOrProxy(item.gdriveFileId, "original")
            callback.invoke(
                newExtractorLink(
                    source = this.name,
                    name = "J Cinema • Original",
                    url = sUrlOrig,
                    type = ExtractorLinkType.VIDEO
                ) {
                    this.quality = Qualities.P2160.value
                    this.referer = mainUrl
                    this.headers = sHdrsOrig
                }
            )
            emitted = true
        }

        // 2) Instant-play 1080p Full HD (always emitted right behind 4K for seamless zero-error fallback)
        if (item.optFileId.isNotBlank()) {
            val (sUrlOpt, sHdrsOpt) = directOrProxy(item.optFileId, "opt")
            callback.invoke(
                newExtractorLink(
                    source = this.name,
                    name = "J Cinema • Full HD",
                    url = sUrlOpt,
                    type = ExtractorLinkType.VIDEO
                ) {
                    this.quality = Qualities.P1080.value
                    this.referer = mainUrl
                    this.headers = sHdrsOpt
                }
            )
            emitted = true
        } else if (item.gdriveFileId.isNotBlank() && !emitted) {
            val (sUrlFb, sHdrsFb) = directOrProxy(item.gdriveFileId, "original")
            callback.invoke(
                newExtractorLink(
                    source = this.name,
                    name = "J Cinema • Original",
                    url = sUrlFb,
                    type = ExtractorLinkType.VIDEO
                ) {
                    this.quality = if (is4kSource) Qualities.P2160.value else Qualities.P1080.value
                    this.referer = mainUrl
                    this.headers = sHdrsFb
                }
            )
            emitted = true
        }
        return emitted
    }
}
