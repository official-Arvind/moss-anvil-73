package com.jcinema

import android.media.MediaCodecList
import android.os.Build
import com.fasterxml.jackson.annotation.JsonProperty
import com.fasterxml.jackson.databind.DeserializationFeature
import com.fasterxml.jackson.module.kotlin.jacksonObjectMapper
import com.lagradost.cloudstream3.*
import com.lagradost.cloudstream3.utils.*
import okhttp3.ConnectionPool
import okhttp3.Interceptor
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import java.io.IOException
import java.net.URLDecoder
import java.net.URLEncoder
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit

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

private data class JCRouteInfo(
    val itemId: String,
    val variant: String,
)

class JCinemaProvider : MainAPI() {
    override var mainUrl = "https://hub.rojgardirect.com"

    companion object {
        private val authLock = Any()
        @Volatile private var cachedAuthHeader: String = ""
        // Relative expiry derived from server refresh_after_sec (immune to skewed TV clocks!)
        @Volatile private var cachedAuthValidUntilMs: Long = 0L
        @Volatile private var lastAuthFetchMs: Long = 0L
        @Volatile private var lastSampleItemId: String = ""
        @Volatile private var lastServerMode: String = "" // "direct" or "proxy"
        @Volatile private var cachedCatalog: List<JCItem> = emptyList()
        @Volatile private var cachedCatalogAtMs: Long = 0L
        @Volatile private var cachedCatalogIncludesNsfw: Boolean = false

        private val fileRoutes = ConcurrentHashMap<String, JCRouteInfo>()
        private val quotaBlockedUntilMs = ConcurrentHashMap<String, Long>()
        private val driveFileIdRegex = Regex("""/drive/v3/files/([^/?#]+)""")
        private val weakTvRegex = Regex(
            """RTD2841|rtd28|beyondtv|uniontv|percee|TCL.*32S|AFTM|AFTT|mt5862|m7322|aml_s905""",
            RegexOption.IGNORE_CASE
        )
        private val quotaErrRegex = Regex(
            """downloadQuotaExceeded|userRateLimitExceeded|rateLimitExceeded|download quota""",
            RegexOption.IGNORE_CASE
        )
        private val fourKHubRegex = Regex("""4khdhub""", RegexOption.IGNORE_CASE)
        private val uhdRegex = Regex("""\b(2160p|4k|uhd)\b""", RegexOption.IGNORE_CASE)
        private val smartTagRules: List<Pair<String, Regex>> = listOf(
            "Marvel" to Regex("""\b(marvel|avengers|iron man|spider[- ]?man|thor|captain america|loki|deadpool|wolverine|guardians of the galaxy|doctor strange|black panther|ant[- ]?man|shang[- ]?chi|eternals|hulk|venom|daredevil|punisher|moon knight|wandavision|visionquest|hawkeye|ms\.?\s*marvel|she[- ]?hulk|agatha|x[- ]?men|fantastic four|thunderbolts|blade|echo|secret invasion|falcon|winter soldier)\b""", RegexOption.IGNORE_CASE),
            "DC" to Regex("""\b(dc\b|batman|dark knight|joker|superman|man of steel|wonder woman|aquaman|the flash|flash\b|shazam|justice league|suicide squad|peacemaker|the penguin|penguin\b|green lantern|gotham|harley quinn|blue beetle|black adam|supergirl|smallville|arrow\b)\b""", RegexOption.IGNORE_CASE),
            "Star Wars" to Regex("""\b(star wars|mandalorian|andor|ahsoka|obi[- ]?wan|boba fett|clone wars|acolyte|bad batch|rogue one)\b""", RegexOption.IGNORE_CASE),
            "South Cinema" to Regex("""\b(telugu|tamil|malayalam|kannada|pushpa|baahubali|bahubali|rrr|kgf|k\.g\.f|salaar|kalki|devara|vikram|leo\b|jailer|kantara|sita ramam|aakasamlo|sardar|hi nanna|dasara|hanu[- ]?man|maharaja|ponniyin|kaithi|master\b|beast\b|varisu|og\b|uppukappurambu|uppu kappurambu|vinaya vidheya|ustad hotel)\b""", RegexOption.IGNORE_CASE),
            "Anime" to Regex("""\b(anime|naruto|one piece|attack on titan|demon slayer|kimetsu|jujutsu kaisen|solo leveling|dragon ball|death note|bleach|chainsaw man|hunter x hunter|my hero academia|shin[- ]?chan|doraemon|spy x family|vinland saga|blue lock|frieren|dandadan|kaiju no)""", RegexOption.IGNORE_CASE),
            "Wizarding World" to Regex("""\b(harry potter|fantastic beasts|hogwarts|dumbledore)\b""", RegexOption.IGNORE_CASE),
            "Fast & Furious" to Regex("""\b(fast\s*&\s*furious|fast and furious|fast x|hobbs\s*&\s*shaw|tokyo drift|f9\b)\b""", RegexOption.IGNORE_CASE),
            "John Wick" to Regex("""\b(john wick|ballerina)\b""", RegexOption.IGNORE_CASE)
        )
        private val universeTags = setOf(
            "marvel", "dc", "star wars", "south cinema", "anime",
            "wizarding world", "fast & furious", "john wick"
        )

        private const val CATALOG_TTL_MS = 120_000L
        private const val AUTH_MIN_SAFETY_MS = 120_000L
        private const val FORCE_REFRESH_COOLDOWN_MS = 15_000L
        private const val QUOTA_COOLDOWN_MS = 20L * 60_000L
        private const val TRANSIENT_COOLDOWN_MS = 90_000L
        private val mapper = jacksonObjectMapper()
            .configure(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES, false)

        private val authClient: OkHttpClient by lazy {
            app.baseClient.newBuilder()
                .protocols(listOf(Protocol.HTTP_1_1))
                .connectionPool(ConnectionPool(1, 20, TimeUnit.SECONDS))
                .connectTimeout(8, TimeUnit.SECONDS)
                .readTimeout(8, TimeUnit.SECONDS)
                .cache(null)
                .followRedirects(true)
                .followSslRedirects(true)
                .build()
        }

        // Dedicated HTTP/1.1 streaming client:
        // OkHttp HTTP/2 advertises a 16 MiB Java-heap receive window per stream via Http2Connection$ReaderRunnable,
        // which OOM-crashes low-RAM Android TVs (TCL 32S6500S = 174 MB heap) inside okio.Segment.<init>!
        // HTTP/1.1 relies on kernel TCP backpressure instead of Java heap buffering (flat ~KB footprint) while
        // preserving app.baseClient's Conscrypt TLS 1.2/1.3, DNS settings, bearer refresh, and /stream/ failover.
        private val videoHttp1Client: OkHttpClient by lazy {
            app.baseClient.newBuilder()
                .protocols(listOf(Protocol.HTTP_1_1))
                .connectionPool(ConnectionPool(2, 30, TimeUnit.SECONDS))
                .connectTimeout(12, TimeUnit.SECONDS)
                .readTimeout(25, TimeUnit.SECONDS)
                .writeTimeout(15, TimeUnit.SECONDS)
                .cache(null)
                .followRedirects(true)
                .followSslRedirects(true)
                .retryOnConnectionFailure(true)
                .build()
        }
    }

