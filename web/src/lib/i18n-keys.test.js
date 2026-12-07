/**
 * i18n 键位守卫（审计 FE-06 / §11 Q3）。
 *
 * 三件事各自独立，但都靠同一条源码扫描才能防漂移：
 *   1. zh / en 两套字典的键集合必须一致 —— 曾经 en 少 11 个 `toolTest*`
 *      （`ToolCallTestPage` 在英文界面直接显示中文）；
 *   2. 曾经使用但两边都没有的键（`send` / `splitView` / `unifiedView`）必须存在，
 *      否则界面渲染出键名本身；
 *   3. `t()` 缺键返回**键名**（truthy），所以 `t('x') || '兜底'` 里的 `||` 分支
 *      永远不会执行 —— 看着有兜底其实没有。用户决策（Q3）保留"缺键返回键名"，
 *      于是这类写法必须清掉，这里守住它不回流。
 *
 * 用源码扫描 + 纯文本解析而不是挂载组件：字典按语言分文件（zh、en 都是静态 import），跨 40+ 组件的
 * `t()` 调用点也不可能逐个挂载；与 api-wiring.test.js / label-session-contract.test.js
 * 同一套取舍（防止"代码被改回去"而不是证明运行时行为）。
 */
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { describe, it, expect } from 'vitest'
import { t } from './i18n.svelte.js'

const SRC = join(__dirname, '..')

/**
 * 取某个语言字典的键名列表（缩进 4 空格的 `key:` 形式）。
 * 字典分在两个文件里（zh / en 各一个）：两者都是静态 import —— 原先「en 按需动态 import」因缺少性能证据已撤销。
 */
function keysOf(localeFile) {
  const text = readFileSync(join(SRC, 'lib', localeFile), 'utf8')
  return text.match(/^ {4}([A-Za-z][A-Za-z0-9_]*):/gm)?.map(line => line.trim().slice(0, -1)) || []
}

const zhKeys = keysOf('i18n-zh.js')
const enKeys = keysOf('i18n-en.js')

describe('i18n 字典键位', () => {
  it('zh / en 键集合完全一致（缺哪个都算回归）', () => {
    const onlyZh = zhKeys.filter(k => !enKeys.includes(k)).sort()
    const onlyEn = enKeys.filter(k => !zhKeys.includes(k)).sort()
    expect({ onlyInZh: onlyZh, onlyInEn: onlyEn }).toEqual({ onlyInZh: [], onlyInEn: [] })
    // 两套字典规模相等且非空，防止上面的解析退化成空数组。
    expect(zhKeys.length).toBe(enKeys.length)
    expect(zhKeys.length).toBeGreaterThan(500)
  })

  it('曾经缺失、但代码在用的键两边都在', () => {
    // AskUserDialog 的发送按钮 + FileDiffViewer 的视图切换（两边都没有过时，界面显示键名）
    // ToolCallTestPage 的 11 个 toolTest*（en 缺时，英文界面显示中文）
    const mustHave = [
      'send', 'splitView', 'unifiedView',
      'toolTestButton', 'toolTestTitle', 'toolTestArgs', 'toolTestSubmit',
      'toolTestRunning', 'toolTestSuccess', 'toolTestFailed', 'toolTestMcpRoute',
      'toolTestWorkspaceHint', 'toolTestBase64Auto', 'toolTestBase64AutoHint',
    ]
    for (const key of mustHave) {
      expect(zhKeys, `zh 缺 ${key}`).toContain(key)
      expect(enKeys, `en 缺 ${key}`).toContain(key)
    }
  })
})

describe('t() 的缺键语义（Q3：缺键返回键名）', () => {
  it('缺键时返回键名本身，而不是空串或另一套兜底', () => {
    const missing = 'i18n_key_guard_absent_key_9c1f'
    expect(t(missing)).toBe(missing)
  })

  it('源码里不再有 `t(...) || 兜底` 这类永不生效的写法', () => {
    // t() 缺键返回 truthy 的键名，所以 `||` / `??` 分支是死代码；
    // 真正该做的是补键。这里只匹配字面量键的调用（动态 t(var) 不在此列）。
    const offenders = []
    for (const rel of sourceFiles()) {
      const text = readFileSync(join(SRC, rel), 'utf8')
      // 前缀边界排除 `.get('x') ||`、`format('x') ||` 这类同名结尾的调用
      if (/(^|[^A-Za-z0-9_$.])t\('[A-Za-z0-9_]+'\)\s*(\|\||\?\?)/.test(text)) offenders.push(rel)
    }
    expect(offenders).toEqual([])
  }, 30_000) // 显式放宽：这条要扫 src 下全部 .svelte/.js（含 3000 行级组件），
             // 默认 5s 在高负载机器上会偶发超时（CI 也要跑测试，见 FE-13）
})

/** 生产代码（.svelte / .js，排除测试）的相对路径列表。 */
function sourceFiles() {
  const out = []
  for (const entry of readdirSync(SRC, { recursive: true, encoding: 'utf8' })) {
    if (!/\.(svelte|js)$/.test(entry)) continue
    if (entry.endsWith('.test.js')) continue
    out.push(entry)
  }
  return out
}
