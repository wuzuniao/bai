package uts.wz.tts

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaMetadata
import android.media.MediaPlayer
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.speech.tts.Voice
import io.dcloud.uts.UTSAndroid
import java.io.File
import java.security.MessageDigest
import java.util.Locale

/**
 * Android 端听书 TTS 原生实现（Kotlin 混编，wz-tts 插件内部使用）
 * --------------------------------------------------------------------------
 * - 系统 TextToSpeech + 内部原生队列（逐段串行，队列不依赖 JS 回喂）；
 * - **本地音频文件缓存**：每段文本按「文本 + 语速 + 音调」SHA-256 键落盘
 *   `cacheDir/wz_tts_cache/<key>.wav`（TextToSpeech.synthesizeToFile 合成）；
 *   同一段内容再次播放直接 MediaPlayer 播放缓存文件，不重复合成；
 *   缓存容量上限 32MB / 300 个文件，超出按最近修改时间淘汰最旧文件；
 * - 前台服务（mediaPlayback）+ 通知 + MediaSession + 音频焦点：锁屏/后台持续播报；
 * - 通知/音频焦点丢失/服务被系统回收时记录 stoppedAtMs/stopReason 并回传 nativeStop 事件；
 * - 文件播放无逐字回调，字级进度由页面按文本估算兜底（与鸿蒙等无 range 引擎同口径）；
 *   合成/写缓存失败时回退系统直接播报（无缓存，保留 start/range 回调），避免整段无法播放；
 * - enqueue 第 4 参 mode：0=听书（合成落盘缓存；播放中后台预合成队列下一段，播完命中缓存续播），
 *   1=短文本（先系统直接播报，播完/中断后静默合成写缓存；再次播放命中缓存直接播文件，不请求合成）；
 * - 事件串协议见插件根 index.uts；所有状态变更/事件派发在主线程串行执行。
 */
object TtsNative {

    private data class Segment(val id: String, val text: String, val title: String, val stream: Boolean)
    private data class PrefetchTask(val segId: String, val text: String, val tmp: File, val cache: File, val utteranceId: String)
    private data class CacheWriteTask(val utteranceId: String, val tmp: File, val cache: File)

    private const val NOTIFY_PERMISSION_REQUEST = 1002
    // 用字面量而非 Manifest.permission.POST_NOTIFICATIONS：HBuilderX 自带 android.jar 可能低于 API 33
    private const val PERMISSION_POST_NOTIFICATIONS = "android.permission.POST_NOTIFICATIONS"
    private const val CACHE_DIR_NAME = "wz_tts_cache"
    private const val CACHE_MAX_BYTES = 32L * 1024L * 1024L
    private const val CACHE_MAX_FILES = 300

    private val main = Handler(Looper.getMainLooper())

    private var listener: ((String) -> Unit)? = null
    private var appCtx: Context? = null
    private var cacheDir: File? = null
    private var tts: TextToSpeech? = null
    private var ttsReady = false
    private var initInFlight = false
    private var rateValue = 1.0f
    private var pitchValue = 1.0f
    /** 用户选定的朗读音色（Voice.name；空串=系统默认中文音色） */
    private var preferredVoiceId = ""
    /** 查询音色请求挂起中（引擎初始化完成后补发 voices 事件） */
    private var voicesRequested = false
    private var notificationPermissionRequested = false

    private val queue = ArrayDeque<Segment>()
    private var current: Segment? = null
    private var currentId = ""
    private var status = "idle"
    private var rangeStart = 0
    private var rangeEnd = 0
    private var stoppedAtMs = 0L
    private var stopReason = ""
    private var bookTitle = ""
    private var chapterTitle = ""
    private var backgroundActive = false
    private var audioFocusRequest: AudioFocusRequest? = null
    private var focusListener: AudioManager.OnAudioFocusChangeListener? = null

    /** 当前正在播放的 MediaPlayer（内容为合成缓存文件） */
    private var player: MediaPlayer? = null
    /** true 表示当前段走「合成到文件」阶段，false 且 directMode=false 时不做任何推进 */
    private var synthMode = false
    /** 合成/写缓存失败后的直接播报回退（无缓存，但保留 start/range 回调与正常播报） */
    private var directMode = false
    private var pendingTmpFile: File? = null
    private var pendingCacheFile: File? = null
    /** 后台预合成任务（队列下一段，播放中预取） */
    private var prefetch: PrefetchTask? = null
    private var prefetchSeq = 0
    /** 当前段命中在途预合成：等预合成完成后直接播放 */
    private var waitingPrefetch = false

    /** 短文本（流式段）先播后缓存：播完/中断后静默合成写缓存文件（独立 utteranceId 前缀 __cw_，不播报不发事件） */
    private var cacheWrite: CacheWriteTask? = null
    private var cacheWriteSeq = 0
    private var pendingCacheWriteText = ""

    private fun emit(event: String) {
        val l = listener ?: return
        main.post { l.invoke(event) }
    }

    private fun nowMs(): Long = System.currentTimeMillis()

    fun setListener(callback: (String) -> Unit) {
        listener = callback
    }