    private fun buildUserAgent(): String {
        val heapMb = (Runtime.getRuntime().maxMemory() / (1024L * 1024L)).coerceAtLeast(64L)
        return "CloudStream-ExoPlayer/3.0 (SDK-${Build.VERSION.SDK_INT}; Heap-${heapMb}MB)"
    }

    private fun fetchReadonlyTokenSync(sampleItemId: String, forceRefresh: Boolean): String {
        val id = sampleItemId.ifBlank { lastSampleItemId }
        if (id.isBlank()) return ""
        val now = System.currentTimeMillis()
        synchronized(authLock) {
            val curNow = System.currentTimeMillis()
            val hasValidCached = cachedAuthHeader.isNotBlank() && curNow < (cachedAuthValidUntilMs - AUTH_MIN_SAFETY_MS)
            if (!forceRefresh && hasValidCached) return cachedAuthHeader
            if (forceRefresh && (curNow - lastAuthFetchMs) < FORCE_REFRESH_COOLDOWN_MS && cachedAuthHeader.isNotBlank()) {
                return cachedAuthHeader
            }

            val q = if (forceRefresh) "variant=opt&refresh=1" else "variant=opt"
            val reqUrl = "$mainUrl/api/stream-session/$id?$q"
            val req = Request.Builder()
                .url(reqUrl)
                .header("Accept", "application/json")
                .header("Cache-Control", "no-store")
                .header("User-Agent", buildUserAgent())
                .build()

            repeat(2) { attempt ->
                try {
                    authClient.newCall(req).execute().use { resp ->
                        if (resp.isSuccessful) {
                            val body = resp.body?.string().orEmpty()
                            val node = mapper.readTree(body)
                            val mode = node.path("mode").asText("")
                            lastServerMode = mode
                            lastAuthFetchMs = System.currentTimeMillis()
                            if (mode == "direct") {
                                val auth = node.path("headers").path("Authorization").asText("")
                                val refreshSec = node.path("refresh_after_sec").asLong(1800L).coerceAtLeast(300L)
                                if (auth.startsWith("Bearer ")) {
                                    cachedAuthHeader = auth
                                    // Track TTL relative to local monotonic-ish fetch time so skewed TV clocks never break auth!
                                    cachedAuthValidUntilMs = lastAuthFetchMs + (refreshSec * 1000L)
                                    return auth
                                }
                            }
                            return ""
                        }
                    }
                } catch (_: Throwable) {
                    if (attempt == 0) {
                        try { Thread.sleep(350L) } catch (_: InterruptedException) {}
                    }
                }
            }
            return if (now < cachedAuthValidUntilMs) cachedAuthHeader else ""
        }
    }

