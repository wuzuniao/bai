import AVFoundation
import Foundation
import MediaPlayer
import UIKit

/**
 * iOS 端听书 TTS 原生实现（Swift 混编，wz-tts 插件内部使用）
 * --------------------------------------------------------------------------
 * - 队列串行播放；每段文本按「文本 + 语速 + 音调」生成缓存键，落盘
 *   `Caches/wz_tts_cache/<key>.caf`（AVSpeechSynthesizer.write 生成 PCM → AVAudioFile 写文件），
 *   同一段内容再次播放直接 AVAudioPlayer 播放缓存文件，不重复合成；
 *   缓存上限 32MB / 300 文件，超出按修改时间淘汰最旧文件；合成失败/系统 < iOS13 回退直接播报（无缓存）；
 * - AVAudioSession .playback + Info.plist UIBackgroundModes audio：锁屏/后台持续朗读；
 * - MPRemoteCommandCenter 停止命令 + MPNowPlayingInfoCenter 锁屏信息；来电等音频中断按停止处理；
 * - 文件播放无逐字回调，字级进度由页面按文本估算兜底；回退直接播报时保留 willSpeakRange 精确回调；
 * - enqueue 第 4 参 mode：0=听书（合成落盘缓存；播放中后台预合成队列下一段，播完命中缓存续播），
 *   1=短文本（先直接播报，播完/中断后静默合成写缓存；再次播放命中缓存直接播文件，不请求合成）；
 * - 事件串协议见插件根 index.uts；状态字段读取与回前台同步走 getState。
 */
class TtsNative {

    private static let shared = Impl()

    static func setListener(_ cb: @escaping (String) -> Void) {
        shared.listener = cb
    }

    static func startEngine(_ rate: Double, _ pitch: Double) {
        shared.startEngine(rate, pitch)
    }

    static func setMeta(_ bookTitle: String, _ chapterTitle: String) {
        shared.setMeta(bookTitle, chapterTitle)
    }

    static func enqueue(_ id: String, _ text: String, _ chapterTitle: String, _ mode: Double) {
        shared.enqueue(id, text, chapterTitle, mode)
    }

    static func stopPlayback() {
        shared.stopLocked()
    }

    static func getState() -> String {
        return shared.getState()
    }

    static func releaseEngine() {
        shared.releaseEngine()
    }

    static func requestVoices() {
        shared.requestVoices()
    }

    static func setVoice(_ voiceId: String) {
        shared.setVoice(voiceId)
    }

    private final class Impl: NSObject, AVSpeechSynthesizerDelegate, AVAudioPlayerDelegate {

        private struct Item {
            let id: String
            let text: String
            let title: String
            /** 流式直接播报（短文本，不落缓存） */
            let stream: Bool
        }

        /** 合成写文件过程的中间态（仅在 synthQueue 上访问） */
        private final class WriteState {
            var file: AVAudioFile?
            var failed = false
        }

        let synth = AVSpeechSynthesizer()
        var listener: ((String) -> Void)?

        private let synthQueue = DispatchQueue(label: "uts.wz.tts.synth")
        private var queue: [Item] = []
        private var current: Item?
        private var currentId = ""
        private var status = "idle"
        private var rangeStart = 0
        private var rangeEnd = 0
        private var stoppedAtMs = 0
        private var stopReason = ""
        private var bookTitle = ""
        private var chapterTitle = ""
        private var rateValue = 1.0
        private var pitchValue = 1.0
        /** 用户选定的朗读音色标识（空串=系统默认中文音色） */
        private var preferredVoiceId = ""
        private var remoteConfigured = false

        private var audioPlayer: AVAudioPlayer?
        private var directUtterance: AVSpeechUtterance?
        private var directId = ""

        // 合成到文件状态（主线程读写；synthQueue 通过 writeGen 校验代次）
        private var writeGen = 0
        private var writing = false
        private var currentTempURL: URL?
        // 播放中预合成下一段（缓存模式，独立代次/临时文件）
        private var pfGen = 0
        private var pfWriting = false
        private var pfItem: Item?
        private var pfTempURL: URL?
        private var pfCacheURL: URL?
        private var waitingPrefetch = false
        // 短文本先播后缓存：播完/中断后静默合成写缓存（独立代次 cwGen，不播报不发事件）
        private var cwGen = 0
        private var cwWriting = false
        private var pendingCacheWrite: Item?

