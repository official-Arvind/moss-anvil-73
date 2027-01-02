package com.jcinema

import android.media.MediaCodecList
import android.os.Build
import com.fasterxml.jackson.annotation.JsonProperty
import com.fasterxml.jackson.databind.DeserializationFeature
import com.fasterxml.jackson.module.kotlin.jacksonObjectMapper
import com.lagradost.cloudstream3.*
import com.lagradost.cloudstream3.utils.*
import okhttp3.Call
import okhttp3.ConnectionPool
import okhttp3.Interceptor
import okhttp3.MediaType
import okhttp3.OkHttpClient
import okhttp3.Protocol
import okhttp3.Request
import okhttp3.Response
import okhttp3.ResponseBody
import okio.Buffer
import okio.BufferedSource
import okio.Source
import okio.Timeout
import okio.buffer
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
        // Strictly 1080p-only legacy SoCs / models. Do NOT include RT2851/BeyondTV, M7322, or Amlogic S905 — those are 4K HDR TVs!
        private val weak1080pOnlyRegex = Regex(
            """RTD2841|TCL.*32S|AFTM|AFTT|mt5862""",
            RegexOption.IGNORE_CASE
        )
        private val quotaErrRegex = Regex(
            """downloadQuotaExceeded|userRateLimitExceeded|rateLimitExceeded|download quota""",
            RegexOption.IGNORE_CASE
        )
        private val fourKHubRegex = Regex("""4khdhub""", RegexOption.IGNORE_CASE)
        private val explicit4kRegex = Regex("""(?<![a-zA-Z0-9])(2160p?|4k)(?![a-zA-Z0-9])""", RegexOption.IGNORE_CASE)
        private val uhdWordRegex = Regex("""(?<![a-zA-Z0-9])uhd(?![a-zA-Z0-9])""", RegexOption.IGNORE_CASE)
        private val p1080Regex = Regex("""1080p""", RegexOption.IGNORE_CASE)
        private val p720Regex = Regex("""720p""", RegexOption.IGNORE_CASE)
        private val p480Regex = Regex("""480p""", RegexOption.IGNORE_CASE)
        private val p360Regex = Regex("""360p""", RegexOption.IGNORE_CASE)

        private fun detectActualQuality(fpClean: String, has4kAsset: Boolean = false): Pair<String, Int> {
            return when {
                has4kAsset || explicit4kRegex.containsMatchIn(fpClean) -> "4K" to Qualities.P2160.value
                p1080Regex.containsMatchIn(fpClean) -> "1080p" to Qualities.P1080.value
                uhdWordRegex.containsMatchIn(fpClean) -> "4K" to Qualities.P2160.value
                p720Regex.containsMatchIn(fpClean) -> "720p" to Qualities.P720.value
                p480Regex.containsMatchIn(fpClean) -> "480p" to Qualities.P480.value
                p360Regex.containsMatchIn(fpClean) -> "360p" to Qualities.P360.value
                else -> "Original" to Qualities.Unknown.value
            }
        }

        private fun is4kSourceFile(fpClean: String, has4kAsset: Boolean): Boolean =
            detectActualQuality(fpClean, has4kAsset).second == Qualities.P2160.value
        private val av1Regex = Regex("""(?<![a-zA-Z0-9])av1(?![a-zA-Z0-9])""", RegexOption.IGNORE_CASE)
        private val vp9Regex = Regex("""(?<![a-zA-Z0-9])vp9(?![a-zA-Z0-9])""", RegexOption.IGNORE_CASE)
        private val hevcRegex = Regex("""(?:hevc|h\.?265|x265)""", RegexOption.IGNORE_CASE)
        private val h264Regex = Regex("""(?:h\.?264|x264|(?<![a-zA-Z0-9])avc(?![a-zA-Z0-9]))""", RegexOption.IGNORE_CASE)
        private val swCodecSuffixRegex = Regex("""[._-]sw(?:[._-]|$)""")
        private val reqRangeRegex = Regex("""^bytes=(\d+)-(\d*)$""", RegexOption.IGNORE_CASE)
        private val contentRangeRegex = Regex("""^bytes\s+(\d+)-(\d+)/(\d+|\*)$""", RegexOption.IGNORE_CASE)
        private val smartTagRules: List<Pair<String, Regex>> = listOf(
            "Marvel" to Regex("""\b(marvel|avengers|iron man|spider[- ]?man|thor|captain america|loki|deadpool|wolverine|guardians of the galaxy|doctor strange|black panther|ant[- ]?man|shang[- ]?chi|eternals|hulk|venom|daredevil|punisher|moon knight|wandavision|visionquest|hawkeye|ms\.?\s*marvel|she[- ]?hulk|agatha|x[- ]?men|fantastic four|thunderbolts|blade|echo|secret invasion|falcon|winter soldier)\b""", RegexOption.IGNORE_CASE),
            "DC" to Regex("""\b(dc\b|batman|dark knight|joker|superman|man of steel|wonder woman|aquaman|the flash|flash\b|shazam|justice league|suicide squad|peacemaker|the penguin|penguin\b|green lantern|gotham|harley quinn|blue beetle|black adam|supergirl|smallville|arrow\b)\b""", RegexOption.IGNORE_CASE),
            "Star Wars" to Regex("""\b(star wars|mandalorian|andor|ahsoka|obi[- ]?wan|boba fett|clone wars|acolyte|bad batch|rogue one)\b""", RegexOption.IGNORE_CASE),
            "Anime" to Regex("""\b(anime|naruto|one piece|attack on titan|demon slayer|kimetsu|jujutsu kaisen|solo leveling|dragon ball|death note|bleach|chainsaw man|hunter x hunter|my hero academia|shin[- ]?chan|doraemon|spy x family|vinland saga|blue lock|frieren|dandadan|kaiju no)""", RegexOption.IGNORE_CASE),
            "Wizarding World" to Regex("""\b(harry potter|fantastic beasts|hogwarts|dumbledore)\b""", RegexOption.IGNORE_CASE),
            "Fast & Furious" to Regex("""\b(fast\s*&\s*furious|fast and furious|fast x|hobbs\s*&\s*shaw|tokyo drift|f9\b)\b""", RegexOption.IGNORE_CASE),
            "John Wick" to Regex("""\b(john wick|ballerina)\b""", RegexOption.IGNORE_CASE)
        )
        private val universeTags = setOf(
            "marvel", "dc", "star wars", "south indian", "anime",
            "wizarding world", "fast & furious", "john wick"
        )

        private const val CATALOG_TTL_MS = 120_000L
        private const val AUTH_MIN_SAFETY_MS = 120_000L
        private const val FORCE_REFRESH_COOLDOWN_MS = 15_000L
        private const val QUOTA_COOLDOWN_MS = 20L * 60_000L
        private const val TRANSIENT_COOLDOWN_MS = 45_000L
        private const val MAX_RESUME_RETRIES = 6
        private const val RESUME_PROGRESS_RESET_BYTES = 64L * 1024L
        private val mapper = jacksonObjectMapper()
            .configure(DeserializationFeature.FAIL_ON_UNKNOWN_PROPERTIES, false)

        private val authClient: OkHttpClient by lazy {
            app.baseClient.newBuilder()
                .protocols(listOf(Protocol.HTTP_1_1))
                .connectionPool(ConnectionPool(1, 20, TimeUnit.SECONDS))
                .connectTimeout(10, TimeUnit.SECONDS)
                .readTimeout(10, TimeUnit.SECONDS)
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
        // readTimeout is 60s (> ExoPlayer DEFAULT_MAX_BUFFER_MS=50s) to avoid idle socket drops when buffer is full.
        private val videoHttp1Client: OkHttpClient by lazy {
            app.baseClient.newBuilder()
                .protocols(listOf(Protocol.HTTP_1_1))
                .connectionPool(ConnectionPool(4, 30, TimeUnit.SECONDS))
                .connectTimeout(15, TimeUnit.SECONDS)
                .readTimeout(60, TimeUnit.SECONDS)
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
            val outerCall = chain.call()
            val host = origReq.url.host.lowercase()
            val isGoogleApis = host.endsWith("googleapis.com")
            val isGoogleUserContent = host.endsWith("googleusercontent.com")
            val isWorkerStream = host == "hub.rojgardirect.com" && origReq.url.encodedPath.startsWith("/stream/")
            if (!isGoogleApis && !isGoogleUserContent && !isWorkerStream) {
                return@Interceptor chain.proceed(origReq)
            }

            fun executeHttp1(req: Request): Response {
                if (outerCall.isCanceled()) throw IOException("Canceled")
                val inner = videoHttp1Client.newCall(req)
                return try {
                    val r = inner.execute()
                    if (outerCall.isCanceled()) {
                        r.close()
                        throw IOException("Canceled")
                    }
                    r
                } catch (e: IOException) {
                    if (outerCall.isCanceled()) inner.cancel()
                    throw e
                }
            }

            fun parseReqRange(req: Request): Pair<Long, Long?> {
                val raw = req.header("Range")?.trim().orEmpty()
                val m = reqRangeRegex.matchEntire(raw) ?: return 0L to null
                val start = m.groupValues[1].toLongOrNull() ?: 0L
                val endStr = m.groupValues[2]
                val end = if (endStr.isNotEmpty()) endStr.toLongOrNull() else null
                return start to end
            }

            fun parseContentRange(hdr: String?): Triple<Long, Long, Long>? {
                if (hdr.isNullOrBlank()) return null
                val m = contentRangeRegex.matchEntire(hdr.trim()) ?: return null
                val start = m.groupValues[1].toLongOrNull() ?: return null
                val end = m.groupValues[2].toLongOrNull() ?: return null
                val total = m.groupValues[3].toLongOrNull() ?: -1L
                return Triple(start, end, total)
            }

            fun buildWorkerUrl(r: JCRouteInfo): String {
                val encId = URLEncoder.encode(r.itemId, "UTF-8")
                val encVar = URLEncoder.encode(r.variant, "UTF-8")
                return "$mainUrl/stream/$encId?variant=$encVar&uncapped_window=1"
            }

            fun buildCleanWorkerReq(base: Request, urlOverride: String?, rangeOverride: String?): Request {
                val b = base.newBuilder()
                if (!urlOverride.isNullOrBlank()) {
                    b.url(urlOverride)
                } else {
                    val u = base.url
                    if (u.queryParameter("uncapped_window") != "1") {
                        b.url(
                            u.newBuilder()
                                .removeAllQueryParameters("fullrange")
                                .setQueryParameter("uncapped_window", "1")
                                .build()
                        )
                    }
                }
                if (rangeOverride != null) b.header("Range", rangeOverride)
                return b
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

            val fileId = if (isGoogleApis) {
                driveFileIdRegex.find(origReq.url.encodedPath)?.groupValues?.getOrNull(1)?.let {
                    runCatching { URLDecoder.decode(it, "UTF-8") }.getOrDefault(it)
                }.orEmpty()
            } else ""
            val route = if (fileId.isNotBlank()) fileRoutes[fileId] else null

            fun proceedWorkerFallback(r: JCRouteInfo, rangeOverride: String? = null): Response {
                val fbReq = buildCleanWorkerReq(origReq, buildWorkerUrl(r), rangeOverride)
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

            fun buildCleanDirectReq(base: Request, authHdr: String, rangeOverride: String? = null): Request {
                val b = base.newBuilder()
                    .removeHeader("Referer")
                    .removeHeader("referer")
                    .removeHeader("Origin")
                    .removeHeader("origin")
                    .header("Accept-Encoding", "identity")
                    .header("Cache-Control", "no-store")
                    .header("Accept", "*/*")
                    .header("User-Agent", buildUserAgent())
                if (rangeOverride != null) b.header("Range", rangeOverride)
                if (isGoogleApis && authHdr.startsWith("Bearer ")) {
                    b.header("Authorization", authHdr)
                }
                return b.build()
            }

            fun wrapResumingIfNeeded(initialResp: Response, startedOnWorker: Boolean): Response {
                if (!origReq.method.equals("GET", ignoreCase = true)) return initialResp
                if (initialResp.code != 200 && initialResp.code != 206) return initialResp
                val initBody = initialResp.body ?: return initialResp

                val (reqStart, reqExplicitEnd) = parseReqRange(origReq)
                val cr = parseContentRange(initialResp.header("Content-Range"))
                val bodyCl = initBody.contentLength()
                val startOffset = cr?.first ?: if (initialResp.code == 206) reqStart else 0L
                val totalSize = when {
                    cr != null && cr.third > 0L -> cr.third
                    initialResp.code == 200 && bodyCl > 0L -> bodyCl
                    else -> -1L
                }
                val targetEnd = when {
                    reqExplicitEnd != null && totalSize > 0L -> minOf(reqExplicitEnd, totalSize - 1L)
                    reqExplicitEnd != null -> reqExplicitEnd
                    totalSize > 0L -> totalSize - 1L
                    else -> -1L
                }
                val expectedLen = if (targetEnd >= startOffset && targetEnd >= 0L) (targetEnd - startOffset + 1L) else bodyCl
                val crEnd = cr?.second ?: (if (bodyCl > 0L) startOffset + bodyCl - 1L else -1L)
                // Nothing to resume if length is completely unknown and it's not a partial 206
                if (totalSize <= 0L && expectedLen <= 0L) return initialResp

                val sampleId = route?.itemId ?: lastSampleItemId
                val mediaType = initBody.contentType()

                val reopen: (Long, Boolean) -> Pair<Response, Boolean>? = reopen@{ offset, preferWorker ->
                    if (outerCall.isCanceled()) return@reopen null
                    val rangeHdr = if (reqExplicitEnd != null && targetEnd >= offset) {
                        "bytes=$offset-$targetEnd"
                    } else {
                        "bytes=$offset-"
                    }
                    val tryWorkerFirst = startedOnWorker || preferWorker || !isGoogleApis ||
                        (fileId.isNotBlank() && (quotaBlockedUntilMs[fileId] ?: 0L) > System.currentTimeMillis())

                    if (!tryWorkerFirst && isGoogleApis) {
                        var authHdr = fetchReadonlyTokenSync(sampleId, forceRefresh = false)
                            .ifBlank { origReq.header("Authorization").orEmpty() }
                        try {
                            var r = executeHttp1(buildCleanDirectReq(origReq, authHdr, rangeHdr))
                            if (r.code == 401 || r.code == 403) {
                                val errTxt = if (r.code == 403) runCatching { r.peekBody(1024L).string() }.getOrDefault("") else ""
                                val isQuota = r.code == 403 && quotaErrRegex.containsMatchIn(errTxt)
                                if (isQuota) {
                                    markCooldown(fileId, QUOTA_COOLDOWN_MS)
                                } else {
                                    val renewed = fetchReadonlyTokenSync(sampleId, forceRefresh = true)
                                    if (renewed.startsWith("Bearer ") && renewed != authHdr) {
                                        r.close()
                                        authHdr = renewed
                                        r = executeHttp1(buildCleanDirectReq(origReq, authHdr, rangeHdr))
                                    }
                                }
                            }
                            if (r.code == 200 || r.code == 206) {
                                return@reopen r to false
                            }
                            val coolMs = if (r.code == 429 || r.code >= 500) TRANSIENT_COOLDOWN_MS else QUOTA_COOLDOWN_MS
                            if (r.code == 403 || r.code == 404 || r.code == 429 || r.code >= 500) {
                                markCooldown(fileId, coolMs)
                            }
                            r.close()
                        } catch (_: IOException) {
                            if (outerCall.isCanceled()) return@reopen null
                            markCooldown(fileId, TRANSIENT_COOLDOWN_MS)
                        }
                    }

                    // Worker fallback (or native worker stream) with uncapped_window=1
                    if (startedOnWorker && isWorkerStream) {
                        return@reopen try {
                            val wr = executeHttp1(buildCleanWorkerReq(origReq, null, rangeHdr))
                            if (wr.code == 200 || wr.code == 206) wr to true else { wr.close(); null }
                        } catch (_: IOException) {
                            null
                        }
                    }
                    if (route != null) {
                        return@reopen try {
                            val wr = executeHttp1(buildCleanWorkerReq(origReq, buildWorkerUrl(route), rangeHdr))
                            if (wr.code == 200 || wr.code == 206) wr to true else { wr.close(); null }
                        } catch (_: IOException) {
                            null
                        }
                    }
                    if (isGoogleUserContent) {
                        return@reopen try {
                            val gr = executeHttp1(buildCleanDirectReq(origReq, "", rangeHdr))
                            if (gr.code == 200 || gr.code == 206) gr to false else { gr.close(); null }
                        } catch (_: IOException) {
                            null
                        }
                    }
                    null
                }

                val resumingBody = ResumingResponseBody(
                    mediaType = mediaType,
                    declaredLength = expectedLen,
                    initialResp = initialResp,
                    initialStart = startOffset,
                    targetEnd = targetEnd,
                    initialOnWorker = startedOnWorker,
                    outerCall = outerCall,
                    reopen = reopen,
                )

                val outBuilder = initialResp.newBuilder().body(resumingBody)
                    .removeHeader("Transfer-Encoding")
                if (expectedLen > 0L) {
                    outBuilder.header("Content-Length", expectedLen.toString())
                }
                if (initialResp.code == 206 && targetEnd >= startOffset && totalSize > 0L && crEnd < targetEnd) {
                    outBuilder.header("Content-Range", "bytes $startOffset-$targetEnd/$totalSize")
                }
                return outBuilder.build()
            }

            if (isWorkerStream) {
                val cleanWorkerReq = buildCleanWorkerReq(origReq, null, null)
                var wResp = executeHttp1(cleanWorkerReq)
                if (wResp.code == 429 || wResp.code in 500..504) {
                    wResp.close()
                    try { Thread.sleep(300L) } catch (_: InterruptedException) {}
                    wResp = executeHttp1(cleanWorkerReq)
                }
                return@Interceptor wrapResumingIfNeeded(wResp, startedOnWorker = true)
            }

            val now = System.currentTimeMillis()
            if (isGoogleApis && route != null && (quotaBlockedUntilMs[fileId] ?: 0L) > now) {
                return@Interceptor wrapResumingIfNeeded(proceedWorkerFallback(route), startedOnWorker = true)
            }

            val sampleId = route?.itemId ?: lastSampleItemId
            val freshAuth = if (isGoogleApis) {
                fetchReadonlyTokenSync(sampleId, forceRefresh = false)
                    .ifBlank { origReq.header("Authorization").orEmpty() }
            } else {
                ""
            }

            val firstReq = buildCleanDirectReq(origReq, freshAuth)
            var resp: Response = try {
                executeHttp1(firstReq)
            } catch (ioe: IOException) {
                if (route != null && !outerCall.isCanceled()) {
                    markCooldown(fileId, TRANSIENT_COOLDOWN_MS)
                    return@Interceptor wrapResumingIfNeeded(proceedWorkerFallback(route), startedOnWorker = true)
                }
                throw ioe
            }

            if (isGoogleApis && resp.code == 401) {
                val renewed = fetchReadonlyTokenSync(sampleId, forceRefresh = true)
                if (renewed.startsWith("Bearer ")) {
                    resp.close()
                    resp = try {
                        executeHttp1(buildCleanDirectReq(origReq, renewed))
                    } catch (ioe: IOException) {
                        if (route != null && !outerCall.isCanceled()) {
                            markCooldown(fileId, TRANSIENT_COOLDOWN_MS)
                            return@Interceptor wrapResumingIfNeeded(proceedWorkerFallback(route), startedOnWorker = true)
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
                            executeHttp1(buildCleanDirectReq(origReq, renewed))
                        } catch (ioe: IOException) {
                            if (route != null && !outerCall.isCanceled()) {
                                markCooldown(fileId, TRANSIENT_COOLDOWN_MS)
                                return@Interceptor wrapResumingIfNeeded(proceedWorkerFallback(route), startedOnWorker = true)
                            }
                            throw ioe
                        }
                    }
                } else {
                    markCooldown(fileId, QUOTA_COOLDOWN_MS)
                }
            }

            if (route != null && (resp.code == 401 || resp.code == 403 || resp.code == 404 || resp.code == 429 || resp.code >= 500)) {
                val alreadyQuota = (quotaBlockedUntilMs[fileId] ?: 0L) > System.currentTimeMillis()
                if (!alreadyQuota) markCooldown(fileId, TRANSIENT_COOLDOWN_MS)
                resp.close()
                return@Interceptor wrapResumingIfNeeded(proceedWorkerFallback(route), startedOnWorker = true)
            }

            if (route == null && (resp.code == 429 || resp.code in 500..504)) {
                resp.close()
                try { Thread.sleep(250L) } catch (_: InterruptedException) {}
                resp = executeHttp1(firstReq)
            }

            wrapResumingIfNeeded(resp, startedOnWorker = false)
        }
    }

    /**
     * Zero-copy Okio ResponseBody that transparently resumes Range requests after mid-stream TCP drops,
     * unexpected EOF, or truncated HTTP 206 windows without bubbling ERROR_CODE_IO_UNSPECIFIED (2000) to ExoPlayer.
     */
    private class ResumingResponseBody(
        private val mediaType: MediaType?,
        private val declaredLength: Long,
        initialResp: Response,
        initialStart: Long,
        private val targetEnd: Long,
        initialOnWorker: Boolean,
        private val outerCall: Call,
        private val reopen: (Long, Boolean) -> Pair<Response, Boolean>?,
    ) : ResponseBody() {
        private val lock = Any()
        @Volatile private var closed = false
        private var currentResp: Response? = initialResp
        private var currentSource: BufferedSource? = initialResp.body?.source()
        private var nextOffset: Long = initialStart
        private var onWorker: Boolean = initialOnWorker
        private var bytesSinceRetry: Long = 0L
        private var consecutiveFailures: Int = 0

        private val resumingSource = object : Source {
            override fun read(sink: Buffer, byteCount: Long): Long {
                if (byteCount == 0L) return 0L
                while (true) {
                    if (closed || outerCall.isCanceled()) throw IOException("Canceled")
                    if (targetEnd >= 0L && nextOffset > targetEnd) return -1L

                    val src = synchronized(lock) { currentSource }
                    if (src != null) {
                        val toRead = if (targetEnd >= 0L) minOf(byteCount, targetEnd - nextOffset + 1L) else byteCount
                        try {
                            val n = src.read(sink, toRead)
                            if (n > 0L) {
                                nextOffset += n
                                bytesSinceRetry += n
                                if (bytesSinceRetry >= RESUME_PROGRESS_RESET_BYTES) {
                                    consecutiveFailures = 0
                                }
                                return n
                            }
                            if (n == -1L) {
                                if (targetEnd < 0L || nextOffset > targetEnd) {
                                    return -1L
                                }
                                // Truncated 206 or premature EOF — seamlessly fetch next byte range
                                val cleanChunk = bytesSinceRetry >= RESUME_PROGRESS_RESET_BYTES
                                closeCurrentResp()
                                if (!tryReopen(immediateTruncated = cleanChunk)) {
                                    throw IOException("Unexpected EOF at byte $nextOffset/${targetEnd + 1L}")
                                }
                                continue
                            }
                        } catch (ioe: IOException) {
                            closeCurrentResp()
                            if (closed || outerCall.isCanceled()) throw ioe
                            if (!tryReopen(immediateTruncated = false)) {
                                throw ioe
                            }
                            continue
                        }
                    } else {
                        if (!tryReopen(immediateTruncated = false)) {
                            throw IOException("Unable to resume stream at byte $nextOffset")
                        }
                    }
                }
            }

            override fun timeout(): Timeout = synchronized(lock) { currentSource?.timeout() ?: Timeout.NONE }

            override fun close() {
                closed = true
                closeCurrentResp()
            }
        }

        private val buffered: BufferedSource by lazy { resumingSource.buffer() }

        private fun closeCurrentResp() {
            val r = synchronized(lock) {
                val old = currentResp
                currentResp = null
                currentSource = null
                old
            }
            runCatching { r?.close() }
        }

        private fun tryReopen(immediateTruncated: Boolean): Boolean {
            // Immediate continuation for a cleanly truncated HTTP 206 window shouldn't sleep or penalize retry budget
            var attempts = if (immediateTruncated) 0 else consecutiveFailures
            while (attempts < MAX_RESUME_RETRIES) {
                if (closed || outerCall.isCanceled()) return false
                if (!immediateTruncated || attempts > 0) {
                    val delayMs = minOf(3500L, 250L * (1L shl minOf(attempts, 4)))
                    try { Thread.sleep(delayMs) } catch (_: InterruptedException) { return false }
                }
                if (closed || outerCall.isCanceled()) return false

                // After 1 direct failure mid-stream, switch remainder to Worker /stream/
                val preferWorker = onWorker || (!immediateTruncated && attempts >= 1)
                val opened = reopen(nextOffset, preferWorker)
                if (opened != null) {
                    val (newResp, usedWorker) = opened
                    val crRaw = newResp.header("Content-Range")?.trim().orEmpty()
                    val crMatch = contentRangeRegex.matchEntire(crRaw)
                    val newStart = crMatch?.groupValues?.get(1)?.toLongOrNull() ?: if (newResp.code == 200) 0L else -1L
                    val newSrc = newResp.body?.source()
                    if (newSrc != null && newStart in 0L..nextOffset) {
                        val skipBytes = nextOffset - newStart
                        if (skipBytes == 0L || skipBytes <= 1_048_576L) {
                            val skipOk = if (skipBytes > 0L) {
                                runCatching { newSrc.skip(skipBytes); true }.getOrDefault(false)
                            } else true
                            if (skipOk) {
                                synchronized(lock) {
                                    if (closed) {
                                        runCatching { newResp.close() }
                                        return false
                                    }
                                    currentResp = newResp
                                    currentSource = newSrc
                                    onWorker = usedWorker
                                    bytesSinceRetry = 0L
                                    if (!immediateTruncated) consecutiveFailures = attempts + 1
                                }
                                return true
                            }
                        }
                    }
                    runCatching { newResp.close() }
                }
                attempts++
                consecutiveFailures = attempts
            }
            return false
        }

        override fun contentType(): MediaType? = mediaType
        override fun contentLength(): Long = declaredLength
        override fun source(): BufferedSource = buffered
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
            !swCodecSuffixRegex.containsMatchIn(n) &&
            !n.contains(".software")
    }

    private fun deviceSignature(): String =
        "${Build.HARDWARE} ${Build.BOARD} ${Build.MODEL} ${Build.DEVICE} ${Build.PRODUCT} ${Build.BRAND} ${Build.MANUFACTURER}"

    // Used for poster-as-backdrop UI memory saving only (NOT for hiding 4K on capable hardware-decoding TVs).
    private fun isLowPowerTv(): Boolean {
        val heapMb = Runtime.getRuntime().maxMemory() / (1024L * 1024L)
        return weak1080pOnlyRegex.containsMatchIn(deviceSignature()) || heapMb < 256L || Build.VERSION.SDK_INT < 29
    }

    // Only block 4K on confirmed 1080p-only legacy TV chips/models; let MediaCodecList decide for all other devices.
    private fun is4kBlockedDevice(): Boolean = weak1080pOnlyRegex.containsMatchIn(deviceSignature())

    private fun deviceSupportsHardwareCodec(mime: String, require4k: Boolean): Boolean = runCatching {
        val list = MediaCodecList(MediaCodecList.REGULAR_CODECS)
        list.codecInfos.any { info ->
            if (info.isEncoder) return@any false
            val isHw = if (Build.VERSION.SDK_INT >= 29) {
                !info.isSoftwareOnly && isHardwareCodecName(info.name)
            } else {
                isHardwareCodecName(info.name)
            }
            if (!isHw) return@any false
            if (info.supportedTypes.none { it.equals(mime, ignoreCase = true) }) return@any false
            if (!require4k) return@any true
            val caps = info.getCapabilitiesForType(mime)?.videoCapabilities ?: return@any false
            caps.isSizeSupported(3840, 2160) ||
                (caps.supportedWidths.upper >= 3840 && caps.supportedHeights.upper >= 2160)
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

    private fun inferSmartTags(title: String): List<String> {
        val hay = title
        return smartTagRules.mapNotNull { (tag, rx) -> if (rx.containsMatchIn(hay)) tag else null }
    }

    private fun itemAllTags(rawGenres: String?, title: String, filePath: String = ""): List<String> {
        val base = parseGenres(rawGenres).filterNot {
            val l = it.trim().lowercase()
            l == "nsfw" || l == "18+" || l == "adult"
        }.toMutableList()
        val seen = base.map { it.lowercase() }.toMutableSet()
        for (t in inferSmartTags(title)) {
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
        val perRowLimit = if (lowPower) 60 else Int.MAX_VALUE
        // Surface 100% of catalog movies & shows on Home (NSFW left completely untouched below)
        if (movies.isNotEmpty()) {
            lists.add(HomePageList("All Movies (${movies.size})", movies.map { toMovieCard(it) }))
        }
        if (seriesMap.isNotEmpty()) {
            lists.add(HomePageList("TV Series (${seriesMap.size})", seriesMap.map { (name, eps) -> toSeriesCard(name, eps) }))
        }

        val uhdMovies = movies.filter { m ->
            val fpClean = m.filePath.replace(fourKHubRegex, "")
            is4kSourceFile(fpClean, m.uhdH264FileId.isNotBlank() || m.uhdHevcFileId.isNotBlank())
        }
        if (uhdMovies.isNotEmpty()) {
            lists.add(HomePageList("4K Ultra HD (${uhdMovies.size})", uhdMovies.take(perRowLimit).map { toMovieCard(it) }))
        }

        // Show ALL real catalog tags (no 8-row cap, no min-3 hiding) so every title is discoverable by tag.
        val tagBuckets = linkedMapOf<String, LinkedHashMap<String, SearchResponse>>()
        val tagDisplayNames = linkedMapOf<String, String>()
        val priorityTags = listOf(
            "Marvel", "DC", "Star Wars", "Wizarding World", "Fast & Furious", "John Wick",
            "South Indian", "Bollywood", "Hollywood", "K-Drama", "Anime", "Cartoon", "Animation",
            "Action", "Adventure", "Sci-Fi", "Thriller", "Crime", "Mystery",
            "Horror", "Comedy", "Drama", "Romance", "Fantasy", "Family",
            "History", "Biography", "Sport", "War", "Documentary", "Musical"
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
        for (key in orderedKeys) {
            val allCards = tagBuckets[key]?.values?.toList().orEmpty()
            if (allCards.isEmpty()) continue
            val label = tagDisplayNames[key] ?: key
            lists.add(HomePageList("$label (${allCards.size})", allCards.take(perRowLimit)))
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
                lists.add(HomePageList("NSFW (${nsfwCards.size})", nsfwCards))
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
        val is4kSource = is4kSourceFile(fpClean, has4kHevc || has4kH264)
        val hasOpt = item.optFileId.isNotBlank() &&
            item.optFileId != item.gdriveFileId &&
            item.optFileId != item.uhdH264FileId &&
            item.optFileId != item.uhdHevcFileId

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
                "https://content.googleapis.com/drive/v3/files/$fileId?alt=media&supportsAllDrives=true"
            } else {
                "$mainUrl/stream/${item.id}?variant=$variant&uncapped_window=1"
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

        // Hardware 4K gating: only block confirmed 1080p-only chips (TCL 32S6500S / RTD2841 / old Fire TV Sticks).
        // For all other devices (including Android 9 / 1.5-2GB 4K TVs), trust MediaCodecList hardware decoder caps.
        val blocked4k = is4kBlockedDevice()
        val supports4kHevc = !blocked4k && deviceSupportsHardwareCodec("video/hevc", require4k = true)
        val supports4kH264 = !blocked4k && deviceSupportsHardwareCodec("video/avc", require4k = true)
        val supports4kAv1 = !blocked4k && deviceSupportsHardwareCodec("video/av01", require4k = true)
        val supports4kVp9 = !blocked4k && deviceSupportsHardwareCodec("video/x-vnd.on2.vp9", require4k = true)

        val isOrigAv1 = av1Regex.containsMatchIn(fpClean)
        val isOrigVp9 = vp9Regex.containsMatchIn(fpClean)
        val isOrigHevc = hevcRegex.containsMatchIn(fpClean) && !isOrigAv1 && !isOrigVp9
        val isOrigH264 = h264Regex.containsMatchIn(fpClean) && !isOrigHevc && !isOrigAv1 && !isOrigVp9

        var emitted = false

        // 1) Emit exactly ONE best 4K stream matched to this device's hardware decoder (HEVC preferred for top-end 4K TVs).
        // Note: optimize_media.py skips creating a duplicate 4K-HEVC MP4 when the original MKV is already HEVC,
        // so prefer 4K HEVC Original over 4K H.264 on HEVC-capable 4K devices!
        if (supports4kHevc && has4kHevc) {
            emitDirectOrProxy("J Cinema • 4K HEVC", item.uhdHevcFileId, "4k_hevc", Qualities.P2160.value)
            emitted = true
        } else if (supports4kHevc && is4kSource && isOrigHevc && item.gdriveFileId.isNotBlank()) {
            emitDirectOrProxy("J Cinema • 4K HEVC Original", item.gdriveFileId, "original", Qualities.P2160.value)
            emitted = true
        } else if (supports4kAv1 && is4kSource && isOrigAv1 && item.gdriveFileId.isNotBlank()) {
            emitDirectOrProxy("J Cinema • 4K AV1 Original", item.gdriveFileId, "original", Qualities.P2160.value)
            emitted = true
        } else if (supports4kVp9 && is4kSource && isOrigVp9 && item.gdriveFileId.isNotBlank()) {
            emitDirectOrProxy("J Cinema • 4K VP9 Original", item.gdriveFileId, "original", Qualities.P2160.value)
            emitted = true
        } else if (supports4kH264 && has4kH264) {
            emitDirectOrProxy("J Cinema • 4K H.264", item.uhdH264FileId, "4k_h264", Qualities.P2160.value)
            emitted = true
        } else if (!blocked4k && is4kSource && item.gdriveFileId.isNotBlank() &&
            ((supports4kHevc && !isOrigAv1 && !isOrigVp9) || (supports4kH264 && isOrigH264))
        ) {
            emitDirectOrProxy("J Cinema • 4K Original", item.gdriveFileId, "original", Qualities.P2160.value)
            emitted = true
        }

        // 2) Only emit 1080p FastStart MP4 when a real optimized 1080p file exists.
        // Never label an unoptimized 4K, 720p, 480p, or unknown file as fake 1080p!
        if (hasOpt) {
            emitDirectOrProxy("J Cinema • 1080p MP4", item.optFileId, "opt", Qualities.P1080.value)
            emitted = true
        } else if (item.gdriveFileId.isNotBlank() && !emitted) {
            val (actualLabel, actualQuality) = detectActualQuality(fpClean, has4kHevc || has4kH264)
            val codecTag = when {
                isOrigHevc -> " HEVC"
                isOrigAv1 -> " AV1"
                isOrigVp9 -> " VP9"
                isOrigH264 -> " H.264"
                else -> ""
            }
            val displayLabel = if (actualLabel == "Original") {
                "J Cinema • Original$codecTag"
            } else {
                "J Cinema • $actualLabel$codecTag Original"
            }
            emitDirectOrProxy(displayLabel, item.gdriveFileId, "original", actualQuality)
            emitted = true
        }

        return emitted
    }
}
