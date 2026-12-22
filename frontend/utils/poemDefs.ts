// 共享类型定义抽离到 .ts：HBuilderX 5.33 的 UTS 编译器对 type-only 导入会改写为 *.ts 路径，
// 若类型仍留在 .uts 中会报“未导出”。此处仅放类型声明，运行逻辑见 poem.uts。

/** 字单元（拼音 + 汉字） */
export type PoemChar = {
	char: string
	pinyin: string
}

/** 诗行（字单元 + 行尾标点；首页动态卡片支持任意字数的句子） */
export type PoemLine = {
	chars: PoemChar[]
	punct: string
}

/** 虚拟书诗词展示元信息（首页展示随机诗词时本地缓存，笔记页离线/未登录兜底显示用） */
export type VirtualPoemMeta = {
	title: string
	author: string
}

/** 首页随机诗词（后端 /api/v1/poems/random 返回并解析后的结构） */
export type RandomPoem = {
	poemKey: string
	poemBookId: number
	title: string
	author: string
	dynasty: string
	collection: string
	/** 卡片元信息行：【朝代】作者 */
	meta: string
	/** 卡片原文繁简字体（zh-Hans 简体 / zh-Hant 繁体，后端按全文特征字多数判定） */
	script: string
	/** 版式：verse=诗体按句换行，flow=词曲/文章按分片连续折行 */
	displayMode: string
	/** 流式分片起始行下标（verse 为空） */
	displayStarts: number[]
	/** 流式段内强制换行行下标（如《文字蒙求》字头与释文分行；其余为空） */
	displayBreaks: number[]
	/** 流式首行缩进两字的行下标（文章段落；诗词曲为空） */
	displayIndentStarts: number[]
	lines: PoemLine[]
}
