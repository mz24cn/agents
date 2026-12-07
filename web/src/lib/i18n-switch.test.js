// @vitest-environment jsdom
/**
 * 语言切换的**同步**契约（撤销「en 字典按需动态加载」之后恢复的形态）。
 *
 * 背景：曾把英文字典拆成独立 chunk、切语言时才 `import()`，为此引入
 * `preloadLocale()/loadedLocales()/requestedLang` 与一整套异步时序守卫。那批改动的收益只有
 * 「产物尺寸变化」这一项可测，没有浏览器侧网络/耗时证据，已按用户要求退回（见
 * docs/frontend-codebase-audit-2026-12.md §18）。字典文件仍拆成 i18n-zh.js / i18n-en.js，
 * 但**静态 import**，所以恢复成拆分前的同步语义。
 *
 * 这里逐条对应原来 `i18n-lazy.test.js` 的 11 例，把断言换成同步形态：
 *   - 「字典未到位时 t() 仍是旧语言」→ 同步形态不存在这个中间帧：切完立刻是新文案；
 *   - 「字典到位后原子切换」→ 切完 `i18n.lang` 与 `localStorage` 同时就位；
 *   - 「缓存后第二次切换同步生效」→ 每一次切换都同步生效（更强）；
 *   - 「启动时偏好是非基础语言 → 后台预拉」→ 首帧直接就是偏好语言，无预拉步骤；
 *   - 「未知 locale 不破坏旧语言」→ 沿用 HEAD 语义：允许设进去，`t()` 回落基础字典（不渲染键名）；
 *   - 「LANGS 注册的每个语言都有字典」→ 保留（原来靠 loadedLocales 间接覆盖）。
 * 缺键返回键名本身这条由 lib/i18n-keys.test.js 守着，这里再兜一次底线。
 */
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { t, setLang, i18n, LANGS } from './i18n.svelte.js'

const ZH_TEXT = '取消'
const EN_TEXT = 'Cancel'

describe('语言切换：同步生效（不 await 就能读到新文案）', () => {
  beforeEach(() => setLang('zh'))

  it('默认基础语言 zh，且字典随模块同步可用', () => {
    expect(i18n.lang).toBe('zh')
    expect(t('cancel')).toBe(ZH_TEXT)
  })

  it("setLang('en') 之后不等任何 promise，t() 就是英文", () => {
    setLang('en')
    // 没有「字典还在飞」的中间帧：赋值即生效
    expect(i18n.lang).toBe('en')
    expect(t('cancel')).toBe(EN_TEXT)
  })

  it('切回 zh 同样同步（来回切都不会出现半截状态）', () => {
    setLang('en')
    setLang('zh')
    expect(t('cancel')).toBe(ZH_TEXT)
    setLang('en')
    expect(t('cancel')).toBe(EN_TEXT)
  })

  it('语言偏好写进 localStorage（刷新后不回退）', () => {
    setLang('en')
    expect(localStorage.getItem('lang')).toBe('en')
    setLang('zh')
    expect(localStorage.getItem('lang')).toBe('zh')
  })

  it('插值与缺键语义不变：插值照旧，缺键返回键名本身', () => {
    setLang('zh')
    expect(t('confirmDeleteTool', { id: 'x' })).toContain('x')
    const missing = 'i18n_switch_absent_key_4f7a'
    expect(t(missing)).toBe(missing)
    // 已知键在当前语言缺、但基础语言有 → 回落中文而不是渲染键名
    expect(t('cancel')).toBe(ZH_TEXT)
  })
})

describe('语言切换：LANGS 注册的每个语言都有字典', () => {
  it('每个注册语言都能立刻出文案，不会退化成键名', () => {
    const perLang = {}
    for (const { code } of LANGS) {
      setLang(code)
      perLang[code] = t('cancel')
      expect(perLang[code], `语言 ${code} 没有字典`).toBeTruthy()
      expect(perLang[code]).not.toBe('cancel')
    }
    // zh / en 的同一键文案不同 —— 防止两份字典被写成同一份
    expect(new Set(Object.values(perLang)).size).toBe(LANGS.length)
  })

  it('未知 code 沿用拆分前语义：设进去但 t() 回落基础字典（界面不渲染键名）', () => {
    setLang('zh')
    const before = t('cancel')
    setLang('fr')
    expect(i18n.lang).toBe('fr')
    expect(t('cancel')).toBe(before) // 回落 zh，而不是 '取消' 的键名 'cancel'
    setLang('zh')
  })
})

describe('撤销懒加载后的守卫：同步语义 + 同一模块图里的两份字典', () => {
  it('首帧就是偏好语言：没有「先渲染旧语言再跳一次」的预拉步骤', async () => {
    localStorage.setItem('lang', 'en')
    vi.resetModules()
    const fresh = await import('./i18n.svelte.js')
    expect(fresh.i18n.lang).toBe('en')
    // 关键差别：不等任何网络/微任务，第一次 t() 就已经是英文
    expect(fresh.t('cancel')).toBe(EN_TEXT)
    localStorage.setItem('lang', 'zh')
    vi.resetModules()
  })

  it('setLang 不同步返回 promise（调用点不 await 也必须生效）', () => {
    setLang('zh')
    const ret = setLang('en')
    // 撤销按需加载后，setLang 没有「等字典」这一段：返回值不是 thenable，
    // 赋值即完成 —— 老调用点 `onclick={() => setLang(code)}` 的语义就是这个。
    expect(ret).toBeUndefined()
    expect(i18n.lang).toBe('en')
    expect(t('cancel')).toBe(EN_TEXT)
    setLang('zh')
  })

  it('两份字典键集仍然一致（由 i18n-keys.test.js 主守，这里兜底线）', async () => {
    const zh = await import('./i18n-zh.js')
    const en = await import('./i18n-en.js')
    const zk = Object.keys(zh.default)
    const ek = Object.keys(en.default)
    expect(zk.length).toBeGreaterThan(500)
    expect(zk.length).toBe(ek.length)
    expect(zk.filter(k => !ek.includes(k))).toEqual([])
    expect(ek.filter(k => !zk.includes(k))).toEqual([])
  })
})
