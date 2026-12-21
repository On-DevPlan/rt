import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  DEFAULT_OPTIONS,
  dataUrlBytes,
  downloadDataUrl,
  fetchHealth,
  rectifyImage
} from '../services/docCropApi.js'
import styles from './DocCropPage.module.css'

const PAGE_OPTIONS = [
  { value: 'auto', label: '自动识别', hint: '按内容自动判定版式与朝向：身份证/卡证 → 85.6×54mm；竖版文档 → A4 高 297mm；其他横向文档按实测比例。' },
  { value: 'idcard', label: '身份证/卡证', hint: '横版卡证：长边保持水平，只在 0°/180° 中判正立，输出按国标 85.6×54mm 归一化。' },
  { value: 'a4', label: 'A4 文档', hint: '竖版文档：长边转竖直（ccw90/cw90 或 0°/180°），输出高 297mm、宽按实测比例。' }
]

const DPI_OPTIONS = [
  { value: 150, label: '150 草稿' },
  { value: 300, label: '300 标准' },
  { value: 450, label: '450 高清' },
  { value: 600, label: '600 超清' }
]

const ROTATE_OPTIONS = ['auto', '0', '90', '180', '270']

const VIEWS = [
  { value: 'enhanced', label: '增强扫描件', fileSuffix: 'enhanced' },
  { value: 'color', label: '原彩矫正图', fileSuffix: 'color' },
  { value: 'overlay', label: '检测框（原图）', fileSuffix: 'detect' }
]

const CORNER_NAMES = ['TL', 'TR', 'BR', 'BL']

function fmtBytes(n) {
  if (!n) return '—'
  if (n >= 1024 * 1024) return `${(n / 1024 / 1024).toFixed(2)} MB`
  return `${Math.max(1, Math.round(n / 1024))} KB`
}

function optionLabel(list, value) {
  return list.find((item) => item.value === value)?.label ?? String(value)
}

