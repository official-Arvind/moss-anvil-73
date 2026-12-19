package com.jcinema

import com.fasterxml.jackson.annotation.JsonProperty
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
    override var name = "J Cinema"
    override val hasMainPage = true
    override var lang = "en"
    override val supportedTypes = setOf(TvType.Movie, TvType.TvSeries, TvType.Anime, TvType.Cartoon, TvType.NSFW)
    override val mainPage = mainPageOf(
        "all" to "J Cinema",
    )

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

        // Dynamic rows for EVERY tag/genre present in the catalog (Bollywood, Hollywood, Anime, Cartoon, Action, Sci-Fi, NSFW, etc.)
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
        val isAv1 = fp.contains(".av1.", ignoreCase = true) || fp.contains("av1-", ignoreCase = true) || fp.contains(" av1 ", ignoreCase = true)
        val is4k = fp.contains("2160", ignoreCase = true) || fp.contains("4k", ignoreCase = true) || fp.contains("uhd", ignoreCase = true)
        val hdrs = mapOf("Accept" to "*/*", "User-Agent" to "CloudStream-ExoPlayer/3.0")

        // If original is AV1 (unsupported on older Android TV hardware) and a TV-compatible H.264 opt exists, prefer H.264 first.
        // Otherwise ALWAYS emit Original / 4K Master FIRST with highest quality so CloudStream plays 4K / best quality by default.
        if (isAv1 && item.optFileId.isNotBlank()) {
            callback.invoke(
                newExtractorLink(
                    source = this.name,
                    name = "J Cinema • 1080p H.264 (TV Compatible)",
                    url = "$mainUrl/stream/${item.id}?variant=opt&fullrange=1",
                    type = ExtractorLinkType.VIDEO
                ) {
                    this.quality = Qualities.P1080.value
                    this.referer = mainUrl
                    this.headers = hdrs
                }
            )
            if (item.gdriveFileId.isNotBlank()) {
                callback.invoke(
                    newExtractorLink(
                        source = this.name,
                        name = "J Cinema • Original AV1 Source",
                        url = "$mainUrl/stream/${item.id}?variant=original&fullrange=1",
                        type = ExtractorLinkType.VIDEO
                    ) {
                        this.quality = Qualities.P720.value
                        this.referer = mainUrl
                        this.headers = hdrs
                    }
                )
            }
        } else {
            if (item.gdriveFileId.isNotBlank()) {
                callback.invoke(
                    newExtractorLink(
                        source = this.name,
                        name = if (is4k) "J Cinema • 4K Original Master" else "J Cinema • Original Master",
                        url = "$mainUrl/stream/${item.id}?variant=original&fullrange=1",
                        type = ExtractorLinkType.VIDEO
                    ) {
                        this.quality = if (is4k) Qualities.P2160.value else Qualities.P1080.value
                        this.referer = mainUrl
                        this.headers = hdrs
                    }
                )
            }
            if (item.optFileId.isNotBlank()) {
                callback.invoke(
                    newExtractorLink(
                        source = this.name,
                        name = "J Cinema • 1080p Fast Fallback",
                        url = "$mainUrl/stream/${item.id}?variant=opt&fullrange=1",
                        type = ExtractorLinkType.VIDEO
                    ) {
                        this.quality = if (is4k) Qualities.P1080.value else Qualities.P720.value
                        this.referer = mainUrl
                        this.headers = hdrs
                    }
                )
            }
        }
        return item.optFileId.isNotBlank() || item.gdriveFileId.isNotBlank()
    }
}
