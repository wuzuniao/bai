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

    static func enqueue(_ id: String, _ text: String, _ chapterTitle: String) {
        shared.enqueue(id, text, chapterTitle)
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

    private final class Impl: NSObject, AVSpeechSynthesizerDelegate, AVAudioPlayerDelegate {

        private struct Item {
            let id: String
            let text: String
            let title: String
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
        private var remoteConfigured = false

        private var audioPlayer: AVAudioPlayer?
        private var directUtterance: AVSpeechUtterance?
        private var directId = ""

        // 合成到文件状态（主线程读写；synthQueue 通过 writeGen 校验代次）
        private var writeGen = 0
        private var writing = false
        private var currentTempURL: URL?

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

        /** 缓存键：文本 + 语速 + 音调（FNV-1a 64 位十六进制） */
        private func cacheKey(_ text: String) -> String {
            let input = "v1|\(rateValue)|\(pitchValue)|\(text)"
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
            if let voice = AVSpeechSynthesisVoice(language: "zh-CN") ?? AVSpeechSynthesisVoice(language: "zh-Hans-CN") {
                utterance.voice = voice
            }
            let baseRate = Float(AVSpeechUtteranceDefaultSpeechRate)
            utterance.rate = min(max(baseRate * Float(rateValue), 0.0), 1.0)
            utterance.pitchMultiplier = Float(pitchValue)
            utterance.volume = 1.0
            return utterance
        }

        func enqueue(_ id: String, _ text: String, _ chapterTitleValue: String) {
            if text.isEmpty {
                emit("done|\(id)")
                return
            }
            if status == "stopped" || status == "error" {
                return
            }
            queue.append(Item(id: id, text: text, title: chapterTitleValue))
            if current == nil && !writing && audioPlayer == nil && directUtterance == nil && !synth.isSpeaking {
                startNext()
            }
        }

        /** 取下一段：命中缓存直接播放；未命中先合成写缓存文件再播放；写文件失败/低系统版本降级直接播报 */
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
            if !item.title.isEmpty {
                chapterTitle = item.title
            }
            configureAudioSession()
            updateNowPlaying()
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
                return
            }
            let tempURL = cacheURL.deletingPathExtension().appendingPathExtension("tmp.caf")
            try? fm.removeItem(at: tempURL)
            writing = true
            currentTempURL = tempURL
            writeGen += 1
            let gen = writeGen
            let utterance = makeUtterance(item.text)
            if #available(iOS 13.0, *) {
                let state = WriteState()
                synth.write(utterance) { [weak self] buffer in
                    guard let self = self else {
                        return
                    }
                    self.synthQueue.async {
                        if gen != self.writeGen {
                            return
                        }
                        guard let pcm = buffer as? AVAudioPCMBuffer else {
                            return
                        }
                        if pcm.frameLength == 0 {
                            state.file = nil
                            DispatchQueue.main.async {
                                if gen != self.writeGen {
                                    return
                                }
                                self.writing = false
                                self.currentTempURL = nil
                                if state.failed || !fm.fileExists(atPath: tempURL.path) {
                                    try? fm.removeItem(at: tempURL)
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
                writing = false
                currentTempURL = nil
                fallbackDirectSpeak(item)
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
        }

        private func clearPlayback() {
            writeGen += 1
            writing = false
            if let t = currentTempURL {
                try? FileManager.default.removeItem(at: t)
            }
            currentTempURL = nil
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
            clearPlayback()
            status = "idle"
            stoppedAtMs = 0
            stopReason = ""
            clearNowPlaying()
            deactivateAudioSession()
        }

        private func stopFromNative(reason: String) {
            if status != "speaking" && currentId.isEmpty && current == nil && queue.isEmpty {
                return
            }
            let ms = nowMs()
            clearPlayback()
            status = "stopped"
            stoppedAtMs = ms
            stopReason = reason
            clearNowPlaying()
            deactivateAudioSession()
            emit("nativeStop|\(reason)|\(ms)")
        }

        func getState() -> String {
            return "\(status)|\(currentId)|\(rangeStart)|\(rangeEnd)|\(queue.count)|\(stoppedAtMs)|\(stopReason)"
        }

        func releaseEngine() {
            stopLocked()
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
        }

        func speechSynthesizer(_ synthesizer: AVSpeechSynthesizer, didCancel utterance: AVSpeechUtterance) {
            // 停止/清理由 clearPlayback 负责
        }
    }
}
