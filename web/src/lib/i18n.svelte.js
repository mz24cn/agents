// i18n.svelte.js — 零依赖多语言方案
// 新增语言：在 lib/i18n-<code>.js 里加一份字典，并在 LANGS / translations 里注册即可。
//
// 契约（与拆分前一致，全同步）：
//   - `t()` 是同步函数：当前语言字典 → 缺键回落基础语言 zh → 再缺就返回键名本身（Q3 决策）。
//   - `setLang()` 同步生效：赋值 `i18n.lang` 并写 localStorage，调用点（AuthDialog、
//     SetupPage）就是 `onclick={() => setLang(code)}`，不 await，也不该需要 await。
//   - 两套字典都在同一个包/同一个模块图里，所以切语言不存在「字典还在飞」的中间帧。
//
// 字典按语言拆成 i18n-zh.js / i18n-en.js 两个文件只是为了可读性与键位守卫
// （lib/i18n-keys.test.js 按文件比较键集），**导入是静态的**。曾把 en 改成动态
// import（独立 chunk、切语言时再拉），但没有浏览器侧的加载耗时证据支撑，已按用户要求
// 退回，见 docs/frontend-codebase-audit-2026-12.md §18。

import zh from './i18n-zh.js'
import en from './i18n-en.js'

export const LANGS = [
  { code: 'zh', label: '中文' },
  { code: 'en', label: 'English' },
]

/** 基础语言：也是缺键回落的兜底（与拆分前一致） */
const BASE_LOCALE = 'zh'

const translations = { zh, en }

// 从 localStorage 读取初始语言，默认中文
const saved = typeof localStorage !== 'undefined' ? localStorage.getItem('lang') : null
export const i18n = $state({ lang: saved || BASE_LOCALE })

/**
 * 翻译函数，支持简单插值：t('removeFile', { name: 'foo.png' })
 * 契约：当前语言字典 → 缺键回落基础语言 → 再缺就返回键名本身。
 * @param {string} key
 * @param {Record<string, string|number>} [vars]
 */
export function t(key, vars) {
  const dict = translations[i18n.lang] ?? translations[BASE_LOCALE]
  let str = dict[key] ?? translations[BASE_LOCALE][key] ?? key
  if (vars) {
    for (const [k, v] of Object.entries(vars)) {
      str = str.replaceAll(`{${k}}`, v)
    }
  }
  return str
}

/**
 * 切换语言：同步生效（`setLang('zh')` 之后立刻 `t()` 就是新文案）。
 * 未知 code 沿用拆分前的语义 —— 允许设进去，`t()` 回落到基础语言，界面不会渲染键名。
 * @param {string} code
 */
export function setLang(code) {
  i18n.lang = code
  if (typeof localStorage !== 'undefined') {
    localStorage.setItem('lang', code)
  }
}