    private fun requestNotificationPermission(ctx: Context) {
        if (Build.VERSION.SDK_INT < 33) {
            return
        }
        try {
            val activity = UTSAndroid.getUniActivity()
            if (activity != null && activity.checkSelfPermission(PERMISSION_POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                activity.requestPermissions(arrayOf(PERMISSION_POST_NOTIFICATIONS), NOTIFY_PERMISSION_REQUEST)
            }
        } catch (e: Exception) {
            // 权限申请失败不影响前台服务运行（仅通知不展示）
        }
    }

    /** 缓存键：文本 + 音色 + 语速 + 音调（任一变化需分别缓存），SHA-256 十六进制 */
    private fun cacheKey(text: String): String {
        try {
            val md = MessageDigest.getInstance("SHA-256")
            val raw = "v2|" + preferredVoiceId + "|" + rateValue + "|" + pitchValue + "|" + text
            val bytes = md.digest(raw.toByteArray(Charsets.UTF_8))
            val sb = StringBuilder()
            for (b in bytes) {
                sb.append(String.format("%02x", b))
            }
            return sb.toString()
        } catch (e: Exception) {
            return "k_" + text.hashCode().toString() + "_" + text.length.toString()
        }
    }

    private fun ensureCacheDir(ctx: Context): File {
        val existing = cacheDir
        if (existing != null && existing.exists()) {
            return existing
        }
        val dir = File(ctx.cacheDir, CACHE_DIR_NAME)
        try {
            dir.mkdirs()
        } catch (e: Exception) {
        }
        cacheDir = dir
        return dir
    }

    /** 缓存容量治理：超出文件数/总字节上限时按最后修改时间删除最旧缓存（不删当前正在使用的文件） */
    private fun cleanupCache(keep: File?) {
        val dir = cacheDir ?: return
        try {
            val all = dir.listFiles() ?: return
            val files = ArrayList<File>()
            var total = 0L
            for (f in all) {
                if (f.isFile && f.name.endsWith(".wav") && !f.name.contains(".tmp.")) {
                    files.add(f)
                    total += f.length()
                }
            }
            var count = files.size
            if (count <= CACHE_MAX_FILES && total <= CACHE_MAX_BYTES) {
                return
            }
            val sorted = files.sortedBy { it.lastModified() }
            for (f in sorted) {
                if (count <= CACHE_MAX_FILES && total <= CACHE_MAX_BYTES) {
                    break
                }
                if (keep != null && f.absolutePath == keep.absolutePath) {
                    continue
                }
                val len = f.length()
                if (f.delete()) {
                    count--
                    total -= len
                }
            }
        } catch (e: Exception) {
        }
    }

    // UTS 侧 number 编译为 Kotlin Number，混编入口须收 Number 再转浮点
    fun startEngine(rate: Number, pitch: Number) {
        val rateValueIn = rate.toDouble()
        val pitchValueIn = pitch.toDouble()
        main.post {
            if (rateValueIn > 0) {
                rateValue = rateValueIn.toFloat()
            }
            if (pitchValueIn > 0) {
                pitchValue = pitchValueIn.toFloat()
            }
            if (tts != null) {
                try {
                    tts?.setSpeechRate(rateValue)
                    tts?.setPitch(pitchValue)
                } catch (e: Exception) {
                }
                return@post
            }
            ensureEngine()
        }
    }

    /** 创建并初始化系统 TTS 引擎（查询音色与播报共用；通知权限延后到实际起播时申请） */
    private fun ensureEngine() {
        val ctx = UTSAndroid.getAppContext()
        if (ctx == null) {
            status = "error"
            stopReason = "nocontext"
            emit("initfail|nocontext")
            if (voicesRequested) {
                voicesRequested = false
                emit("voices|")
            }
            return
        }
        appCtx = ctx.applicationContext
        ensureCacheDir(ctx.applicationContext)
        initInFlight = true
        try {
            tts = TextToSpeech(ctx.applicationContext, TextToSpeech.OnInitListener { initStatus ->
                main.post { handleInit(initStatus) }
            })
        } catch (e: Exception) {
            initInFlight = false
            status = "error"
            stopReason = "create_failed"
            emit("initfail|create_failed")
            if (voicesRequested) {
                voicesRequested = false
                emit("voices|")
            }
        }
    }

    private fun handleInit(initStatus: Int) {
        initInFlight = false
        val t = tts
        if (initStatus != TextToSpeech.SUCCESS || t == null) {
            status = "error"
            stopReason = "init_failed"
            emit("initfail|init_failed")
            try {
                t?.shutdown()
            } catch (e: Exception) {
            }
            tts = null
            ttsReady = false
            if (voicesRequested) {
                voicesRequested = false
                emit("voices|")
            }
            return
        }
        try {
            val attrs = AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                .build()
            t.setAudioAttributes(attrs)
        } catch (e: Exception) {
            // 音频属性设置失败保持引擎默认属性
        }
        try {
            t.setSpeechRate(rateValue)
            t.setPitch(pitchValue)
        } catch (e: Exception) {
        }
        t.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
            override fun onStart(utteranceId: String?) {
                val id = utteranceId ?: return
                main.post {
                    // 合成到文件阶段不派发 start；直接播报回退在真正开播时派发
                    if (!directMode || id != currentId) {
                        return@post
                    }
                    rangeStart = 0
                    rangeEnd = 0
                    emit("start|$id")
                }
            }

            override fun onRangeStart(utteranceId: String?, start: Int, end: Int, frame: Int) {
                val id = utteranceId ?: return
                main.post {
                    if (!directMode || id != currentId) {
                        return@post
                    }
                    if (start < 0 || end < start) {
                        return@post
                    }
                    rangeStart = start
                    rangeEnd = end
                    emit("range|$id|$start|$end")
                }
            }

            override fun onDone(utteranceId: String?) {
                val id = utteranceId ?: return
                main.post {
                    val cw = cacheWrite
                    if (cw != null && id == cw.utteranceId) {
                        handleCacheWriteDone(cw)
                        return@post
                    }
                    val pf = prefetch
                    if (pf != null && id == pf.utteranceId) {
                        handlePrefetchDone(pf)
                        return@post
                    }
                    if (directMode && id == currentId) {
                        directMode = false
                        val finished = current
                        emit("done|$id")
                        releasePlayer()
                        current = null
                        currentId = ""
                        rangeStart = 0
                        rangeEnd = 0
                        if (queue.isNotEmpty()) {
                            startNext()
                        } else {
                            finishDrained()
                        }
                        // 短文本播完：后台静默合成写缓存（再次点击命中缓存直接播）
                        if (finished != null && finished.stream) {
                            requestStreamCacheWrite(finished.text)
                        }
                        return@post
                    }
                    // 仅处理合成到文件完成：文件落盘成功后转为播放，失败回退直接播报
                    if (!synthMode || id != currentId) {
                        return@post
                    }
                    synthMode = false
                    val tmp = pendingTmpFile
                    val cache = pendingCacheFile
                    pendingTmpFile = null
                    pendingCacheFile = null
                    if (tmp == null || cache == null || !tmp.exists() || tmp.length() <= 44L) {
                        if (tmp != null) {
                            try {
                                tmp.delete()
                            } catch (e: Exception) {
                            }
                        }
                        fallbackDirectSpeak()
                        return@post
                    }
                    try {
                        if (cache.exists()) {
                            cache.delete()
                        }
                        val renamed = tmp.renameTo(cache)
                        if (!renamed) {
                            tmp.copyTo(cache, true)
                            tmp.delete()
                        }
                        cache.setLastModified(System.currentTimeMillis())
                    } catch (e: Exception) {
                        try {
                            tmp.delete()
                        } catch (e2: Exception) {
                        }
                        fallbackDirectSpeak()
                        return@post
                    }
                    val keep = cache
                    Thread {
                        cleanupCache(keep)
                    }.start()
                    playFile(cache)
                    schedulePrefetch()
                }
            }

            override fun onError(utteranceId: String?, errorCode: Int) {
                val id = utteranceId ?: return
                handleUtteranceError(id, "tts_$errorCode")
            }

            @Deprecated("Deprecated in Java")
            override fun onError(utteranceId: String?) {
                val id = utteranceId ?: return
                handleUtteranceError(id, "tts_error")
            }

            override fun onStop(utteranceId: String?, interrupted: Boolean) {
                // 主动停止/切段清队列由 stopLocked/stopFromNative 清理，此处不推进队列
            }
        })
        val lang = try {
            t.setLanguage(Locale.SIMPLIFIED_CHINESE)
        } catch (e: Exception) {
            TextToSpeech.LANG_NOT_SUPPORTED
        }
        if (lang == TextToSpeech.LANG_MISSING_DATA || lang == TextToSpeech.LANG_NOT_SUPPORTED) {
            ttsReady = false
            status = "error"
            stopReason = "langmissing"
            emit("langmissing|$lang")
            if (voicesRequested) {
                voicesRequested = false
                emit("voices|")
            }
            return
        }
        if (preferredVoiceId.isNotEmpty()) {
            applyPreferredVoice(t)
        }
        ttsReady = true
        status = if (current != null) "speaking" else "idle"
        emit("ready")
        if (voicesRequested) {
            voicesRequested = false
            emitVoices()
        }
        if (current == null && queue.isNotEmpty()) {
            startNext()
        }
    }

    private fun isChineseVoice(v: Voice): Boolean {
        val lang = try {
            v.locale.language
        } catch (e: Exception) {
            ""
        }
        return lang == "zh" || lang == "cmn"
    }

    private fun sanitizeVoiceField(value: String): String {
        return value.replace("\t", " ").replace("\n", " ").replace("\r", " ").trim()
    }

    private fun voiceLabelOf(v: Voice): String {
        val name = sanitizeVoiceField(v.name ?: "")
        val localeName = try {
            v.locale.displayName
        } catch (e: Exception) {
            v.locale.toString()
        }
        if (name.isEmpty()) {
            return sanitizeVoiceField(localeName)
        }
        return sanitizeVoiceField(localeName) + " · " + name
    }

    /** 回传当前端可用中文音色列表（行以 \n 分隔，每行 id\t显示名称；无可用音色回传空串） */
    private fun emitVoices() {
        val t = tts
        if (t == null || !ttsReady) {
            emit("voices|")
            return
        }
        val sb = StringBuilder()
        try {
            val voices = t.voices
            if (voices != null) {
                val list = ArrayList<Voice>()
                for (v in voices) {
                    if (isChineseVoice(v)) {
                        list.add(v)
                    }
                }
                list.sortWith(compareBy({ it.locale.toString() }, { it.name ?: "" }))
                val seen = HashSet<String>()
                for (v in list) {
                    val id = sanitizeVoiceField(v.name ?: "")
                    if (id.isEmpty() || !seen.add(id)) {
                        continue
                    }
                    if (sb.isNotEmpty()) {
                        sb.append('\n')
                    }
                    sb.append(id).append('\t').append(voiceLabelOf(v))
                }
            }
        } catch (e: Exception) {
        }
        emit("voices|" + sb.toString())
    }

    /** 应用选定音色到已就绪引擎；音色不可用时回落系统默认中文音色 */
    private fun applyPreferredVoice(t: TextToSpeech) {
        val id = preferredVoiceId
        if (id.isEmpty()) {
            try {
                t.setLanguage(Locale.SIMPLIFIED_CHINESE)
            } catch (e: Exception) {
            }
            return
        }
        try {
            val voices = t.voices
            if (voices != null) {
                for (v in voices) {
                    if ((v.name ?: "") == id && isChineseVoice(v)) {
                        val result = t.setVoice(v)
                        if (result == TextToSpeech.SUCCESS) {
                            return
                        }
                        break
                    }
                }
            }
        } catch (e: Exception) {
        }
        try {
            t.setLanguage(Locale.SIMPLIFIED_CHINESE)
        } catch (e: Exception) {
        }
    }

    fun setVoice(voiceId: String) {
        main.post {
            preferredVoiceId = voiceId
            val t = tts
            if (t != null && ttsReady) {
                applyPreferredVoice(t)
            }
        }
    }

    fun requestTtsVoices() {
        main.post {
            voicesRequested = true
            if (ttsReady && tts != null) {
                voicesRequested = false
                emitVoices()
                return@post
            }
            if (initInFlight) {
                return@post
            }
            if (tts != null) {
                // 初始化失败残留的引擎：先释放再重新创建
                try {
                    tts?.shutdown()
                } catch (e: Exception) {
                }
                tts = null
                ttsReady = false
            }
            ensureEngine()
        }
    }

    fun setMeta(bookTitleValue: String, chapterTitleValue: String) {
        main.post {
            bookTitle = bookTitleValue
            chapterTitle = chapterTitleValue
            if (backgroundActive) {
                val ctx = appCtx
                if (ctx != null) {
                    TtsForegroundService.update(ctx, bookTitle, chapterTitle)
                }
            }
        }
    }

    fun enqueue(id: String, text: String, title: String, mode: Number) {
        val stream = mode.toInt() == 1
        main.post {
            if (text.isEmpty()) {
                emit("done|$id")
                return@post
            }
            if (status == "stopped" || status == "error") {
                // 原生侧已因通知/中断/错误停止：等待页面同步状态并清理，不再续播
                return@post
            }
            queue.addLast(Segment(id, text, title, stream))
            if (!ttsReady) {
                return@post
            }
            if (current == null) {
                startNext()
            } else if (!backgroundActive) {
                startBackground()
            }
        }
    }

    /** 预合成完成：临时文件转正为缓存；若当前段正等它续播则直接起播并继续预取下一段 */
    private fun handlePrefetchDone(pf: PrefetchTask) {
        if (prefetch !== pf) {
            return
        }
        prefetch = null
        var ok = false
        val tmp = pf.tmp
        val cache = pf.cache
        try {
            if (tmp.exists() && tmp.length() > 44L) {
                if (cache.exists()) {
                    cache.delete()
                }
                if (!tmp.renameTo(cache)) {
                    tmp.copyTo(cache, true)
                    tmp.delete()
                }
                cache.setLastModified(System.currentTimeMillis())
                ok = true
            }
        } catch (e: Exception) {
            ok = false
        }
        if (!ok) {
            try {
                tmp.delete()
            } catch (e: Exception) {
            }
        }
        val waiting = waitingPrefetch && current != null && currentId == pf.segId
        if (!waiting) {
            return
        }
        waitingPrefetch = false
        if (ok) {
            playFile(cache)
            schedulePrefetch()
        } else {
            fallbackDirectSpeak()
        }
    }

    /** 短文本写缓存请求：登记待写文本，引擎空闲时串行合成落盘（不播报、不发事件） */
    private fun requestStreamCacheWrite(text: String) {
        if (text.isEmpty()) {
            return
        }
        val ctx = appCtx ?: return
        val dir = ensureCacheDir(ctx)
        val cacheFile = File(dir, cacheKey(text) + ".wav")
        if (cacheFile.exists() && cacheFile.length() > 44L) {
            return
        }
        pendingCacheWriteText = text
        pumpCacheWrite()
    }

    /** 空闲时消费待写缓存文本 */
    private fun pumpCacheWrite() {
        if (pendingCacheWriteText.isEmpty() || cacheWrite != null || prefetch != null) {
            return
        }
        if (synthMode || directMode || waitingPrefetch) {
            return
        }
        if (current != null) {
            return
        }
        if (!ttsReady) {
            return
        }
        startCacheWrite()
    }

    /** 启动一次静默合成写缓存（utteranceId 以 __cw_ 前缀，与播放/预取任务区分） */
    private fun startCacheWrite() {
        val text = pendingCacheWriteText
        if (text.isEmpty()) {
            return
        }
        pendingCacheWriteText = ""
        val t = tts ?: return
        val ctx = appCtx ?: return
        val dir = ensureCacheDir(ctx)
        val cacheFile = File(dir, cacheKey(text) + ".wav")
        if (cacheFile.exists() && cacheFile.length() > 44L) {
            return
        }
        cacheWriteSeq++
        val seq = cacheWriteSeq
        val utteranceId = "__cw_" + seq.toString()
        val tmp = File(dir, cacheFile.name + "." + seq.toString() + ".tmp.wav")
        val task = CacheWriteTask(utteranceId, tmp, cacheFile)
        cacheWrite = task
        val params = Bundle()
        params.putFloat(TextToSpeech.Engine.KEY_PARAM_VOLUME, 1.0f)
        val result = try {
            t.synthesizeToFile(text, params, tmp, utteranceId)
        } catch (e: Exception) {
            TextToSpeech.ERROR
        }
        if (result != TextToSpeech.SUCCESS) {
            cacheWrite = null
            try {
                tmp.delete()
            } catch (e: Exception) {
            }
        }
    }

    /** 静默写缓存完成：临时文件转正并治理缓存容量，随后继续消费队列中的待写文本 */
    private fun handleCacheWriteDone(cw: CacheWriteTask) {
        if (cacheWrite !== cw) {
            return
        }
        cacheWrite = null
        var ok = false
        try {
            if (cw.tmp.exists() && cw.tmp.length() > 44L) {
                if (cw.cache.exists()) {
                    cw.cache.delete()
                }
                if (!cw.tmp.renameTo(cw.cache)) {
                    cw.tmp.copyTo(cw.cache, true)
                    cw.tmp.delete()
                }
                cw.cache.setLastModified(System.currentTimeMillis())
                ok = true
            }
        } catch (e: Exception) {
            ok = false
        }
        if (!ok) {
            try {
                cw.tmp.delete()
            } catch (e: Exception) {
            }
        } else {
            Thread {
                cleanupCache(cw.cache)
            }.start()
        }
        pumpCacheWrite()
    }

    /** 预合成失败：清理临时文件并静默；若当前段正等它则回退系统直接播报 */
    private fun handlePrefetchError(pf: PrefetchTask) {
        if (prefetch !== pf) {
            return
        }
        prefetch = null
        try {
            pf.tmp.delete()
        } catch (e: Exception) {
        }
        val waiting = waitingPrefetch && current != null && currentId == pf.segId
        if (waiting) {
            waitingPrefetch = false
            fallbackDirectSpeak()
        }
    }

    /** 作废在途预合成（停止/出错/播完清理） */
    private fun cleanupPrefetch() {
        prefetchSeq++
        val pf = prefetch
        prefetch = null
        waitingPrefetch = false
        if (pf != null) {
            try {
                pf.tmp.delete()
            } catch (e: Exception) {
            }
        }
    }

    /** 文件段播放期间后台预合成队列下一段（当前段播完直接命中缓存续播）；流式段/已命中缓存不触发 */
    private fun schedulePrefetch() {
        if (prefetch != null || synthMode || directMode || waitingPrefetch) {
            return
        }
        if (current == null || status != "speaking" || !ttsReady) {
            return
        }
        val t = tts ?: return
        val ctx = appCtx ?: return
        val next = queue.firstOrNull() ?: return
        if (next.stream) {
            return
        }
        val dir = ensureCacheDir(ctx)
        val cacheFile = File(dir, cacheKey(next.text) + ".wav")
        if (cacheFile.exists() && cacheFile.length() > 44L) {
            return
        }
        prefetchSeq++
        val seq = prefetchSeq
        val utteranceId = "__pf_" + seq.toString() + "_" + next.id
        val tmp = File(dir, cacheFile.name + "." + seq.toString() + ".tmp.wav")
        val task = PrefetchTask(next.id, next.text, tmp, cacheFile, utteranceId)
        prefetch = task
        val params = Bundle()
        params.putFloat(TextToSpeech.Engine.KEY_PARAM_VOLUME, 1.0f)
        val result = try {
            t.synthesizeToFile(next.text, params, tmp, utteranceId)
        } catch (e: Exception) {
            TextToSpeech.ERROR
        }
        if (result != TextToSpeech.SUCCESS) {
            prefetch = null
            try {
                tmp.delete()
            } catch (e: Exception) {
            }
        }
    }

    /** 取下一段：命中缓存直接播放文件；未命中先 synthesizeToFile 合成落盘再播放并写缓存 */
    private fun startNext() {
        if (current != null) {
            return
        }
        if (queue.isEmpty()) {
            finishDrained()
            return
        }
        val ctx = appCtx
        val t = tts
        if (!ttsReady || ctx == null || t == null) {
            return
        }
        val seg = queue.removeFirst()
        current = seg
        currentId = seg.id
        synthMode = false
        directMode = false
        rangeStart = 0
        rangeEnd = 0
        status = "speaking"
        stoppedAtMs = 0L
        stopReason = ""
        waitingPrefetch = false
        if (seg.title.isNotEmpty()) {
            chapterTitle = seg.title
        }
        startBackground()
        requestAudioFocus()
        if (seg.stream) {
            // 短文本：命中缓存直接播放（再次点击读缓存）；未命中先直接播报，播完/中断后静默写缓存
            val dirStream = ensureCacheDir(ctx)
            val streamCache = File(dirStream, cacheKey(seg.text) + ".wav")
            if (streamCache.exists() && streamCache.length() > 44L) {
                try {
                    streamCache.setLastModified(System.currentTimeMillis())
                } catch (e: Exception) {
                }
                playFile(streamCache)
                schedulePrefetch()
                return
            }
            fallbackDirectSpeak()
            return
        }
        val dir = ensureCacheDir(ctx)
        val cacheFile = File(dir, cacheKey(seg.text) + ".wav")
        if (cacheFile.exists() && cacheFile.length() > 44L) {
            try {
                cacheFile.setLastModified(System.currentTimeMillis())
            } catch (e: Exception) {
            }
            playFile(cacheFile)
            schedulePrefetch()
            return
        }
        val inFlight = prefetch
        if (inFlight != null && inFlight.segId == seg.id && inFlight.cache.absolutePath == cacheFile.absolutePath) {
            // 上一段播放期间的预合成仍在途：等它完成后直接续播（失败回退直接播报）
            waitingPrefetch = true
            return
        }
        val tmp = File(dir, cacheFile.name + "." + seg.id + ".tmp.wav")
        try {
            if (tmp.exists()) {
                tmp.delete()
            }
        } catch (e: Exception) {
        }
        synthMode = true
        pendingTmpFile = tmp
        pendingCacheFile = cacheFile
        val params = Bundle()
        params.putFloat(TextToSpeech.Engine.KEY_PARAM_VOLUME, 1.0f)
        val result = try {
            t.synthesizeToFile(seg.text, params, tmp, seg.id)
        } catch (e: Exception) {
            TextToSpeech.ERROR
        }
        if (result != TextToSpeech.SUCCESS) {
            fallbackDirectSpeak()
        }
    }

    /** 合成/写缓存失败时的兜底：用系统 TTS 直接播报当前段（无缓存），保留 start/range 回调 */
    private fun fallbackDirectSpeak() {
        val seg = current ?: return
        val t = tts
        cleanupPendingSynth()
        directMode = false
        if (!ttsReady || t == null) {
            handleError("speak_failed")
            return
        }
        directMode = true
        val params = Bundle()
        params.putFloat(TextToSpeech.Engine.KEY_PARAM_VOLUME, 1.0f)
        val result = try {
            t.speak(seg.text, TextToSpeech.QUEUE_FLUSH, params, seg.id)
        } catch (e: Exception) {
            TextToSpeech.ERROR
        }
        if (result != TextToSpeech.SUCCESS) {
            handleError("speak_failed")
        }
    }

    /** 播放已合成/已缓存的 wav 文件（MediaPlayer），播放开始才派发 start 事件 */
    private fun playFile(file: File) {
        releasePlayer()
        val segId = currentId
        try {
            val mp = MediaPlayer()
            player = mp
            try {
                val attrs = AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
                mp.setAudioAttributes(attrs)
            } catch (e: Exception) {
            }
            mp.setDataSource(file.absolutePath)
            mp.setOnPreparedListener { inner ->
                main.post {
                    if (currentId != segId || player !== inner) {
                        try {
                            inner.release()
                        } catch (e: Exception) {
                        }
                        return@post
                    }
                    try {
                        inner.start()
                        rangeStart = 0
                        rangeEnd = 0
                        emit("start|$segId")
                    } catch (e: Exception) {
                        handleError("play_failed")
                    }
                }
            }
            mp.setOnCompletionListener { inner ->
                main.post {
                    if (currentId != segId || player !== inner) {
                        return@post
                    }
                    emit("done|$segId")
                    releasePlayer()
                    current = null
                    currentId = ""
                    rangeStart = 0
                    rangeEnd = 0
                    if (queue.isNotEmpty()) {
                        startNext()
                    } else {
                        finishDrained()
                    }
                }
            }
            mp.setOnErrorListener { _mp, _what, _extra ->
                main.post {
                    if (currentId == segId) {
                        handleError("play_failed")
                    }
                }
                true
            }
            mp.prepareAsync()
        } catch (e: Exception) {
            handleError("play_failed")
        }
    }

    private fun releasePlayer() {
        val p = player
        player = null
        if (p != null) {
            try {
                p.reset()
            } catch (e: Exception) {
            }
            try {
                p.release()
            } catch (e: Exception) {
            }
        }
    }

    private fun cleanupPendingSynth() {
        synthMode = false
        directMode = false
        pendingTmpFile?.let {
            try {
                it.delete()
            } catch (e: Exception) {
            }
        }
        pendingTmpFile = null
        pendingCacheFile = null
    }

    /** 合成失败不直接中止会话：回退系统直接播报（本段无缓存）；播放阶段错误按异常结束 */
    private fun handleUtteranceError(id: String, code: String) {
        main.post {
            val cw = cacheWrite
            if (cw != null && id == cw.utteranceId) {
                cacheWrite = null
                try {
                    cw.tmp.delete()
                } catch (e: Exception) {
                }
                pumpCacheWrite()
                return@post
            }
            val pf = prefetch
            if (pf != null && id == pf.utteranceId) {
                handlePrefetchError(pf)
                return@post
            }
            if (id != currentId) {
                return@post
            }
            if (synthMode) {
                fallbackDirectSpeak()
            } else {
                handleError(code)
            }
        }
    }

    private fun handleError(code: String) {
        val errId = currentId
        val t = tts
        releasePlayer()
        cleanupPendingSynth()
        cleanupPrefetch()
        queue.clear()
        current = null
        currentId = ""
        rangeStart = 0
        rangeEnd = 0
        status = "error"
        stoppedAtMs = nowMs()
        stopReason = code
        emit("error|$errId|$code")
        try {
            t?.stop()
        } catch (e: Exception) {
        }
        abandonAudioFocus()
        stopBackground(true)
    }

    private fun finishDrained() {
        releasePlayer()
        cleanupPendingSynth()
        cleanupPrefetch()
        current = null
        currentId = ""
        rangeStart = 0
        rangeEnd = 0
        status = "drained"
        stoppedAtMs = nowMs()
        stopReason = "complete"
        abandonAudioFocus()
        stopBackground(true)
        emit("drained")
        pumpCacheWrite()
    }

    private fun stopLocked() {
        val t = tts
        val seg = current
        val interruptedStream = seg != null && seg.stream && seg.id == currentId
        releasePlayer()
        cleanupPendingSynth()
        cleanupPrefetch()
        queue.clear()
        current = null
        currentId = ""
        rangeStart = 0
        rangeEnd = 0
        status = "idle"
        stoppedAtMs = 0L
        stopReason = ""
        try {
            t?.stop()
        } catch (e: Exception) {
        }
        abandonAudioFocus()
        stopBackground(true)
        // 短文本被中断（再次点击停止/切页）：仍写缓存（下次点击命中缓存）
        if (interruptedStream && seg != null) {
            requestStreamCacheWrite(seg.text)
        }
    }

    fun stopTts() {
        main.post {
            stopLocked()
        }
    }

    fun releaseTts() {
        main.post {
            stopLocked()
            val cw = cacheWrite
            cacheWrite = null
            pendingCacheWriteText = ""
            if (cw != null) {
                try {
                    cw.tmp.delete()
                } catch (e: Exception) {
                }
            }
            try {
                tts?.shutdown()
            } catch (e: Exception) {
            }
            tts = null
            ttsReady = false
            initInFlight = false
            voicesRequested = false
            // 不清 listener：页面重新注册 onTtsEvent 会同步替换（UTS 侧 eventListener 模块变量已更新），
            // 避免异步 post 的清空晚于新页注册把新回调抹掉
        }
    }

    fun getState(): String {
        return "$status|$currentId|$rangeStart|$rangeEnd|${queue.size}|$stoppedAtMs|$stopReason"
    }

    /** 通知“停止”动作 / 锁屏媒体控制：作为用户主动停止回传页面 */
    fun handleNotificationStop() {
        main.post {
            stopFromNative("user")
        }
    }

    /** 前台服务被系统回收（非页面主动停止）：按中断停止并回传 */
    fun handleServiceLost() {
        main.post {
            if (status == "speaking" || current != null) {
                stopFromNative("interrupted")
            }
        }
    }

    private fun stopFromNative(reason: String) {
        if (status != "speaking" && current == null) {
            return
        }
        val t = tts
        val seg = current
        val interruptedStream = seg != null && seg.stream && seg.id == currentId
        releasePlayer()
        cleanupPendingSynth()
        cleanupPrefetch()
        queue.clear()
        current = null
        currentId = ""
        rangeStart = 0
        rangeEnd = 0
        status = "stopped"
        stoppedAtMs = nowMs()
        stopReason = reason
        try {
            t?.stop()
        } catch (e: Exception) {
        }
        abandonAudioFocus()
        stopBackground(true)
        emit("nativeStop|$reason|$stoppedAtMs")
        if (interruptedStream && seg != null) {
            requestStreamCacheWrite(seg.text)
        }
    }

    private fun startBackground() {
        val ctx = appCtx ?: return
        if (!notificationPermissionRequested) {
            notificationPermissionRequested = true
            requestNotificationPermission(ctx)
        }
        if (backgroundActive) {
            TtsForegroundService.update(ctx, bookTitle, chapterTitle)
            return
        }
        backgroundActive = true
        try {
            TtsForegroundService.start(ctx, bookTitle, chapterTitle)
        } catch (e: Exception) {
            backgroundActive = false
        }
    }

    private fun stopBackground(suppressLost: Boolean) {
        val ctx = appCtx ?: return
        if (!backgroundActive) {
            return
        }
        backgroundActive = false
        try {
            TtsForegroundService.suppressLost = suppressLost
            ctx.stopService(Intent(ctx, TtsForegroundService::class.java))
        } catch (e: Exception) {
        }
    }

    private fun requestAudioFocus() {
        // 同一听书会话跨片段保持同一次焦点请求：同一应用再次申请焦点会让旧请求收到 AUDIOFOCUS_LOSS（vivo 实测），
        // 旧监听按「被中断」调用 stopFromNative 停掉整段播放（表现为只播第一句就停）
        if (audioFocusRequest != null || focusListener != null) {
            return
        }
        val ctx = appCtx ?: return
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
        val focusChange = AudioManager.OnAudioFocusChangeListener { change ->
            if (change == AudioManager.AUDIOFOCUS_LOSS || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT || change == AudioManager.AUDIOFOCUS_LOSS_TRANSIENT_CAN_DUCK) {
                main.post {
                    if (status == "speaking" || current != null) {
                        stopFromNative("interrupted")
                    }
                }
            }
        }
        focusListener = focusChange
        try {
            if (Build.VERSION.SDK_INT >= 26) {
                val attrs = AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
                    .build()
                val req = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
                    .setAudioAttributes(attrs)
                    .setAcceptsDelayedFocusGain(false)
                    .setWillPauseWhenDucked(false)
                    .setOnAudioFocusChangeListener(focusChange)
                    .build()
                audioFocusRequest = req
                am.requestAudioFocus(req)
            } else {
                am.requestAudioFocus(focusChange, AudioManager.STREAM_MUSIC, AudioManager.AUDIOFOCUS_GAIN)
            }
        } catch (e: Exception) {
        }
    }

    private fun abandonAudioFocus() {
        val ctx = appCtx ?: return
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
        try {
            if (Build.VERSION.SDK_INT >= 26) {
                val req = audioFocusRequest
                if (req != null) {
                    am.abandonAudioFocusRequest(req)
                }
            } else {
                val l = focusListener
                if (l != null) {
                    am.abandonAudioFocus(l)
                }
            }
        } catch (e: Exception) {
        }
        audioFocusRequest = null
        focusListener = null
    }
}

