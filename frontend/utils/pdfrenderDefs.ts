// PDF 引擎共享类型（类型抽离到 .ts：HBuilderX 5.33 的 UTS 编译器对 type-only 导入会改写为 *.ts 路径）

/** PDF 打开结果 */
export type PdfOpenInfo = {
	/** 状态：ok / passwordRequired / passwordWrong / corrupt / unsupported */
	status: string
	/** 总页数（status=ok 时有效；加密未解锁 / 端不支持时为 0） */
	pageCount: number
	/** 首页宽（PDF point）；0 表示未知（A4 595 兜底） */
	pageWidth: number
	/** 首页高（PDF point）；0 表示未知（A4 842 兜底） */
	pageHeight: number
}

/** Web 端 PDF 会话（仅 WEB 编译；按页渲染返回 dataURL） */
export type WebPdfHandle = {
	/** 总页数 */
	pageCount: number
	/** 首页宽（PDF point） */
	pageWidth: number
	/** 首页高（PDF point） */
	pageHeight: number
	/** 渲染指定页（0-based）为 JPEG dataURL；targetWidth 为目标像素宽 */
	renderPage : (index : number, targetWidth : number) => Promise<string>
	/** 关闭文档释放资源 */
	close : () => void
}
