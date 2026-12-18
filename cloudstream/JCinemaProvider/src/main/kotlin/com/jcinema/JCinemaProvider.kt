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
    override val supportedTypes = setOf(TvType.Movie, TvType.TvSeries)
    override val mainPage = mainPageOf(
        "all" to "J Cinema",
    )

    private suspend fun fetchCatalog(): List<JCItem> {
        val ts = System.currentTimeMillis()
        val text = app.get(
            "$mainUrl/api/catalog?t=$ts",
            headers = mapOf("Cache-Control" to "no-cache, no-store"),
        ).text
        return AppUtils.tryParseJson<JCCatalogResponse>(text)?.items ?: emptyList()
    }

    override suspend fun getMainPage(page: Int, request: MainPageRequest): HomePageResponse {
        val items = fetchCatalog()
        val movieCards = items
            .filter { it.mediaType == "movie" }
            .sortedWith(compareByDescending<JCItem> { it.year }.thenBy { it.title })
            .map { m ->
                newMovieSearchResponse(m.title, "$mainUrl/jc/movie/${m.id}", TvType.Movie) {
                    this.posterUrl = m.poster.ifBlank { null }
                    this.year = if (m.year > 0) m.year else null
                }
            }
        val seriesCards = items
            .filter { it.mediaType == "episode" }
            .groupBy { it.showName.ifBlank { "Unknown Show" } }
            .map { (showName, eps) ->
                val first = eps.first()
                newTvSeriesSearchResponse(showName, "$mainUrl/jc/series/${java.net.URLEncoder.encode(showName, "UTF-8")}", TvType.TvSeries) {
                    this.posterUrl = first.poster.ifBlank { null }
                    this.year = if (first.year > 0) first.year else null
                }
            }

        val lists = mutableListOf<HomePageList>()
        if (movieCards.isNotEmpty()) lists.add(HomePageList("Latest Movies", movieCards))
        if (seriesCards.isNotEmpty()) lists.add(HomePageList("J Cinema TV Series", seriesCards))
        return newHomePageResponse(lists, hasNext = false)
    }

    override suspend fun search(query: String): List<SearchResponse> {
        val q = query.lowercase().trim()
        val items = fetchCatalog()
        val out = mutableListOf<SearchResponse>()

        items.filter { it.mediaType == "movie" && it.title.lowercase().contains(q) }.forEach { m ->
            out.add(newMovieSearchResponse(m.title, "$mainUrl/jc/movie/${m.id}", TvType.Movie) {
                this.posterUrl = m.poster.ifBlank { null }
                this.year = if (m.year > 0) m.year else null
            })
        }

        items.filter { it.mediaType == "episode" && it.showName.lowercase().contains(q) }
            .groupBy { it.showName }
            .forEach { (showName, eps) ->
                val first = eps.first()
                out.add(newTvSeriesSearchResponse(showName, "$mainUrl/jc/series/${java.net.URLEncoder.encode(showName, "UTF-8")}", TvType.TvSeries) {
                    this.posterUrl = first.poster.ifBlank { null }
                    this.year = if (first.year > 0) first.year else null
                })
            }
        return out
    }

    override suspend fun load(url: String): LoadResponse? {
        val items = fetchCatalog()
        if (url.contains("/jc/movie/")) {
            val id = url.substringAfter("/jc/movie/")
            val m = items.find { it.id == id } ?: return null
            return newMovieLoadResponse(m.title, url, TvType.Movie, m.id) {
                this.posterUrl = m.poster.ifBlank { null }
                this.backgroundPosterUrl = m.backdrop.ifBlank { m.poster.ifBlank { null } }
                this.plot = m.overview.ifBlank { null }
                this.year = if (m.year > 0) m.year else null
            }
        }
        if (url.contains("/jc/series/")) {
            val showName = java.net.URLDecoder.decode(url.substringAfter("/jc/series/"), "UTF-8")
            val eps = items.filter { it.mediaType == "episode" && it.showName == showName }
                .sortedWith(compareBy({ it.season }, { it.episode }))
            if (eps.isEmpty()) return null
            val first = eps.first()
            val csEps = eps.map { ep ->
                newEpisode(ep.id) {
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
        val item = items.find { it.id == data } ?: return false

        item.subtitles.forEach { sub ->
            subtitleCallback.invoke(
                newSubtitleFile(sub.label.ifBlank { sub.lang }, "$mainUrl/sub/${sub.id}")
            )
        }

        if (item.optFileId.isNotBlank()) {
            callback.invoke(
                newExtractorLink(
                    source = this.name,
                    name = "J Cinema • 1080p Instant MP4",
                    url = "$mainUrl/stream/${item.id}?variant=opt",
                    type = ExtractorLinkType.VIDEO
                ) {
                    this.quality = Qualities.P1080.value
                }
            )
        }

        if (item.gdriveFileId.isNotBlank()) {
            val is4k = item.filePath.contains("2160", ignoreCase = true) || item.filePath.contains("4k", ignoreCase = true)
            callback.invoke(
                newExtractorLink(
                    source = this.name,
                    name = "J Cinema • Original Quality",
                    url = "$mainUrl/stream/${item.id}?variant=original",
                    type = ExtractorLinkType.VIDEO
                ) {
                    this.quality = if (is4k) Qualities.P2160.value else Qualities.P1080.value
                }
            )
        }
        return true
    }
}
