// EPUB 解析共享类型（抽离到 .ts：HBuilderX 5.33 的 UTS 编译器对 type-only 导入会改写为 *.ts 路径）
import type { CatalogChapter } from './bookcatalogDefs.ts'

/** OPF manifest 条目 */
export type EpubManifestItem = {
	/** manifest id（spine itemref 的 idref 指向它） */
	id: string
	/** 相对 OPF 目录的 href（未解码原始值） */
	href: string
	/** MIME 类型（application/xhtml+xml、application/x-dtbncx+xml 等） */
	mediaType: string
	/** properties 属性（EPUB3 的 nav / cover-image 等标记） */
	properties: string
}

/** 目录条目（nav.xhtml 或 toc.ncx 解析结果，href 已解析为 zip 内完整路径） */
export type EpubTocEntry = {
	/** 目录标题（纯文本） */
	title: string
	/** 目录指向的 zip 内完整路径（已去 #fragment） */
	href: string
}

/** OPF 元数据 */
export type EpubMeta = {
	/** dc:title（书名以文件名为准，此值仅作备用） */
	title: string
	/** dc:creator（作者，可为空） */
	author: string
	/** OPF 所在目录（zip 内路径，末尾带 /；用于 href 解析） */
	opfDir: string
	/** 是否固定版式（rendition:layout = pre-paginated） */
	fixedLayout: boolean
}

/** EPUB 解析产物：目录 + 全文 + 与目录下标对齐的 spine href 列表 */
export type EpubParseResult = {
	meta: EpubMeta
	chapters: CatalogChapter[]
	text: string
	hrefs: string[]
}