export default function DocCropPage() {
  const [file, setFile] = useState(null)
  const [previewUrl, setPreviewUrl] = useState('')
  const [options, setOptions] = useState(DEFAULT_OPTIONS)
  const [result, setResult] = useState(null)
  const [runOptions, setRunOptions] = useState(null)
  const [view, setView] = useState('enhanced')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [dragging, setDragging] = useState(false)
  const [health, setHealth] = useState({ status: 'loading', data: null })
  const inputRef = useRef(null)

  // 切换/卸载时回收 objectURL
  useEffect(() => () => {
    if (previewUrl) URL.revokeObjectURL(previewUrl)
  }, [previewUrl])

  // 后端模型就绪状态（缺权重时提示首次调用会自动下载）
  useEffect(() => {
    let alive = true
    fetchHealth()
      .then((data) => { if (alive) setHealth({ status: 'ok', data }) })
      .catch(() => { if (alive) setHealth({ status: 'error', data: null }) })
    return () => { alive = false }
  }, [])

  const pickFile = useCallback((f) => {
    if (!f) return
    if (!f.type.startsWith('image/')) {
      setError('请选择图片文件（JPG / PNG / WebP 等）')
      return
    }
    setFile(f)
    setPreviewUrl(URL.createObjectURL(f))
    setResult(null)
    setRunOptions(null)
    setError('')
  }, [])

  const onDrop = useCallback((e) => {
    e.preventDefault()
    setDragging(false)
    pickFile(e.dataTransfer.files?.[0])
  }, [pickFile])

  const setOption = (key, value) => setOptions((o) => ({ ...o, [key]: value }))

  const handleRun = async () => {
    if (!file || loading) return
    setLoading(true)
    setError('')
    const snapshot = { ...options }
    try {
      const res = await rectifyImage(file, snapshot)
      setResult(res)
      setRunOptions(snapshot)
      setView(res.ok && res.images?.enhanced ? 'enhanced' : res.ok ? 'color' : 'overlay')
    } catch (e) {
      setError(e.message)
    } finally {
      setLoading(false)
    }
  }

  const dirty = !!(result && runOptions && JSON.stringify(runOptions) !== JSON.stringify(options))

  const availableViews = useMemo(() => {
    if (!result?.ok) return []
    return VIEWS.filter((v) => !!result.images?.[v.value])
  }, [result])

  const activeView = availableViews.find((v) => v.value === view) || availableViews[0] || null
  const activeImage = activeView ? result.images[activeView.value] : null

  const handleDownload = () => {
    if (!activeImage || !activeView) return
    const base = (file?.name || 'image').replace(/\.[^.]+$/, '')
    const pagePart = result?.page || 'crop'
    downloadDataUrl(activeImage, `${base}_${pagePart}_${activeView.fileSuffix}.jpg`)
  }

  const pageHint = PAGE_OPTIONS.find((p) => p.value === options.page)?.hint || ''
  const healthData = health.data

  const stats = result?.ok ? [
    { label: '输出尺寸', value: `${result.width} × ${result.height} px` },
    { label: '像素密度', value: `${result.dpi || options.dpi} dpi${result.output_normalized ? ' · 标准尺寸归一化' : ''}` },
    {
      label: '实测宽高比',
      value: `${Number(result.aspect).toFixed(3)}（标准 ${Number(result.expected_aspect).toFixed(3)}）`
    },
    {
      label: '残余倾斜',
      value: result.skew_after_deg == null ? '—' : `${Math.abs(result.skew_after_deg).toFixed(2)}°`
    },
    { label: '命中模型', value: result.model || '—' },
    { label: '后端耗时', value: `${Number(result.elapsed_seconds || 0).toFixed(1)} s` },
    { label: '当前视图大小', value: fmtBytes(dataUrlBytes(activeImage)) }
  ] : []

  return (
    <div className={styles.layout}>
      <section className="panel">
        <h3>1 · 上传证件 / 文档照片</h3>
        {healthData && !healthData.ready && (
          <p className={styles.noticeBox}>
            后端模型权重尚未就绪（缺失：{healthData.missing?.join('、') || '全部'}）。首次调用时会自动从 docsaid.org
            下载约 101MB 并校验 SHA-256（宿主机卷缓存，之后不再重复下载），请稍等片刻后重试。
          </p>
        )}
        <div
          className={`${styles.dropzone}${dragging ? ` ${styles.dropzoneActive}` : ''}`}
          onClick={() => inputRef.current?.click()}
          onDragOver={(e) => { e.preventDefault(); setDragging(true) }}
          onDragLeave={() => setDragging(false)}
          onDrop={onDrop}
          role="button"
          tabIndex={0}
          onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') inputRef.current?.click() }}
        >
          {previewUrl ? (
            <img className={styles.preview} src={previewUrl} alt="源图预览" />
          ) : (
            <p className={styles.dropHint}>
              点击选择 或 拖入图片<br />
              <span>身份证 / 卡证 / A4 表单 / 纸质文档照片，≤ 25MB</span>
            </p>
          )}
        </div>
        <input
          ref={inputRef}
          type="file"
          accept="image/*"
          hidden
          onChange={(e) => { pickFile(e.target.files?.[0]); e.target.value = '' }}
        />
        {file && (
          <p className={styles.fileMeta}>
            <span className="mono">{file.name}</span>
            <span>{fmtBytes(file.size)}</span>
          </p>
        )}

        <h3 className={styles.sectionTitle}>2 · 裁剪参数</h3>
        <div className={styles.optionList}>
          <div className={styles.optionBlock}>
            <span className={styles.optionLabel}>版式</span>
            <div className={styles.chips}>
              {PAGE_OPTIONS.map((p) => (
                <button
                  key={p.value}
                  type="button"
                  className={`${styles.chip}${options.page === p.value ? ` ${styles.chipActive}` : ''}`}
                  onClick={() => setOption('page', p.value)}
                >
                  {p.label}
                </button>
              ))}
            </div>
            <span className={styles.hint}>{pageHint}</span>
          </div>

          <div className={styles.optionBlock}>
            <span className={styles.optionLabel}>输出分辨率</span>
            <div className={styles.chips}>
              {DPI_OPTIONS.map((d) => (
                <button
                  key={d.value}
                  type="button"
                  className={`${styles.chip}${options.dpi === d.value ? ` ${styles.chipActive}` : ''}`}
                  onClick={() => setOption('dpi', d.value)}
                >
                  {d.label}
                </button>
              ))}
            </div>
          </div>

          <div className={styles.optionBlock}>
            <span className={styles.optionLabel}>朝向</span>
            <div className={styles.chips}>
              {ROTATE_OPTIONS.map((r) => (
                <button
                  key={r}
                  type="button"
                  className={`${styles.chip}${options.rotate === r ? ` ${styles.chipActive}` : ''}`}
                  onClick={() => setOption('rotate', r)}
                >
                  {r === 'auto' ? '自动（OSD）' : `${r}°`}
                </button>
              ))}
            </div>
            <span className={styles.hint}>自动：用 tesseract OSD 判断朝向；识别不准时可手动指定顺时针旋转角度。</span>
          </div>

          <div className={styles.optionBlock}>
            <span className={styles.optionLabel}>后处理</span>
            <div className={styles.switchRow}>
              <label className={styles.switch} title="用印刷直线（表格线/文字行）做仿射微调，把内容对齐到水平/竖直">
                <input
                  type="checkbox"
                  checked={options.deskew}
                  onChange={(e) => setOption('deskew', e.target.checked)}
                />
                内容对齐去斜
              </label>
              <label className={styles.switch} title="生成灰度扫描件效果（A4 去阴影+提亮；卡证只做白场拉伸，保留底纹）">
                <input
                  type="checkbox"
                  checked={options.enhance}
                  onChange={(e) => setOption('enhance', e.target.checked)}
                />
                生成增强扫描件
              </label>
            </div>
          </div>
        </div>

        <div className={styles.actions}>
          <button type="button" className={styles.primaryBtn} disabled={!file || loading} onClick={handleRun}>
            {loading ? '检测四边并拉正中…' : '✂ 检测并裁剪主体'}
          </button>
          <button type="button" className={styles.ghostBtn} onClick={() => setOptions(DEFAULT_OPTIONS)}>
            重置参数
          </button>
        </div>
        {loading && (
          <p className={styles.privacyNote}>
            正在多模型网格搜索四角 → 边缘精修 → 判朝向 → 透视拉正 / 增强，通常需要 5–15 秒，请勿关闭页面。
          </p>
        )}
        {error && <p className={styles.errorBox}>{error}</p>}
        <p className={styles.privacyNote}>
          🔒 无状态服务：图片只在内存里处理并直接返回结果，不落盘、不存储；检测前后的图片都不会保存到服务器。
        </p>
      </section>

      {result ? (
        <section className="panel">
          <div className="toolbar">
            <h3 style={{ margin: 0 }}>裁剪结果</h3>
            {result.status === 'ok' && (
              <span className={`${styles.badge} ${styles.badgeOk}`}>✓ 已矫正</span>
            )}
            {result.status === 'ok_clipped' && (
              <span className={`${styles.badge} ${styles.badgeWarn}`}>⚠ 已矫正 · 有裁切</span>
            )}
            {result.status === 'failed' && (
              <span className={`${styles.badge} ${styles.badgeFail}`}>✕ 未检出主体</span>
            )}
            {result.page_label && <span className="tag">{result.page_label}</span>}
            {result.ok && activeView && (
              <span className={styles.meta}>
                {optionLabel(PAGE_OPTIONS, result.page_requested)} → {activeView.label}
              </span>
            )}
            <span className={styles.spring} />
            {result.ok && (
              <button
                type="button"
                className={styles.primaryBtn}
                onClick={handleDownload}
                disabled={!activeImage}
              >
                ⬇ 下载{activeView ? activeView.label : '裁剪图'}
              </button>
            )}
          </div>

          {dirty && (
            <p className={styles.staleNote}>
              左侧参数已修改：点击「检测并裁剪主体」重新生成后生效。
            </p>
          )}

          {result.ok ? (
            <>
              {result.warnings?.length > 0 && (
                <ul className={styles.warningList}>
                  {result.warnings.map((w, i) => (
                    <li key={i} className={styles.warningItem}>⚠ {w}</li>
                  ))}
                </ul>
              )}

              <div className={styles.viewTabs} role="tablist" aria-label="结果视图">
                {availableViews.map((v) => (
                  <button
                    key={v.value}
                    type="button"
                    role="tab"
                    aria-selected={activeView?.value === v.value}
                    className={`${styles.viewTab}${activeView?.value === v.value ? ` ${styles.viewTabActive}` : ''}`}
                    onClick={() => setView(v.value)}
                  >
                    {v.label}
                  </button>
                ))}
              </div>

              <div className={styles.stage}>
                {activeImage
                  ? <img className={styles.stageImg} src={activeImage} alt={activeView?.label || '裁剪结果'} />
                  : <p className={styles.meta}>该视图暂无图片</p>}
              </div>

              <div className={styles.statsGrid}>
                {stats.map((s) => (
                  <div key={s.label} className={styles.statCard}>
                    <div className={styles.statLabel}>{s.label}</div>
                    <div className={styles.statValue}>{s.value}</div>
                  </div>
                ))}
              </div>

              <details className={styles.details}>
                <summary>检测细节（四角坐标 · 模型置信度）</summary>
                <div className={styles.detailGrid}>
                  <div>精修后四角（原图像素坐标，TL / TR / BR / BL）：</div>
                  {(result.corners || []).map((pt, i) => (
                    <div key={i} className={styles.cornerRow}>
                      <span>{CORNER_NAMES[i]}</span>
                      <span>({Number(pt[0]).toFixed(1)}, {Number(pt[1]).toFixed(1)})</span>
                    </div>
                  ))}
                  {result.detect && (
                    <div>
                      模型 {result.detect.model} · canvas {result.detect.canvas} · margin {result.detect.margin}
                      · 四角峰值 {(result.detect.peaks || []).map((p) => Number(p).toFixed(2)).join(' / ')}
                      · 边缘支撑 {Number(result.detect.edge_support).toFixed(2)}
                    </div>
                  )}
                </div>
              </details>
            </>
          ) : (
            <div className="empty-card" style={{ marginTop: 12 }}>
              <h3>没有检测到完整主体</h3>
              <p>{result.message}</p>
              <p style={{ marginTop: 8 }}>
                建议：让纸张 / 卡证的四个角都落在画面内并四周留一点边距；或把左侧「版式」切换为
                「身份证/卡证」「A4 文档」，或手动指定旋转角度后再试一次。
              </p>
            </div>
          )}
        </section>
      ) : (
        <section className="empty-card">
          <h3>裁剪结果将显示在这里</h3>
          <p>
            流程：多模型 × 多配置网格检测四角（DocAligner ONNX，纯 CPU）→ 梯度边缘精修 → 自动判定版式与朝向
            （tesseract OSD）→ 透视拉正 + 印刷直线内容对齐 → 可选增强扫描件。
          </p>
          <p style={{ marginTop: 10 }}>
            上传身份证或文档照片并点击「检测并裁剪主体」后，可切换查看增强扫描件 / 原彩矫正图 / 检测框叠加，
            并一键下载当前视图；服务无状态，图片不落盘。
          </p>
        </section>
      )}
    </div>
  )
}