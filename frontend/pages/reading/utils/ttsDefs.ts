// 听书共享类型定义（放 *Defs.ts 以适配 HBuilderX 鸿蒙管线的「类型抽离 + import type」硬性要求）

/** 当前朗读位置（段落坐标；start/end 为段内字符闭区间） */
export type TtsPosition = {
	cid: number
	origin: number
	start: number
	end: number
}

/** 听书高亮条带（App 端浮层条带渲染项；style 为段落坐标系内联定位） */
export type SpeakBand = {
	key: string
	style: string
	fading: boolean
}

/** 听书控制器原生桥接回调（页面实现：章节取文/加载、位置/播完/原生停止/错误上行） */
export type ReaderTtsBridge = {
	loadChapter: (cid: number) => Promise<void>
	chapterTexts: (cid: number) => string[]
	chapterTitle: (cid: number) => string
	chapterCount: () => number
	bookTitle: () => string
	onPosition: (pos: TtsPosition) => void
	onComplete: (stoppedAtMs: number) => void
	onNativeStop: (reason: string, stoppedAtMs: number) => void
	onError: (code: string) => void
}

/** 听书控制器（wz-tts 插件之上的切句/队列/预取/进度估算/状态同步封装） */
export type ReaderTtsController = {
	startAt: (cid: number, origin: number, offset: number) => void
	stop: () => void
	release: () => void
	syncFromPlugin: () => void
	isRunning: () => boolean
	getPosition: () => TtsPosition | null
}

/** 听书计时器（独立于普通阅读钟：整分钟切片上报、余数保留、心跳检查点） */
export type ListenClock = {
	start: (bookId: number) => void
	isActive: () => boolean
	isFlushDue: (nowMs: number) => boolean
	flushedUntilMs: () => number
	checkpoint: (nowMs: number, quiet: boolean) => number
	finish: (endMs: number, quiet: boolean) => number
}