        private let cacheMaxBytes: Int64 = 32 * 1024 * 1024
        private let cacheMaxFiles = 300

        override init() {
            super.init()
            synth.delegate = self
            NotificationCenter.default.addObserver(
                self,
                selector: #selector(onInterruption(_:)),
                name: AVAudioSession.interruptionNotification,
                object: nil
            )
        }

        private func nowMs() -> Int {
            return Int(Date().timeIntervalSince1970 * 1000.0)
        }

        private func emit(_ event: String) {
            if Thread.isMainThread {
                listener?(event)
            } else {
                DispatchQueue.main.async { [weak self] in
                    self?.listener?(event)
                }
            }
        }

        private func configureAudioSession() {
            let session = AVAudioSession.sharedInstance()
            if #available(iOS 13.0, *) {
                try? session.setCategory(.playback, mode: .spokenAudio, options: [])
            } else {
                try? session.setCategory(.playback, mode: .default, options: [])
            }
            try? session.setActive(true)
        }

        private func deactivateAudioSession() {
            let session = AVAudioSession.sharedInstance()
            try? session.setActive(false, options: [.notifyOthersOnDeactivation])
        }

        private func setupRemoteCommands() {
            if remoteConfigured {
                return
            }
            remoteConfigured = true
            let center = MPRemoteCommandCenter.shared()
            center.stopCommand.addTarget(self, action: #selector(onRemoteCommand(_:)))
            center.pauseCommand.addTarget(self, action: #selector(onRemoteCommand(_:)))
            center.togglePlayPauseCommand.addTarget(self, action: #selector(onRemoteCommand(_:)))
            center.playCommand.addTarget(self, action: #selector(onRemoteCommand(_:)))
            center.stopCommand.isEnabled = true
            center.pauseCommand.isEnabled = true
            center.togglePlayPauseCommand.isEnabled = true
            center.playCommand.isEnabled = true
        }

        private func removeRemoteCommands() {
            let center = MPRemoteCommandCenter.shared()
            center.stopCommand.removeTarget(self)
            center.pauseCommand.removeTarget(self)
            center.togglePlayPauseCommand.removeTarget(self)
            center.playCommand.removeTarget(self)
            remoteConfigured = false
        }

        @objc private func onRemoteCommand(_ event: MPRemoteCommandEvent) -> MPRemoteCommandHandlerStatus {
            stopFromNative(reason: "user")
            return .success
        }

        @objc private func onInterruption(_ note: Notification) {
            guard let info = note.userInfo,
                  let rawType = info[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: rawType) else {
                return
            }
            if type == .began {
                stopFromNative(reason: "interrupted")
            }
        }

        private func updateNowPlaying() {
            let title = bookTitle.isEmpty ? "听书" : bookTitle
            let info: [String: Any] = [
                MPMediaItemPropertyTitle: title,
                MPMediaItemPropertyArtist: chapterTitle,
                MPNowPlayingInfoPropertyPlaybackRate: 1.0,
                MPNowPlayingInfoPropertyIsLiveStream: true
            ]
            MPNowPlayingInfoCenter.default().nowPlayingInfo = info
            if #available(iOS 13.0, *) {
                MPNowPlayingInfoCenter.default().playbackState = .playing
            }
        }

        private func clearNowPlaying() {
            MPNowPlayingInfoCenter.default().nowPlayingInfo = nil
            if #available(iOS 13.0, *) {
                MPNowPlayingInfoCenter.default().playbackState = .stopped
            }
        }

        // MARK: - 本地音频缓存

        private func cacheDirectory() -> URL? {
            let fm = FileManager.default
            guard let base = fm.urls(for: .cachesDirectory, in: .userDomainMask).first else {
                return nil
            }
            let dir = base.appendingPathComponent("wz_tts_cache", isDirectory: true)
            if !fm.fileExists(atPath: dir.path) {
                try? fm.createDirectory(at: dir, withIntermediateDirectories: true, attributes: nil)
            }
            return dir
        }

        /** 缓存键：文本 + 音色 + 语速 + 音调（FNV-1a 64 位十六进制） */
        private func cacheKey(_ text: String) -> String {
            let input = "v2|\(preferredVoiceId)|\(rateValue)|\(pitchValue)|\(text)"
            var hash: UInt64 = 14695981039346656037
            for byte in input.utf8 {
                hash ^= UInt64(byte)
                hash = hash &* 1099511628211
            }
            return String(format: "%016llx", hash)
        }

        private func cacheFileURL(for item: Item) -> URL? {
            guard let dir = cacheDirectory() else {
                return nil
            }
            return dir.appendingPathComponent(cacheKey(item.text) + ".caf")
        }

        /** 缓存容量治理：后台线程按最后修改时间淘汰最旧文件（不删当前正在使用的文件） */
        private func cleanupCacheBackground(keep: URL?) {
            DispatchQueue.global(qos: .utility).async { [weak self] in
                guard let self = self else {
                    return
                }
                let fm = FileManager.default
                guard let dir = self.cacheDirectory() else {
                    return
                }
                guard let urls = try? fm.contentsOfDirectory(
                    at: dir,
                    includingPropertiesForKeys: [.fileSizeKey, .contentModificationDateKey],
                    options: []
                ) else {
                    return
                }
                var files: [(URL, Int64, Date)] = []
                var total: Int64 = 0
                for u in urls {
                    if u.pathExtension.lowercased() != "caf" || u.lastPathComponent.contains(".tmp.") {
                        continue
                    }
                    let values = try? u.resourceValues(forKeys: [.fileSizeKey, .contentModificationDateKey])
                    let size = Int64(values?.fileSize ?? 0)
                    let date = values?.contentModificationDate ?? Date.distantPast
                    files.append((u, size, date))
                    total += size
                }
                var count = files.count
                if count <= self.cacheMaxFiles && total <= self.cacheMaxBytes {
                    return
                }
                files.sort { $0.2 < $1.2 }
                for (u, size, _) in files {
                    if count <= self.cacheMaxFiles && total <= self.cacheMaxBytes {
                        break
                    }
                    if let keepURL = keep, u.path == keepURL.path {
                        continue
                    }
                    if (try? fm.removeItem(at: u)) != nil {
                        count -= 1
                        total -= size
                    }
                }
            }
        }

        // MARK: - 引擎与队列

        func startEngine(_ rate: Double, _ pitch: Double) {
            if rate > 0 {
                rateValue = rate
            }
            if pitch > 0 {
                pitchValue = pitch
            }
            synth.delegate = self
            configureAudioSession()
            setupRemoteCommands()
            emit("ready")
        }

        func setMeta(_ book: String, _ chapter: String) {
            bookTitle = book
            chapterTitle = chapter
            if status == "speaking" {
                updateNowPlaying()
            }
        }

        private func makeUtterance(_ text: String) -> AVSpeechUtterance {
            let utterance = AVSpeechUtterance(string: text)
            if !preferredVoiceId.isEmpty, let picked = AVSpeechSynthesisVoice(identifier: preferredVoiceId) {
                utterance.voice = picked
            } else if let voice = AVSpeechSynthesisVoice(language: "zh-CN") ?? AVSpeechSynthesisVoice(language: "zh-Hans-CN") {
                utterance.voice = voice
            }
            let baseRate = Float(AVSpeechUtteranceDefaultSpeechRate)
            utterance.rate = min(max(baseRate * Float(rateValue), 0.0), 1.0)
            utterance.pitchMultiplier = Float(pitchValue)
            utterance.volume = 1.0
            return utterance
        }

        private func sanitizeVoiceField(_ value: String) -> String {
            return value
                .replacingOccurrences(of: "\t", with: " ")
                .replacingOccurrences(of: "\n", with: " ")
                .replacingOccurrences(of: "\r", with: " ")
                .trimmingCharacters(in: .whitespaces)
        }

        private func buildVoicesPayload() -> String {
            let all = AVSpeechSynthesisVoice.speechVoices().filter { $0.language.hasPrefix("zh") }
            var entries: [(id: String, label: String, lang: String)] = []
            var seen = Set<String>()
            for v in all {
                if seen.contains(v.identifier) {
                    continue
                }
                seen.insert(v.identifier)
                var label = sanitizeVoiceField(v.name)
                if label.isEmpty {
                    label = sanitizeVoiceField(v.language)
                }
                entries.append((v.identifier, label, sanitizeVoiceField(v.language)))
            }
            entries.sort { $0.label < $1.label }
            var lines: [String] = []
            for (idx, item) in entries.enumerated() {
                var label = item.label
                var dup = false
                for (i, other) in entries.enumerated() {
                    if i != idx && other.label == label {
                        dup = true
                        break
                    }
                }
                if dup && !item.lang.isEmpty {
                    label = "\(label) (\(item.lang))"
                }
                lines.append("\(item.id)\t\(label)")
            }
            return lines.joined(separator: "\n")
        }

        func requestVoices() {
            let payload = buildVoicesPayload()
            emit("voices|\(payload)")
        }

        func setVoice(_ voiceId: String) {
            preferredVoiceId = voiceId
        }

        func enqueue(_ id: String, _ text: String, _ chapterTitleValue: String, _ mode: Double) {
            if text.isEmpty {
                emit("done|\(id)")
                return
            }
            if status == "stopped" || status == "error" {
                return
            }
            queue.append(Item(id: id, text: text, title: chapterTitleValue, stream: mode == 1.0))
            if current == nil && !writing && !pfWriting && audioPlayer == nil && directUtterance == nil && !synth.isSpeaking {
                startNext()
            }
        }

        /** 把文本合成写入临时音频文件；完成时主线程回调是否成功；代次失效（被停止/作废）时静默丢弃。
         *  kind：0=播放合成（writeGen）/ 1=听书预取（pfGen）/ 2=短文本写缓存（cwGen） */
        private func beginWrite(_ text: String, tempURL: URL, gen: Int, kind: Int, onFinish: @escaping (Bool) -> Void) {
            let fm = FileManager.default
            try? fm.removeItem(at: tempURL)
            let state = WriteState()
            let utterance = makeUtterance(text)
            if #available(iOS 13.0, *) {
                synth.write(utterance) { [weak self] buffer in
                    guard let self = self else {
                        return
                    }
                    self.synthQueue.async {
                        let valid = kind == 1 ? (gen == self.pfGen) : (kind == 2 ? (gen == self.cwGen) : (gen == self.writeGen))
                        if !valid {
                            return
                        }
                        guard let pcm = buffer as? AVAudioPCMBuffer else {
                            return
                        }
                        if pcm.frameLength == 0 {
                            state.file = nil
                            DispatchQueue.main.async {
                                let stillValid = kind == 1 ? (gen == self.pfGen) : (kind == 2 ? (gen == self.cwGen) : (gen == self.writeGen))
                                if !stillValid {
                                    return
                                }
                                let ok = !state.failed && fm.fileExists(atPath: tempURL.path)
                                if !ok {
                                    try? fm.removeItem(at: tempURL)
                                }
                                onFinish(ok)
                            }
                            return
                        }
                        if state.failed {
                            return
                        }
                        do {
                            if state.file == nil {
                                state.file = try AVAudioFile(
                                    forWriting: tempURL,
                                    settings: pcm.format.settings,
                                    commonFormat: pcm.format.commonFormat,
                                    interleaved: pcm.format.isInterleaved
                                )
                            }
                            try state.file?.write(from: pcm)
                        } catch {
                            state.failed = true
                            state.file = nil
                        }
                    }
                }
            } else {
                onFinish(false)
            }
        }

        /** 当前段播放期间后台预合成队列下一段（缓存模式）；已命中缓存/流式段/合成忙时不触发 */
        private func schedulePrefetch() {
            if pfWriting || writing || current == nil || status != "speaking" {
                return
            }
            guard let next = queue.first else {
                return
            }
            if next.stream {
                return
            }
            guard let cacheURL = cacheFileURL(for: next) else {
                return
            }
            let fm = FileManager.default
            if let attrs = try? fm.attributesOfItem(atPath: cacheURL.path),
               let size = attrs[.size] as? NSNumber,
               size.int64Value > 0 {
                return
            }
            if #available(iOS 13.0, *) {
                pfGen += 1
                let gen = pfGen
                let tempURL = cacheURL.deletingPathExtension().appendingPathExtension("pftmp.caf")
                pfWriting = true
                pfItem = next
                pfTempURL = tempURL
                pfCacheURL = cacheURL
                beginWrite(next.text, tempURL: tempURL, gen: gen, kind: 1) { [weak self] ok in
                    guard let self = self else {
                        return
                    }
                    if gen != self.pfGen {
                        return
                    }
                    self.handlePrefetchFinish(ok: ok)
                }
            }
        }