/**
 * Android 听书前台服务（mediaPlayback）：通知 + 锁屏 MediaSession + 停止动作。
 * 通知点击回到应用（launcher intent），停止动作直接停播并回传页面。
 */
class TtsForegroundService : Service() {

    companion object {
        const val CHANNEL_ID = "wz_tts_playback"
        const val NOTIFICATION_ID = 4011
        const val ACTION_START = "uts.wz.tts.action.START"
        const val ACTION_STOP = "uts.wz.tts.action.STOP"
        @Volatile
        var suppressLost = false
        private var instance: TtsForegroundService? = null

        fun start(context: Context, bookTitle: String, chapterTitle: String) {
            suppressLost = false
            val intent = Intent(context, TtsForegroundService::class.java)
            intent.action = ACTION_START
            intent.putExtra("bookTitle", bookTitle)
            intent.putExtra("chapterTitle", chapterTitle)
            try {
                if (Build.VERSION.SDK_INT >= 26) {
                    context.startForegroundService(intent)
                } else {
                    context.startService(intent)
                }
            } catch (e: Exception) {
                // 后台启动限制等异常由调用方保持播放但不展示通知
            }
        }

        fun update(context: Context, bookTitle: String, chapterTitle: String) {
            val ins = instance ?: return
            ins.applyUpdate(bookTitle, chapterTitle)
        }
    }

