<script>
  import { themeState } from '$lib/theme.svelte.js'
  import { t } from '$lib/i18n.svelte.js'
  import { apiFetch } from '$lib/api.js'
  import { loadCdnModule, loadCdnScripts } from '$lib/cdn-loader.js'

  /**
   * 文档预览组件（PDF / DOCX）
   *
   * CDN 库全部按需动态加载：
   * - PDF  用 dynamic import() 加载固定版本的 pdfjs-dist legacy 构建
   *        （主构建依赖 ES2026 API `Map.prototype.getOrInsertComputed`，
   *         Chrome 140 及以下不支持；legacy 构建带转译 polyfill，兼容旧浏览器）
   * - DOCX 用 <script> 注入加载固定版本的 jszip + docx-preview（UMD 全局）
   *
   * Props:
   * - file: { name, path } 待预览文件
   * - url:  内容下载地址（workspaceApi.content）
   */
  let { file = null, url = '' } = $props()

  // 版本固定（不是 @latest）：CDN 内容可复现，升级需显式改这三行。
  const PDFJS_BASE = 'https://cdn.jsdelivr.net/npm/pdfjs-dist@6.5.438/legacy/build/'
  const JSZIP_SRC = 'https://cdn.jsdelivr.net/npm/jszip@3.10.2/dist/jszip.min.js'
  const DOCX_PREVIEW_SRC = 'https://cdn.jsdelivr.net/npm/docx-preview@0.4.1/dist/docx-preview.min.js'

  // CDN 库的「同一 URL 只加载一次 / 并发去重 / 失败可重试」在 lib/cdn-loader.js：
  // 重复打开预览不会重复下载，一次网络抖动也不会把这个预览永久钉在错误态。

  // loading | ready | error
  let status = $state('loading')
  let errorMessage = $state('')
  let container

  let pdfDoc = null
  let pdfPages = [] // [{ pageNum, viewport, canvas }]
  let loadSeq = 0
  let redrawToken = 0


  function loadPdfjs() {
    // pdf.js 只有 ESM 产物：远程 dynamic import，prepare 里挂 workerSrc。
    // 缓存与「失败清掉以便下次重试」由 lib/cdn-loader.js 统一负责。
    return loadCdnModule(PDFJS_BASE + 'pdf.min.mjs', {
      prepare: (m) => { m.GlobalWorkerOptions.workerSrc = PDFJS_BASE + 'pdf.worker.min.mjs' },
    })
  }

  function loadDocxLibs() {
    // jszip 必须先到：docx-preview 在求值时就要 JSZip。两个库的全局就绪判断
    // （JSZip / docx）与「单次加载 + 并发去重 + 失败可重试」都在 lib/cdn-loader.js。
    return loadCdnScripts([{ src: JSZIP_SRC, global: 'JSZip' }, { src: DOCX_PREVIEW_SRC, global: 'docx' }])
      .then((docx) => {
        if (!docx?.renderAsync) throw new Error('docx-preview unavailable')
        return docx
      })
  }

  function isPdf(name) {
    return /\.pdf$/i.test(name || '')
  }

  function isDocx(name) {
    return /\.docx$/i.test(name || '')
  }

  function pdfBackground() {
    return themeState.current === 'dark' ? '#1e1e1e' : '#ffffff'
  }

  async function renderPdf(pdfjs, url) {
    const doc = await pdfjs.getDocument({ url, rangeChunkSize: 65536 }).promise
    if (!container) {
      doc.destroy?.()
      return
    }
    pdfDoc = doc
    pdfPages = []
    const maxWidth = Math.max((container.clientWidth || 800) - 48, 200)
    for (let i = 1; i <= doc.numPages; i++) {
      if (!container) return
      const page = await doc.getPage(i)
      if (!container) return
      const base = page.getViewport({ scale: 1 })
      const scale = Math.min(maxWidth / base.width, 2)
      const viewport = page.getViewport({ scale })
      const canvas = document.createElement('canvas')
      canvas.width = Math.floor(viewport.width)
      canvas.height = Math.floor(viewport.height)
      canvas.className = 'doc-pdf-page'
      const wrap = document.createElement('div')
      wrap.className = 'doc-pdf-page-wrap'
      wrap.appendChild(canvas)
      // pdf.js 把 canvas 画进容器，节点不在 Svelte 的 DOM 管理范围内。
      // eslint-disable-next-line svelte/no-dom-manipulating
      container.appendChild(wrap)
      pdfPages.push({ pageNum: i, viewport, canvas })
      await page.render({ canvasContext: canvas.getContext('2d'), viewport, background: pdfBackground() }).promise
      page.cleanup?.()
    }
    status = 'ready'
  }

  async function renderDocx(docx, blob) {
    if (!container) return
    await docx.renderAsync(blob, container, undefined, {
      ignoreFonts: true,
      inWrapper: false,
    })
    status = 'ready'
  }

  // 主加载流程：file / url / container 任一变化时重跑
  $effect(() => {
    const c = container
    const f = file
    const u = url
    if (!c || !f || !u) return

    const seq = ++loadSeq
    status = 'loading'
    errorMessage = ''
    // 同上：pdf 页容器整块由 pdf.js 拥有，切文档时直接清空。
    // eslint-disable-next-line svelte/no-dom-manipulating
    container.innerHTML = ''
    if (pdfDoc) {
      pdfDoc.destroy?.()
      pdfDoc = null
    }
    pdfPages = []

    const run = async () => {
      try {
        if (isPdf(f.name)) {
          const pdfjs = await loadPdfjs()
          if (seq !== loadSeq || !container) return
          // URL mode: pdf.js issues RFC 7233 Range requests (the server
          // replies 206 + Content-Range) and fetches pages in parallel —
          // much faster for large PDFs than one full ArrayBuffer download.
          await renderPdf(pdfjs, u)
        } else if (isDocx(f.name)) {
          const docx = await loadDocxLibs()
          if (seq !== loadSeq || !container) return
          // 取 DOCX 字节走 apiFetch（FE-07）：这是 /v1/workspace/content，未登录时应当
          // 触发登录重试；PDF 那条更特殊，Range 请求由 pdf.js 自己发，不经这里。
          const res = await apiFetch(u)
          if (!res.ok) throw new Error(`HTTP ${res.status}`)
          if (seq !== loadSeq || !container) return
          const blob = await res.blob()
          if (seq !== loadSeq || !container) return
          await renderDocx(docx, blob)
        } else {
          throw new Error('unsupported file type')
        }
      } catch (err) {
        if (seq !== loadSeq) return
        errorMessage = err?.message || String(err)
        status = 'error'
      }
    }
    run()

    return () => {
      loadSeq++
      if (pdfDoc) {
        pdfDoc.destroy?.()
        pdfDoc = null
      }
      pdfPages = []
    }
  })

  // 主题切换时仅重绘已渲染的 PDF 页面（不重新解析文档）
  $effect(() => {
    void themeState.current
    const token = ++redrawToken
    if (!pdfDoc || pdfPages.length === 0) return
    const bg = pdfBackground()
    ;(async () => {
      for (const p of pdfPages) {
        if (token !== redrawToken) return
        try {
          const page = await pdfDoc.getPage(p.pageNum)
          if (token !== redrawToken) return
          await page.render({ canvasContext: p.canvas.getContext('2d'), viewport: p.viewport, background: bg }).promise
          page.cleanup?.()
        } catch {
          return
        }
      }
    })()
  })