        /** 预合成收尾：临时文件转正为缓存；若当前段在等它续播则命中即播、失败回退直接播报 */
        private func handlePrefetchFinish(ok: Bool) {
            pfWriting = false
            let item = pfItem
            let tempURL = pfTempURL
            let cacheURL = pfCacheURL
            pfItem = nil
            pfTempURL = nil
            pfCacheURL = nil
            let waiting = waitingPrefetch && item != nil && current?.id == item?.id
            if waiting {
                waitingPrefetch = false
            }
            let fm = FileManager.default
            var finalOK = ok
            if finalOK, let t = tempURL, let c = cacheURL {
                do {
                    if fm.fileExists(atPath: c.path) {
                        try? fm.removeItem(at: c)
                    }
                    try fm.moveItem(at: t, to: c)
                    try? fm.setAttributes([.modificationDate: Date()], ofItemAtPath: c.path)
                } catch {
                    try? fm.removeItem(at: t)
                    finalOK = false
                }
            } else if let t = tempURL {
                try? fm.removeItem(at: t)
            }
            if finalOK {
                if let c = cacheURL {
                    cleanupCacheBackground(keep: c)
                }
                if waiting, let item = item, let c = cacheURL {
                    playFile(c, item: item)
                    schedulePrefetch()
                }
            } else if waiting, let item = item {
                fallbackDirectSpeak(item)
            }
        }

