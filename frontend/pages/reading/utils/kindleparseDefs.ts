// MOBI / AZW3 解析共享类型（抽离到 .ts：HBuilderX 5.33 的 UTS 编译器对 type-only 导入会改写为 *.ts 路径）
import type { CatalogChapter } from './bookcatalogDefs.ts'

/** 电子书元数据（作者取 EXTH creator） */
export type KindleMeta = {
	author: string
}

/** MOBI / AZW3 解析产物（纯文本 + 目录；派生文本落盘后供微信文本模式与失败兜底阅读） */
export type KindleParseResult = {
	/** 纯文本化后的全书正文（章标题行 + 段落行，口径与 TXT/EPUB 派生文本一致） */
	text: string
	/** 章节目录（与富文本阅读页的可渲染节下标一一对齐；from/to 为 text 的字符区间） */
	chapters: CatalogChapter[]
	/** 元数据 */
	meta: KindleMeta
}