    private var mediaSession: MediaSession? = null
    private var currentBook = ""
    private var currentChapter = ""

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
        createChannel()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            TtsNative.handleNotificationStop()
            stopForegroundCompat()
            stopSelf()
            return START_NOT_STICKY
        }
        currentBook = intent?.getStringExtra("bookTitle") ?: ""
        currentChapter = intent?.getStringExtra("chapterTitle") ?: ""
        val notification = buildNotification()
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIFICATION_ID, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK)
        } else {
            startForeground(NOTIFICATION_ID, notification)
        }
        setupMediaSession()
        return START_NOT_STICKY
    }

    private fun applyUpdate(bookTitle: String, chapterTitle: String) {
        currentBook = bookTitle
        currentChapter = chapterTitle
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            nm?.notify(NOTIFICATION_ID, buildNotification())
        } catch (e: Exception) {
        }
        updateMediaSession()
    }

    private fun createChannel() {
        if (Build.VERSION.SDK_INT < 26) {
            return
        }
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
            val channel = NotificationChannel(CHANNEL_ID, "听书播放", NotificationManager.IMPORTANCE_LOW)
            channel.setDescription("听书后台播放状态与停止控制")
            channel.setSound(null, null)
            nm.createNotificationChannel(channel)
        } catch (e: Exception) {
        }
    }

    private fun pendingIntentFlags(): Int {
        return if (Build.VERSION.SDK_INT >= 23) {
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        } else {
            PendingIntent.FLAG_UPDATE_CURRENT
        }
    }

    private fun buildNotification(): Notification {
        val launchIntent = packageManager.getLaunchIntentForPackage(packageName)
        val contentIntent = if (launchIntent != null) {
            PendingIntent.getActivity(this, 0, launchIntent, pendingIntentFlags())
        } else {
            PendingIntent.getService(this, 0, Intent(this, TtsForegroundService::class.java).setAction(ACTION_START), pendingIntentFlags())
        }
        val stopIntent = Intent(this, TtsForegroundService::class.java).setAction(ACTION_STOP)
        val stopPending = PendingIntent.getService(this, 1, stopIntent, pendingIntentFlags())
        val builder: Notification.Builder = if (Build.VERSION.SDK_INT >= 26) {
            Notification.Builder(this, CHANNEL_ID)
        } else {
            Notification.Builder(this)
        }
        val title = if (currentBook.isNotEmpty()) currentBook else "正在听书"
        val text = if (currentChapter.isNotEmpty()) currentChapter else "听书播放中"
        builder.setContentTitle(title)
            .setContentText(text)
            .setSmallIcon(android.R.drawable.ic_media_play)
            .setOngoing(true)
            .setShowWhen(false)
            .setContentIntent(contentIntent)
            .addAction(android.R.drawable.ic_media_pause, "停止", stopPending)
        return builder.build()
    }

    private fun setupMediaSession() {
        if (mediaSession != null) {
            updateMediaSession()
            return
        }
        try {
            val session = MediaSession(this, "wz-tts")
            session.setCallback(object : MediaSession.Callback() {
                override fun onStop() {
                    TtsNative.handleNotificationStop()
                }

                override fun onPause() {
                    TtsNative.handleNotificationStop()
                }
            })
            mediaSession = session
            updateMediaSession()
            session.isActive = true
        } catch (e: Exception) {
        }
    }

    private fun updateMediaSession() {
        val session = mediaSession ?: return
        try {
            val title = if (currentBook.isNotEmpty()) currentBook else "听书"
            val artist = if (currentChapter.isNotEmpty()) currentChapter else ""
            val metadata = MediaMetadata.Builder()
                .putString(MediaMetadata.METADATA_KEY_TITLE, title)
                .putString(MediaMetadata.METADATA_KEY_ARTIST, artist)
                .build()
            session.setMetadata(metadata)
            val state = PlaybackState.Builder()
                .setActions(PlaybackState.ACTION_STOP or PlaybackState.ACTION_PAUSE)
                .setState(PlaybackState.STATE_PLAYING, PlaybackState.PLAYBACK_POSITION_UNKNOWN, 1.0f)
                .build()
            session.setPlaybackState(state)
        } catch (e: Exception) {
        }
    }

    private fun stopForegroundCompat() {
        try {
            if (Build.VERSION.SDK_INT >= 24) {
                stopForeground(STOP_FOREGROUND_REMOVE)
            } else {
                stopForeground(true)
            }
        } catch (e: Exception) {
        }
        try {
            val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager
            nm?.cancel(NOTIFICATION_ID)
        } catch (e: Exception) {
        }
    }

    override fun onDestroy() {
        instance = null
        val session = mediaSession
        mediaSession = null
        if (session != null) {
            try {
                session.isActive = false
                session.release()
            } catch (e: Exception) {
            }
        }
        stopForegroundCompat()
        if (!suppressLost) {
            TtsNative.handleServiceLost()
        }
        suppressLost = false
        super.onDestroy()
    }
}
