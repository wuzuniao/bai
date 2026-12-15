// DOCX 解析共享类型（抽离到 .ts：HBuilderX 5.33 的 UTS 编译器对 type-only 导入会改写为 *.ts 路径）
import type { CatalogChapter } from './bookcatalogDefs.ts'

/** DOCX 元数据（作者取 docProps/core.xml 的 dc:creator） */
export type DocxMeta = {
	author: string
}

/** DOCX 解析产物（纯文本 + 目录；派生文本落盘后供文本模式与兜底阅读） */
export type DocxParseResult = {
	/** 纯文本化后的全书正文（章标题行 + 段落行，口径与 TXT/EPUB 派生文本一致） */
	text: string
	/** 章节目录（from/to 为 text 的字符区间） */
	chapters: CatalogChapter[]
	/** 元数据 */
	meta: DocxMeta
}