    /**
     * Forces CloudStream's CS3IPlayer onto OkHttpDataSource, then routes ALL video bytes over our dedicated
     * HTTP/1.1 client (videoHttp1Client) instead of app.baseClient's HTTP/2 client (whose 16 MiB Java-heap
     * FramingSource buffer OOM-crashes 174 MB Android TVs inside okio.Segment.<init>).
     * Also skips Cronet/QUIC, handles owner drive.readonly token refresh on 401/403, and silently fails over
     * to /stream/ on Google 403/404/429/5xx/IOException with zero duplicate "(Edge)" UI links.
     */
    override fun getVideoInterceptor(extractorLink: ExtractorLink): Interceptor {
        return Interceptor { chain ->
            val origReq = chain.request()
            val host = origReq.url.host.lowercase()
            val isGoogleApis = host.endsWith("googleapis.com")
            val isGoogleUserContent = host.endsWith("googleusercontent.com")
            val isWorkerStream = host == "hub.rojgardirect.com" && origReq.url.encodedPath.startsWith("/stream/")
            if (!isGoogleApis && !isGoogleUserContent && !isWorkerStream) {
                return@Interceptor chain.proceed(origReq)
            }

            fun executeHttp1(req: Request): Response {
                if (chain.call().isCanceled()) throw IOException("Canceled")
                return videoHttp1Client.newCall(req).execute()
            }

            if (isWorkerStream) {
                val cleanWorkerReq = origReq.newBuilder()
                    .removeHeader("Authorization")
                    .removeHeader("authorization")
                    .removeHeader("Origin")
                    .removeHeader("origin")
                    .header("Referer", mainUrl)
                    .header("Accept", "*/*")
                    .header("Accept-Encoding", "identity")
                    .header("Cache-Control", "no-store")
                    .header("User-Agent", buildUserAgent())
                    .build()
                var wResp = executeHttp1(cleanWorkerReq)
                if (wResp.code == 429 || wResp.code in 500..504) {
                    wResp.close()
                    try { Thread.sleep(300L) } catch (_: InterruptedException) {}
                    wResp = executeHttp1(cleanWorkerReq)
                }
                return@Interceptor wResp
            }

            val fileId = if (isGoogleApis) {
                driveFileIdRegex.find(origReq.url.encodedPath)?.groupValues?.getOrNull(1)?.let {
                    runCatching { URLDecoder.decode(it, "UTF-8") }.getOrDefault(it)
                }.orEmpty()
            } else ""
            val route = if (fileId.isNotBlank()) fileRoutes[fileId] else null

            fun buildWorkerFallbackReq(base: Request, r: JCRouteInfo): Request {
                val encId = URLEncoder.encode(r.itemId, "UTF-8")
                val encVar = URLEncoder.encode(r.variant, "UTF-8")
                return base.newBuilder()
                    .url("$mainUrl/stream/$encId?variant=$encVar&fullrange=1")
                    .removeHeader("Authorization")
                    .removeHeader("authorization")
                    .removeHeader("Origin")
                    .removeHeader("origin")
                    .header("Referer", mainUrl)
                    .header("Accept", "*/*")
                    .header("Accept-Encoding", "identity")
                    .header("Cache-Control", "no-store")
                    .header("User-Agent", buildUserAgent())
                    .build()
            }

            fun proceedWorkerFallback(r: JCRouteInfo): Response {
                val fbReq = buildWorkerFallbackReq(origReq, r)
                var fbResp = executeHttp1(fbReq)
                if (fbResp.code == 429 || fbResp.code in 500..504) {
                    fbResp.close()
                    try { Thread.sleep(300L) } catch (_: InterruptedException) {}
                    fbResp = executeHttp1(fbReq)
                }
                return fbResp
            }

            fun markCooldown(fid: String, ms: Long) {
                if (fid.isBlank()) return
                if (quotaBlockedUntilMs.size > 300) {
                    val nowTs = System.currentTimeMillis()
                    val it = quotaBlockedUntilMs.entries.iterator()
                    while (it.hasNext()) {
                        if (it.next().value <= nowTs) it.remove()
                    }
                    if (quotaBlockedUntilMs.size > 300) quotaBlockedUntilMs.clear()
                }
                quotaBlockedUntilMs[fid] = System.currentTimeMillis() + ms
            }

            val now = System.currentTimeMillis()
            if (isGoogleApis && route != null && (quotaBlockedUntilMs[fileId] ?: 0L) > now) {
                return@Interceptor proceedWorkerFallback(route)
            }

            val sampleId = route?.itemId ?: lastSampleItemId
            val freshAuth = if (isGoogleApis) {
                fetchReadonlyTokenSync(sampleId, forceRefresh = false)
                    .ifBlank { origReq.header("Authorization").orEmpty() }
            } else {
                ""
            }

            fun buildCleanReq(base: Request, authHdr: String): Request {
                val b = base.newBuilder()
                    .removeHeader("Referer")
                    .removeHeader("referer")
                    .removeHeader("Origin")
                    .removeHeader("origin")
                    .header("Accept-Encoding", "identity")
                    .header("Cache-Control", "no-store")
                    .header("Accept", "*/*")
                    .header("User-Agent", buildUserAgent())
                if (isGoogleApis && authHdr.startsWith("Bearer ")) {
                    b.header("Authorization", authHdr)
                }
                return b.build()
            }

            val firstReq = buildCleanReq(origReq, freshAuth)
            var resp: Response = try {
                executeHttp1(firstReq)
            } catch (ioe: IOException) {
                if (route != null && !chain.call().isCanceled()) {
                    markCooldown(fileId, TRANSIENT_COOLDOWN_MS)
                    return@Interceptor proceedWorkerFallback(route)
                }
                throw ioe
            }

            if (isGoogleApis && resp.code == 401) {
                val renewed = fetchReadonlyTokenSync(sampleId, forceRefresh = true)
                if (renewed.startsWith("Bearer ")) {
                    resp.close()
                    resp = try {
                        executeHttp1(buildCleanReq(origReq, renewed))
                    } catch (ioe: IOException) {
                        if (route != null && !chain.call().isCanceled()) {
                            markCooldown(fileId, TRANSIENT_COOLDOWN_MS)
                            return@Interceptor proceedWorkerFallback(route)
                        }
                        throw ioe
                    }
                }
            } else if (isGoogleApis && resp.code == 403) {
                val errSnippet = runCatching { resp.peekBody(1024L).string() }.getOrDefault("")
                val isQuotaOrRate = quotaErrRegex.containsMatchIn(errSnippet)
                if (!isQuotaOrRate) {
                    val renewed = fetchReadonlyTokenSync(sampleId, forceRefresh = true)
                    if (renewed.startsWith("Bearer ") && renewed != freshAuth) {
                        resp.close()
                        resp = try {
                            executeHttp1(buildCleanReq(origReq, renewed))
                        } catch (ioe: IOException) {
                            if (route != null && !chain.call().isCanceled()) {
                                markCooldown(fileId, TRANSIENT_COOLDOWN_MS)
                                return@Interceptor proceedWorkerFallback(route)
                            }
                            throw ioe
                        }
                    }
                }
            }

            if (route != null && (resp.code == 401 || resp.code == 403 || resp.code == 404 || resp.code == 429 || resp.code >= 500)) {
                val coolMs = if (resp.code == 429 || resp.code >= 500) TRANSIENT_COOLDOWN_MS else QUOTA_COOLDOWN_MS
                markCooldown(fileId, coolMs)
                resp.close()
                return@Interceptor proceedWorkerFallback(route)
            }

            if (route == null && (resp.code == 429 || resp.code in 500..504)) {
                resp.close()
                try { Thread.sleep(250L) } catch (_: InterruptedException) {}
                resp = executeHttp1(firstReq)
            }

            resp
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

    private fun isLowPowerTv(): Boolean {
        val sig = "${Build.HARDWARE} ${Build.BOARD} ${Build.MODEL} ${Build.DEVICE} ${Build.PRODUCT} ${Build.BRAND} ${Build.MANUFACTURER}"
        val heapMb = Runtime.getRuntime().maxMemory() / (1024L * 1024L)
        return weakTvRegex.containsMatchIn(sig) || heapMb < 256L || Build.VERSION.SDK_INT < 29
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

    private fun isAdultAllowedInCloudStream(): Boolean {
        return runCatching { MainAPI.settingsForProvider.enableAdult }.getOrDefault(false)
    }

    private fun isNsfwItem(item: JCItem): Boolean {
        val fp = item.filePath.lowercase()
        if (fp.startsWith("nsfw/") || fp.contains("/nsfw/")) return true
        val gs = parseGenres(item.genres)
        return gs.any { g ->
            val gl = g.trim().lowercase()
            gl == "nsfw" || gl == "18+" || gl == "adult"
        }
    }

    private fun parseGenres(raw: String?): List<String> {
        if (raw.isNullOrBlank()) return emptyList()
        val trimmed = raw.trim()
        if (trimmed.startsWith("[")) {
            return AppUtils.tryParseJson<List<String>>(trimmed)?.filter { it.isNotBlank() } ?: emptyList()
        }
        return trimmed.split(",").map { it.trim() }.filter { it.isNotBlank() }
    }

    private fun inferSmartTags(title: String, filePath: String = ""): List<String> {
        val hay = "$title $filePath"
        return smartTagRules.mapNotNull { (tag, rx) -> if (rx.containsMatchIn(hay)) tag else null }
    }

    private fun itemAllTags(rawGenres: String?, title: String, filePath: String = ""): List<String> {
        val base = parseGenres(rawGenres).filterNot {
            val l = it.trim().lowercase()
            l == "nsfw" || l == "18+" || l == "adult"
        }.toMutableList()
        val seen = base.map { it.lowercase() }.toMutableSet()
        for (t in inferSmartTags(title, filePath)) {
            if (seen.add(t.lowercase())) base.add(t)
        }
        return base
    }

    private suspend fun fetchCatalog(forceFresh: Boolean = false): List<JCItem> {
        val now = System.currentTimeMillis()
        val wantsNsfw = isAdultAllowedInCloudStream()
        if (!forceFresh && cachedCatalog.isNotEmpty() && cachedCatalogIncludesNsfw == wantsNsfw && (now - cachedCatalogAtMs) < CATALOG_TTL_MS) {
            return cachedCatalog
        }
        val nsfwParam = if (wantsNsfw) "nsfw=1&" else ""
        val fetched: List<JCItem>? = runCatching {
            val req = Request.Builder()
                .url("$mainUrl/api/catalog?${nsfwParam}t=$now")
                .header("Accept", "application/json")
                .header("Cache-Control", "no-cache, no-store")
                .header("User-Agent", buildUserAgent())
                .build()
            authClient.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) return@runCatching emptyList<JCItem>()
                val stream = resp.body?.byteStream() ?: return@runCatching emptyList<JCItem>()
                mapper.readValue(stream, JCCatalogResponse::class.java).items
            }
        }.getOrNull()
        if (!fetched.isNullOrEmpty()) {
            val filtered = if (wantsNsfw) fetched else fetched.filterNot { isNsfwItem(it) }
            cachedCatalog = filtered
            cachedCatalogAtMs = now
            cachedCatalogIncludesNsfw = wantsNsfw
            if (lastSampleItemId.isBlank() && filtered.isNotEmpty()) lastSampleItemId = filtered.first().id
            return filtered
        }
        return if (wantsNsfw) cachedCatalog else cachedCatalog.filterNot { isNsfwItem(it) }
    }

    private fun toMovieCard(m: JCItem): SearchResponse {
        return newMovieSearchResponse(m.title, "$mainUrl/jc/movie/${m.id}", TvType.Movie) {
            this.posterUrl = m.poster.ifBlank { null }
            this.year = if (m.year > 0) m.year else null
        }
    }

    private fun toSeriesCard(showName: String, eps: List<JCItem>): SearchResponse {
        val first = eps.first()
        return newTvSeriesSearchResponse(showName, "$mainUrl/jc/series/${URLEncoder.encode(showName, "UTF-8")}", TvType.TvSeries) {
            this.posterUrl = first.poster.ifBlank { null }
            this.year = if (first.year > 0) first.year else null
        }
    }

    override suspend fun getMainPage(page: Int, request: MainPageRequest): HomePageResponse {
        if (page > 1) return newHomePageResponse(emptyList(), hasNext = false)
        val lowPower = isLowPowerTv()
        val items = fetchCatalog(forceFresh = !lowPower || cachedCatalogIncludesNsfw)
        val adultAllowed = isAdultAllowedInCloudStream()
        val safeItems = items.filterNot { isNsfwItem(it) }
        val nsfwItems = if (adultAllowed) items.filter { isNsfwItem(it) } else emptyList()
        val movies = safeItems.filter { it.mediaType == "movie" }
            .sortedWith(compareByDescending<JCItem> { it.year }.thenBy { it.title })
        val seriesMap = safeItems.filter { it.mediaType == "episode" }
            .groupBy { it.showName.ifBlank { "Unknown Show" } }
            .entries
            .sortedWith(compareByDescending<Map.Entry<String, List<JCItem>>> { it.value.first().year }.thenBy { it.key })

        val lists = mutableListOf<HomePageList>()
        val perRowLimit = 12
        val latestMovies = movies.take(perRowLimit)
        val latestMovieIds = latestMovies.map { it.id }.toSet()
        if (latestMovies.isNotEmpty()) {
            lists.add(HomePageList("Latest Movies", latestMovies.map { toMovieCard(it) }))
        }
        if (seriesMap.isNotEmpty()) {
            lists.add(HomePageList("TV Series", seriesMap.take(perRowLimit).map { (name, eps) -> toSeriesCard(name, eps) }))
        }

        val uhdMovies = movies.filter { m ->
            val fpClean = m.filePath.replace(fourKHubRegex, "")
            uhdRegex.containsMatchIn(fpClean) || m.uhdH264FileId.isNotBlank() || m.uhdHevcFileId.isNotBlank()
        }
        val uhdDeduped = uhdMovies.filterNot { it.id in latestMovieIds }
        val uhdRow = if (uhdDeduped.size >= 3) uhdDeduped else uhdMovies
        if (uhdRow.isNotEmpty()) {
            lists.add(HomePageList("4K Ultra HD", uhdRow.take(perRowLimit).map { toMovieCard(it) }))
        }

        // Netflix-style curated Home rows matching the web UI:
        // cap at 12 items/row, max 8 genre/franchise rows, min 3 items (1 for universe smart tags).
        val tagBuckets = linkedMapOf<String, LinkedHashMap<String, SearchResponse>>()
        val tagDisplayNames = linkedMapOf<String, String>()
        val priorityTags = listOf(
            "Marvel", "DC", "Star Wars", "South Cinema", "Anime",
            "Wizarding World", "Fast & Furious", "John Wick",
            "Bollywood", "Hollywood", "K-Drama", "Cartoon",
            "Action", "Sci-Fi", "Thriller", "Comedy", "Horror", "Crime", "Drama"
        )
        val duplicateRows = setOf("web series", "series", "nsfw", "18+", "adult")
        for (m in movies) {
            val card = toMovieCard(m)
            for (g in itemAllTags(m.genres, m.title, m.filePath)) {
                val key = g.trim().lowercase()
                if (key.isEmpty() || key in duplicateRows) continue
                tagDisplayNames.putIfAbsent(key, g.trim())
                tagBuckets.getOrPut(key) { linkedMapOf() }.putIfAbsent(card.url, card)
            }
        }
        for ((showName, eps) in seriesMap) {
            val first = eps.first()
            val card = toSeriesCard(showName, eps)
            for (g in itemAllTags(first.genres, showName, first.filePath)) {
                val key = g.trim().lowercase()
                if (key.isEmpty() || key in duplicateRows) continue
                tagDisplayNames.putIfAbsent(key, g.trim())
                tagBuckets.getOrPut(key) { linkedMapOf() }.putIfAbsent(card.url, card)
            }
        }

        val priorityKeys = priorityTags.map { it.lowercase() }
        val orderedKeys = priorityKeys.filter { tagBuckets.containsKey(it) } +
            tagBuckets.keys.filter { it !in priorityKeys }.sorted()
        var addedRows = 0
        for (key in orderedKeys) {
            if (addedRows >= 8) break
            val allCards = tagBuckets[key]?.values?.toList().orEmpty()
            val minNeeded = if (key in universeTags) 1 else 3
            if (allCards.size < minNeeded) continue
            val label = tagDisplayNames[key] ?: key
            lists.add(HomePageList(label, allCards.take(perRowLimit)))
            addedRows++
        }

        if (adultAllowed && nsfwItems.isNotEmpty()) {
            val nsfwCards = mutableListOf<SearchResponse>()
            nsfwItems.filter { it.mediaType == "movie" }
                .sortedWith(compareByDescending<JCItem> { it.year }.thenBy { it.title })
                .forEach { nsfwCards.add(newMovieSearchResponse(it.title, "$mainUrl/jc/movie/${it.id}", TvType.NSFW) { this.posterUrl = it.poster.ifBlank { null }; this.year = if (it.year > 0) it.year else null }) }
            nsfwItems.filter { it.mediaType == "episode" }
                .groupBy { it.showName.ifBlank { "Unknown Show" } }
                .entries
                .sortedWith(compareByDescending<Map.Entry<String, List<JCItem>>> { it.value.first().year }.thenBy { it.key })
                .forEach { (sn, eps) -> nsfwCards.add(newTvSeriesSearchResponse(sn, "$mainUrl/jc/series/${URLEncoder.encode(sn, "UTF-8")}", TvType.NSFW) { this.posterUrl = eps.first().poster.ifBlank { null }; this.year = if (eps.first().year > 0) eps.first().year else null }) }
            if (nsfwCards.isNotEmpty()) {
                lists.add(HomePageList("NSFW", nsfwCards.take(perRowLimit)))
            }
        }

        return newHomePageResponse(lists, hasNext = false)
    }

    override suspend fun search(query: String): List<SearchResponse> {
        val q = query.lowercase().trim()
        if (q.isBlank()) return emptyList()
        val adultAllowed = isAdultAllowedInCloudStream()
        val items = fetchCatalog().filter { adultAllowed || !isNsfwItem(it) }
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
        val lowPower = isLowPowerTv()
        if (url.contains("/jc/movie/")) {
            val id = url.substringAfter("/jc/movie/")
            val m = items.find { it.id == id } ?: return null
            val isAdult = isNsfwItem(m)
            if (isAdult && !isAdultAllowedInCloudStream()) return null
            val tagList = parseGenres(m.genres)
            return newMovieLoadResponse(m.title, url, if (isAdult) TvType.NSFW else TvType.Movie, "$mainUrl/jc/id/${m.id}") {
                this.posterUrl = m.poster.ifBlank { null }
                // On low-RAM TVs, reuse the already-cached poster instead of decoding a separate full-screen backdrop bitmap
                this.backgroundPosterUrl = if (lowPower) m.poster.ifBlank { null } else m.backdrop.ifBlank { m.poster.ifBlank { null } }
                this.plot = m.overview.ifBlank { null }
                this.year = if (m.year > 0) m.year else null
                if (tagList.isNotEmpty()) this.tags = tagList
            }
        }
        if (url.contains("/jc/series/")) {
            val showName = URLDecoder.decode(url.substringAfter("/jc/series/"), "UTF-8")
            val eps = items.filter { it.mediaType == "episode" && it.showName == showName }
                .sortedWith(compareBy({ it.season }, { it.episode }))
            if (eps.isEmpty()) return null
            val first = eps.first()
            val isAdult = isNsfwItem(first)
            if (isAdult && !isAdultAllowedInCloudStream()) return null
            val tagList = parseGenres(first.genres)
            val csEps = eps.map { ep ->
                newEpisode("$mainUrl/jc/id/${ep.id}") {
                    this.name = ep.title
                    this.season = if (ep.season > 0) ep.season else 1
                    this.episode = if (ep.episode > 0) ep.episode else 1
                    this.posterUrl = if (lowPower) ep.poster.ifBlank { null } else ep.backdrop.ifBlank { ep.poster.ifBlank { null } }
                    this.description = ep.overview.ifBlank { null }
                }
            }
            return newTvSeriesLoadResponse(showName, url, if (isAdult) TvType.NSFW else TvType.TvSeries, csEps) {
                this.posterUrl = first.poster.ifBlank { null }
                this.backgroundPosterUrl = if (lowPower) first.poster.ifBlank { null } else first.backdrop.ifBlank { first.poster.ifBlank { null } }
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
        val cleanData = URLDecoder.decode(data.trim().trim('"'), "UTF-8")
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
        if (isNsfwItem(item) && !isAdultAllowedInCloudStream()) return false

        lastSampleItemId = item.id

        item.subtitles.forEach { sub ->
            subtitleCallback.invoke(
                newSubtitleFile(sub.label.ifBlank { sub.lang }, "$mainUrl/sub/${sub.id}")
            )
        }

        val fpClean = item.filePath.replace(fourKHubRegex, "")
        val has4kHevc = item.uhdHevcFileId.isNotBlank()
        val has4kH264 = item.uhdH264FileId.isNotBlank()
        val is4kSource = uhdRegex.containsMatchIn(fpClean) || has4kHevc || has4kH264
        val hasOpt = item.optFileId.isNotBlank()

        // Pre-warm direct Google readonly token (interceptor also refreshes synchronously on-demand & on 401/403!)
        val roAuth = fetchReadonlyTokenSync(item.id, forceRefresh = false)
        // Use Direct Google unless the server explicitly returned mode="proxy" (direct disabled in Admin).
        val useDirectGoogle = roAuth.startsWith("Bearer ") || lastServerMode != "proxy"
        val ua = buildUserAgent()

        suspend fun emitDirectOrProxy(label: String, fileId: String, variant: String, quality: Int) {
            if (fileId.isNotBlank()) {
                if (fileRoutes.size > 300) fileRoutes.clear()
                fileRoutes[fileId] = JCRouteInfo(item.id, variant)
            }
            val sUrl = if (useDirectGoogle && fileId.isNotBlank()) {
                "https://www.googleapis.com/drive/v3/files/$fileId?alt=media&supportsAllDrives=true"
            } else {
                "$mainUrl/stream/${item.id}?variant=$variant&fullrange=1"
            }
            val sHdrs = buildMap {
                put("Accept", "*/*")
                put("Accept-Encoding", "identity")
                put("User-Agent", ua)
                if (useDirectGoogle && roAuth.startsWith("Bearer ")) {
                    put("Authorization", roAuth)
                }
            }
            callback.invoke(
                newExtractorLink(
                    source = this.name,
                    name = label,
                    url = sUrl,
                    type = ExtractorLinkType.VIDEO
                ) {
                    this.quality = quality
                    this.referer = if (useDirectGoogle) "" else mainUrl
                    this.headers = sHdrs
                }
            )
        }

        // Strict hardware 4K gating:
        // Low-RAM / Android <= 9 / 1080p-max TVs (e.g. TCL 32S6500S / RTD2841) CANNOT hardware-decode 3840x2160
        // H.264 High@L5.1 (18-35 Mbps) — emitting 4K causes extreme lag, slow/jittery frames, and stutter!
        val lowPower = isLowPowerTv()
        val supports4kHevc = !lowPower && deviceSupportsHardwareCodec("video/hevc", require4k = true)
        val supports4kH264 = !lowPower && deviceSupportsHardwareCodec("video/avc", require4k = true)

        var emitted = false

        // 1) For capable 4K phones / modern Android TV 10+ devices, emit hardware-supported 4K Direct Google stream
        if (supports4kHevc && has4kHevc) {
            emitDirectOrProxy("J Cinema • 4K HEVC", item.uhdHevcFileId, "4k_hevc", Qualities.P2160.value)
            emitted = true
        } else if (supports4kH264 && has4kH264) {
            emitDirectOrProxy("J Cinema • 4K H.264", item.uhdH264FileId, "4k_h264", Qualities.P2160.value)
            emitted = true
        } else if (supports4kHevc && is4kSource && item.gdriveFileId.isNotBlank() && !has4kH264) {
            emitDirectOrProxy("J Cinema • 4K Original", item.gdriveFileId, "original", Qualities.P2160.value)
            emitted = true
        }

        // 2) Always emit smooth, hardware-decoded 1080p H.264 High@L4.1 FastStart MP4 (Direct Google — NO Edge clones!)
        if (hasOpt) {
            emitDirectOrProxy("J Cinema • Full HD", item.optFileId, "opt", Qualities.P1080.value)
            emitted = true
        } else if (item.gdriveFileId.isNotBlank() && !emitted) {
            emitDirectOrProxy(
                "J Cinema • Original",
                item.gdriveFileId,
                "original",
                if (!lowPower && is4kSource) Qualities.P2160.value else Qualities.P1080.value
            )
            emitted = true
        }

        return emitted
    }
}
