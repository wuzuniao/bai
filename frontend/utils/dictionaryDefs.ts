// 共享类型定义抽离到 .ts（HBuilderX 5.33 的 UTS 编译器对 type-only 导入会改写为 *.ts 路径，
// 若类型仍留在 .uts 中会报“未导出”）。运行逻辑见 dictionaryParse.uts / api/dictionary.uts。

/** 单个义项 */
export type DictSense = {
	pos: string
	definition: string
	examples: string[]
	quotes: string[]
	synonyms: string
	antonyms: string
}

/** 一个读音及其义项 */
export type DictPronunciation = {
	pinyin: string
	zhuyin: string
	/** 语音播报文本（后端同音汉字映射；空串表示缺失，前端回退词头原文） */
	speak: string
	senses: DictSense[]
}

/** 一张字典卡片（某个词条 × 某本字典） */
export type DictCard = {
	source: string
	source_name: string
	lang: string
	word: string
	word_type: number
	pinyin: string
	zhuyin: string
	radical: string
	strokes: number
	traditional: string
	simplified: string
	pronunciations: DictPronunciation[]
}

/** 一个提取出的词条（纵向一页，对应多张横向字典卡片） */
export type DictSegment = {
	text: string
	match_key: string
	type: number
	type_name: string
	input_script: string
	default_card_index: number
	cards: DictCard[]
}

/** 字典来源与授权信息（帮助卡片） */
export type DictSourceInfo = {
	source_code: string
	name: string
	lang: string
	version: string
	license: string
	license_url: string
	attribution: string
	usage_notice: string
	source_url: string
	sort_order: number
}
