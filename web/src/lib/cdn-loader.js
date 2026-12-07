/**
 * 在线 CDN 依赖的公共加载器（审计 D5）。
 *
 * 之前 katex（math.js）、mermaid（mermaid.js）、pdf.js + jszip + docx-preview
 * （DocumentPreview.svelte）各自写了一份「插 <script> 等 onload」的代码，四件必须
 * 一致的事重复了三遍，改一处漏两处：
 *   - 版本固定：URL 里写死版本（不是 @latest），升级要显式改常量 —— 各调用点保留自己的常量；
 *   - 单次加载 + 并发去重：同一 URL 只插一次标签，并发调用共享同一个 promise；
 *   - 失败不缓存：失败后把缓存项清掉，允许下一次重试（否则一次网络抖动就把功能永久钉死）；
 *   - 全局变量就绪：UMD 脚本要等 window.<name> 真的出现才算成功，缺了就报错，
 *     而不是让调用点拿着 undefined 去渲染。
 *
 * 不合并的东西：CDN 内容的选择、渲染逻辑、失败后的 UI 兜底（各处不同）留在调用点。
 */

/** src -> Promise，成功缓存、失败清除（可重试） */
const scriptCache = new Map()
const cssCache = new Map()

function insertScript(src) {
  return new Promise((resolve, reject) => {
    const el = document.createElement('script')
    el.src = src
    el.onload = () => resolve()
    el.onerror = () => {
      // 失败时把标签摘掉：留着一个加载失败的 script 不会重试，还会让后续
      // 「同一个 src 已经插过」的判断误以为已经加载好
      el.remove()
      reject(new Error(`Failed to load ${src}`))
    }
    document.head.appendChild(el)
  })
}

/**
 * 加载一个 UMD 脚本并等它的全局变量就绪。
 *
 * @param src    CDN URL（版本写死在调用点的常量里）
 * @param global 脚本应当挂上的全局名（如 'katex' / 'mermaid' / 'docx'）
 * @returns Promise<globalValue>
 */
export function loadCdnScript(src, { global: globalName = null } = {}) {
  const cached = scriptCache.get(src)
  if (cached) return cached

  const request = Promise.resolve().then(async () => {
    if (globalName && window[globalName]) return window[globalName]
    await insertScript(src)
    if (!globalName) return undefined
    if (!window[globalName]) throw new Error(`${globalName} global missing`)
    return window[globalName]
  }).catch((err) => {
    scriptCache.delete(src)   // 允许下次重试
    throw err
  })

  scriptCache.set(src, request)
  return request
}

/** 按顺序加载多个脚本（docx-preview 依赖 jszip 先到位） */
export async function loadCdnScripts(entries) {
  let last
  for (const entry of entries) {
    last = typeof entry === 'string' ? await loadCdnScript(entry) : await loadCdnScript(entry.src, entry)
  }
  return last
}

/** 样式表单：同一 href 只挂一次，失败同样允许重试 */
export function loadCdnCss(href) {
  const cached = cssCache.get(href)
  if (cached) return cached
  if (document.querySelector(`link[href="${href}"]`)) return Promise.resolve()

  const request = new Promise((resolve, reject) => {
    const link = document.createElement('link')
    link.rel = 'stylesheet'
    link.href = href
    link.onload = () => resolve()
    link.onerror = () => {
      link.remove()
      reject(new Error(`Failed to load ${href}`))
    }
    document.head.appendChild(link)
  }).catch((err) => {
    cssCache.delete(href)
    throw err
  })

  cssCache.set(href, request)
  return request
}

/**
 * 远程 ESM（pdf.js 这类只有 ESM 产物的库）：同样「单次 + 去重 + 失败可重试」，
 * prepare 用来在拿到模块后做一次性的副作用配置（例如 workerSrc）。
 */
export function loadCdnModule(src, { prepare } = {}) {
  const cached = scriptCache.get(src)
  if (cached) return cached
  const request = import(/* @vite-ignore */ src)
    .then((mod) => {
      if (prepare) prepare(mod)
      return mod
    })
    .catch((err) => {
      scriptCache.delete(src)
      throw err
    })
  scriptCache.set(src, request)
  return request
}

/** 测试与热更新用：清空缓存，让下一次调用真的重新加载 */
export function resetCdnCache() {
  scriptCache.clear()
  cssCache.clear()
}
