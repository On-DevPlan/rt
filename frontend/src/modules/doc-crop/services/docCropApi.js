/**
 * Doc crop API client — 上传证件/文档照片 → 后端 DocAligner ONNX 检测主体四边 + 透视拉正 → 返回裁剪结果。
 * 服务无状态：图片只在内存里处理，不落盘、不保存。
 */

const API_BASE = '/api/doc-crop'

export const DEFAULT_OPTIONS = {
  page: 'auto',      // auto | idcard | a4
  dpi: 300,          // 72 ~ 600
  deskew: true,      // 用印刷直线做残余倾斜/剪切微调
  enhance: true,     // 生成增强扫描件
  rotate: 'auto'     // auto | 0 | 90 | 180 | 270
}

/** 后端模型/引擎状态（GET /api/doc-crop/health） */
export async function fetchHealth() {
  const res = await fetch(`${API_BASE}/health`)
  if (!res.ok) throw new Error(`health HTTP ${res.status}`)
  return res.json()
}

/**
 * 上传图片并裁剪主体。
 * @param {File} file
 * @param {{page?:string, dpi?:number, deskew?:boolean, enhance?:boolean, rotate?:string}} options
 * @returns {Promise<object>} 后端 RectifyResponse（ok/status/message/page/model/width/height/warnings/images...）
 *   检测失败（HTTP 422 且带完整结果体）时不抛错，直接返回 { ok:false, status:'failed', ... } 由页面展示。
 */
export async function rectifyImage(file, options = {}) {
  const opts = { ...DEFAULT_OPTIONS, ...options }
  const params = new URLSearchParams({
    mode: 'json',
    page: opts.page,
    output: 'enhanced',
    dpi: String(opts.dpi),
    deskew: String(!!opts.deskew),
    enhance: String(!!opts.enhance),
    rotate: opts.rotate
  })
  const form = new FormData()
  form.append('file', file)

  let res
  try {
    res = await fetch(`${API_BASE}/rectify?${params.toString()}`, { method: 'POST', body: form })
  } catch (e) {
    const err = new Error('无法连接后端服务，请确认服务已启动')
    err.cause = e
    throw err
  }

  let body = null
  try {
    body = await res.json()
  } catch {
    body = null
  }

  if (!res.ok) {
    // 422 + 完整结果体 = 未检出主体：当作正常结果返回，让页面展示失败原因与建议
    if (res.status === 422 && body && typeof body === 'object' && 'status' in body && 'images' in body) {
      return body
    }
    const detail = body && (body.detail ?? body.message)
    let msg = `请求失败（HTTP ${res.status}）`
    if (typeof detail === 'string') msg = detail
    else if (Array.isArray(detail)) msg = detail.map((d) => d.msg || JSON.stringify(d)).join('; ')
    else if (detail) msg = JSON.stringify(detail)
    const err = new Error(msg)
    err.status = res.status
    throw err
  }
  return body
}

/** data:image/jpeg;base64,... → Blob */
export function dataUrlToBlob(dataUrl) {
  const [head, b64] = dataUrl.split(',', 2)
  const mime = /data:([^;]+)/.exec(head)?.[1] || 'image/jpeg'
  const bin = atob(b64 || '')
  const bytes = new Uint8Array(bin.length)
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i)
  return new Blob([bytes], { type: mime })
}

/** 触发浏览器下载（纯前端 Blob，不经过任何服务器存储） */
export function downloadDataUrl(dataUrl, filename) {
  const blob = dataUrlToBlob(dataUrl)
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 1000)
}

/** 从结果 data URL 估算字节数（base64 解码长度） */
export function dataUrlBytes(dataUrl) {
  if (!dataUrl) return 0
  const b64 = dataUrl.split(',', 2)[1] || ''
  const pad = b64.endsWith('==') ? 2 : b64.endsWith('=') ? 1 : 0
  return Math.max(0, Math.floor((b64.length * 3) / 4) - pad)
}