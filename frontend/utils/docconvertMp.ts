import { convertDocToDocx } from '@quirekit/lit-doc'

/** 微信小程序逻辑层：无 Worker，主线程调用 lit-doc 核心转换（结果复制为独立 ArrayBuffer） */
export async function convertDocBytesMp(bytes : Uint8Array) : Promise<ArrayBuffer> {
	const res = await convertDocToDocx(bytes)
	const docx = res.docx
	return docx.buffer.slice(docx.byteOffset, docx.byteOffset + docx.byteLength)
}