        /** 取下一段：命中缓存直接播放；流式段直接播报；未命中先合成写缓存再播放（预合成在途则等它完成） */
        private func startNext() {
            if current != nil || writing {
                return
            }
            guard !queue.isEmpty else {
                finishDrained()
                return
            }
            let item = queue.removeFirst()
            current = item
            currentId = item.id
            rangeStart = 0
            rangeEnd = 0
            status = "speaking"
            stoppedAtMs = 0
            stopReason = ""
            waitingPrefetch = false
            if !item.title.isEmpty {
                chapterTitle = item.title
            }
            configureAudioSession()
            updateNowPlaying()
            if item.stream {
                // 短文本：命中缓存直接播放（再次点击读缓存）；未命中先直接播报，播完/中断后静默写缓存
                if let streamCache = cacheFileURL(for: item), let fmS = try? FileManager.default.attributesOfItem(atPath: streamCache.path),
                   let sizeS = fmS[.size] as? NSNumber, sizeS.int64Value > 0 {
                    try? FileManager.default.setAttributes([.modificationDate: Date()], ofItemAtPath: streamCache.path)
                    playFile(streamCache, item: item)
                    schedulePrefetch()
                    return
                }
                fallbackDirectSpeak(item)
                return
            }
            guard let cacheURL = cacheFileURL(for: item) else {
                fallbackDirectSpeak(item)
                return
            }
            let fm = FileManager.default
            if let attrs = try? fm.attributesOfItem(atPath: cacheURL.path),
               let size = attrs[.size] as? NSNumber,
               size.int64Value > 0 {
                try? fm.setAttributes([.modificationDate: Date()], ofItemAtPath: cacheURL.path)
                playFile(cacheURL, item: item)
                schedulePrefetch()
                return
            }
            if pfWriting, let pItem = pfItem, pItem.id == item.id, let pCache = pfCacheURL, pCache.path == cacheURL.path {
                // 上一段播放期间的预合成仍在途：等它完成后直接续播（失败回退直接播报）
                waitingPrefetch = true
                return
            }
            let tempURL = cacheURL.deletingPathExtension().appendingPathExtension("tmp.caf")
            writing = true
            currentTempURL = tempURL
            writeGen += 1
            let gen = writeGen
            if #available(iOS 13.0, *) {
                beginWrite(item.text, tempURL: tempURL, gen: gen, kind: 0) { [weak self] ok in
                    guard let self = self else {
                        return
                    }
                    if gen != self.writeGen {
                        return
                    }
                    self.writing = false
                    self.currentTempURL = nil
                    if !ok {
                        self.fallbackDirectSpeak(item)
                        return
                    }
                    do {
                        if fm.fileExists(atPath: cacheURL.path) {
                            try? fm.removeItem(at: cacheURL)
                        }
                        try fm.moveItem(at: tempURL, to: cacheURL)
                        try? fm.setAttributes([.modificationDate: Date()], ofItemAtPath: cacheURL.path)
                    } catch {
                        try? fm.removeItem(at: tempURL)
                        self.fallbackDirectSpeak(item)
                        return
                    }
                    self.cleanupCacheBackground(keep: cacheURL)
                    self.playFile(cacheURL, item: item)
                    self.schedulePrefetch()
                }
            } else {
                writing = false
                currentTempURL = nil
                fallbackDirectSpeak(item)
            }
        }

        /** 短文本写缓存请求：登记待写文本，合成器空闲时串行写入缓存（不播报、不发事件） */
        private func requestStreamCacheWrite(_ item: Item) {
            if item.text.isEmpty {
                return
            }
            pendingCacheWrite = item
            pumpCacheWrite()
        }

        /** 空闲时消费待写缓存文本 */
        private func pumpCacheWrite() {
            guard let item = pendingCacheWrite else {
                return
            }
            if cwWriting || writing || pfWriting {
                return
            }
            if current != nil || audioPlayer != nil || directUtterance != nil {
                return
            }
            if status == "error" {
                return
            }
            guard let cacheURL = cacheFileURL(for: item) else {
                pendingCacheWrite = nil
                return
            }
            let fm = FileManager.default
            if let attrs = try? fm.attributesOfItem(atPath: cacheURL.path),
               let size = attrs[.size] as? NSNumber,
               size.int64Value > 0 {
                pendingCacheWrite = nil
                return
            }
            pendingCacheWrite = nil
            if #available(iOS 13.0, *) {
                cwGen += 1
                let gen = cwGen
                let tempURL = cacheURL.deletingPathExtension().appendingPathExtension("cwtmp.caf")
                cwWriting = true
                beginWrite(item.text, tempURL: tempURL, gen: gen, kind: 2) { [weak self] ok in
                    guard let self = self else {
                        return
                    }
                    if gen != self.cwGen {
                        return
                    }
                    self.cwWriting = false
                    let fm2 = FileManager.default
                    var finalOK = ok
                    if finalOK {
                        do {
                            if fm2.fileExists(atPath: cacheURL.path) {
                                try? fm2.removeItem(at: cacheURL)
                            }
                            try fm2.moveItem(at: tempURL, to: cacheURL)
                            try? fm2.setAttributes([.modificationDate: Date()], ofItemAtPath: cacheURL.path)
                        } catch {
                            try? fm2.removeItem(at: tempURL)
                            finalOK = false
                        }
                    } else {
                        try? fm2.removeItem(at: tempURL)
                    }
                    if finalOK {
                        self.cleanupCacheBackground(keep: cacheURL)
                    }
                    self.pumpCacheWrite()
                }
            } else {
                cwWriting = false
            }
        }

        private func fallbackDirectSpeak(_ item: Item) {
            if current?.id != item.id {
                return
            }
            writing = false
            let utterance = makeUtterance(item.text)
            directUtterance = utterance
            directId = item.id
            synth.speak(utterance)
        }

        private func playFile(_ url: URL, item: Item) {
            audioPlayer?.stop()
            audioPlayer?.delegate = nil
            audioPlayer = nil
            do {
                let p = try AVAudioPlayer(contentsOf: url)
                p.delegate = self
                p.prepareToPlay()
                audioPlayer = p
                if !item.title.isEmpty {
                    chapterTitle = item.title
                    updateNowPlaying()
                }
                if p.play() {
                    rangeStart = 0
                    rangeEnd = 0
                    emit("start|\(item.id)")
                } else {
                    handleError("play_failed")
                }
            } catch {
                handleError("play_failed")
            }
        }

        private func finishDrained() {
            audioPlayer?.stop()
            audioPlayer?.delegate = nil
            audioPlayer = nil
            current = nil
            currentId = ""
            rangeStart = 0
            rangeEnd = 0
            status = "drained"
            stoppedAtMs = nowMs()
            stopReason = "complete"
            clearNowPlaying()
            deactivateAudioSession()
            emit("drained")
            pumpCacheWrite()
        }

        private func clearPlayback() {
            writeGen += 1
            writing = false
            if let t = currentTempURL {
                try? FileManager.default.removeItem(at: t)
            }
            currentTempURL = nil
            pfGen += 1
            pfWriting = false
            if let t = pfTempURL {
                try? FileManager.default.removeItem(at: t)
            }
            pfTempURL = nil
            pfItem = nil
            pfCacheURL = nil
            waitingPrefetch = false
            directId = ""
            directUtterance = nil
            audioPlayer?.stop()
            audioPlayer?.delegate = nil
            audioPlayer = nil
            // 直接播报与在途 write 一并尝试终止（write 回调由 writeGen 代次作废）
            _ = synth.stopSpeaking(at: .immediate)
            queue.removeAll()
            current = nil
            currentId = ""
            rangeStart = 0
            rangeEnd = 0
        }

        private func handleError(_ code: String) {
            let errId = currentId
            clearPlayback()
            status = "error"
            stoppedAtMs = nowMs()
            stopReason = code
            emit("error|\(errId)|\(code)")
            clearNowPlaying()
            deactivateAudioSession()
        }

        func stopLocked() {
            let seg = current
            let interruptedStream = seg != nil && seg!.stream && seg!.id == currentId
            clearPlayback()
            status = "idle"
            stoppedAtMs = 0
            stopReason = ""
            clearNowPlaying()
            deactivateAudioSession()
            // 短文本被中断（再次点击停止/切页）：仍写缓存（下次点击命中缓存）
            if interruptedStream, let s = seg {
                requestStreamCacheWrite(s)
            }
        }

        private func stopFromNative(reason: String) {
            if status != "speaking" && currentId.isEmpty && current == nil && queue.isEmpty {
                return
            }
            let ms = nowMs()
            let seg = current
            let interruptedStream = seg != nil && seg!.stream && seg!.id == currentId
            clearPlayback()
            status = "stopped"
            stoppedAtMs = ms
            stopReason = reason
            clearNowPlaying()
            deactivateAudioSession()
            emit("nativeStop|\(reason)|\(ms)")
            if interruptedStream, let s = seg {
                requestStreamCacheWrite(s)
            }
        }

        func getState() -> String {
            return "\(status)|\(currentId)|\(rangeStart)|\(rangeEnd)|\(queue.count)|\(stoppedAtMs)|\(stopReason)"
        }

        func releaseEngine() {
            stopLocked()
            cwGen += 1
            cwWriting = false
            pendingCacheWrite = nil
            removeRemoteCommands()
            synth.delegate = nil
            listener = nil
        }

        // MARK: - AVAudioPlayerDelegate（缓存文件播放完成/异常）

        func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
            guard player === audioPlayer else {
                return
            }
            audioPlayer?.delegate = nil
            audioPlayer = nil
            if !flag {
                handleError("play_failed")
                return
            }
            let id = currentId
            emit("done|\(id)")
            current = nil
            currentId = ""
            rangeStart = 0
            rangeEnd = 0
            if !queue.isEmpty {
                startNext()
            } else {
                finishDrained()
            }
        }

        // MARK: - AVSpeechSynthesizerDelegate（直接播报回退模式）

        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didStart utterance: AVSpeechUtterance) {
            guard let u = directUtterance, u === utterance else {
                return
            }
            currentId = directId
            rangeStart = 0
            rangeEnd = 0
            status = "speaking"
            emit("start|\(currentId)")
        }

        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, willSpeakRangeOfSpeechString characterRange: NSRange, utterance: AVSpeechUtterance) {
            guard let u = directUtterance, u === utterance else {
                return
            }
            let s = characterRange.location
            let e = characterRange.location + characterRange.length
            if s < 0 || e < s {
                return
            }
            rangeStart = s
            rangeEnd = e
            emit("range|\(directId)|\(s)|\(e)")
        }

        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didFinish utterance: AVSpeechUtterance) {
            guard let u = directUtterance, u === utterance else {
                return
            }
            let id = directId
            let finished = current
            directUtterance = nil
            directId = ""
            if currentId == id {
                currentId = ""
            }
            rangeStart = 0
            rangeEnd = 0
            emit("done|\(id)")
            current = nil
            if !queue.isEmpty {
                startNext()
            } else {
                finishDrained()
            }
            // 短文本播完：后台静默合成写缓存（再次点击命中缓存直接播）
            if let f = finished, f.stream {
                requestStreamCacheWrite(f)
            }
        }

        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
            // 停止/清理由 clearPlayback 负责
        }
    }
}
