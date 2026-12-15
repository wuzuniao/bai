// .doc → .docx 转换结果（抽离到 .ts：UTS 类型跨 .uts 导入在 HBuilderX 5.33 下不稳定）
export type DocConvertResult = {
	/** 转换后 .docx 的本地临时路径（调用方导入后需 cleanupDocConvertTemp） */
	path: string
	/** 转换后 .docx 字节数 */
	size: number
}