</script>

<div class="doc-preview" bind:this={container}>
  {#if status === 'loading'}
    <div class="doc-preview-state">
      <span class="doc-preview-spinner"></span>
      <span>{t('previewLoading')}</span>
    </div>
  {:else if status === 'error'}
    <div class="doc-preview-state doc-preview-error">
      <div>⚠️ {t('previewFailed')}</div>
      <div class="doc-preview-error-detail">{t('previewFailedDetail')}</div>
      {#if errorMessage}
        <div class="doc-preview-error-detail">{errorMessage}</div>
      {/if}
    </div>
  {/if}
</div>

<style>
  .doc-preview {
    flex: 1;
    overflow: auto;
    padding: 16px;
    background: var(--bg);
  }

  .doc-preview-state {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 12px;
    color: var(--text-secondary, var(--text));
    font-size: 0.9rem;
    min-height: 200px;
  }

  .doc-preview-spinner {
    width: 22px;
    height: 22px;
    border: 2px solid var(--border);
    border-top-color: var(--accent, #4a90d9);
    border-radius: 50%;
    animation: doc-preview-spin 0.8s linear infinite;
  }

  @keyframes doc-preview-spin {
    to {
      transform: rotate(360deg);
    }
  }

  .doc-preview-error {
    color: var(--danger, #e5484d);
  }

  .doc-preview-error-detail {
    color: var(--text-secondary, var(--text));
    font-size: 0.8rem;
    word-break: break-all;
    max-width: 80%;
    text-align: center;
  }

  :global(.doc-pdf-page-wrap) {
    display: flex;
    justify-content: center;
    margin-bottom: 16px;
  }

  :global(.doc-pdf-page) {
    max-width: 100%;
    height: auto;
    background: #ffffff;
    box-shadow: 0 1px 6px rgba(0, 0, 0, 0.25);
    border-radius: 2px;
  }

  :global([data-theme='dark'] .doc-pdf-page) {
    box-shadow: 0 1px 6px rgba(0, 0, 0, 0.6);
  }

  /* docx-preview 生成的文档结构微调（inWrapper: false 时直接渲染 section.docx） */
  :global(.docx-wrapper) {
    background: transparent !important;
    padding: 0 !important;
  }

  :global(.docx-wrapper > section.docx),
  :global(.doc-preview > section.docx) {
    box-shadow: 0 1px 6px rgba(0, 0, 0, 0.2);
    margin: 0 auto 16px;
  }
</style>
