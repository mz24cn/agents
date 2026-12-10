// @vitest-environment node
/**
 * Setup 顶栏「给我点 Star」链接的源码守卫。
 *
 * 为什么是源码守卫而不是挂载测试：这条约束的本体是**位置 + 形态**——⭐ 必须紧跟在最后一组
 * tab（「授权」）右边、必须是纯文字链接而不是按钮框。这两件事 jsdom 挂载看不出来（无布局、
 * 无 CSS 级联），而挂载 SetupPage 需要一整套后端替身。同类守卫见 `appScrollbarCss.test.js`
 * 与 `appRouteContract.test.js`。
 *
 * 五条各自独立：
 *   1. 链接目标与打开方式：新窗口打开仓库页，且 `rel="noopener noreferrer"`（外链必备）；
 *   2. 位置：紧跟 tab-groups 的 `{/each}` 之后 —— 渲染顺序上就是「授权」按钮右侧，且不落进
 *      `.setup-header-actions`（那里是排序/主题/语言/刷新的工具簇）；
 *   3. 文案 i18n 化：zh/en 两份字典都得有 `starRepoTip`（键位一致性由 `lib/i18n-keys.test.js`
 *      兜底，这里钉的是**存在与内容**）；
 *   4. 形态：`.star-link` 规则里不许出现 border/background —— 用户明确要求纯文字链接；
 *   5. 视觉对齐：字号等于 `.tab-btn`，且不自己加 padding —— 否则 ⭐ 会比旁边那排 emoji
 *      图标大一号、跟邻居的间距也比 tab 组之间疏远（这两条是肉眼最容易挑出来的）。
 */
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

const SRC = join(__dirname, '..', '..')            // web/src
const SETUP = readFileSync(join(SRC, 'components', 'setup', 'SetupPage.svelte'), 'utf8')
const ZH = readFileSync(join(SRC, 'lib', 'i18n-zh.js'), 'utf8')
const EN = readFileSync(join(SRC, 'lib', 'i18n-en.js'), 'utf8')

const REPO_URL = 'https://github.com/mz24cn/agents'

describe('SetupPage：顶栏 Star 链接', () => {
  it('指向仓库地址，新窗口打开，并带 noopener noreferrer', () => {
    const link = SETUP.match(/<a\b[^>]*class="star-link"[^>]*>/)
    expect(link, '缺少 <a class="star-link">').not.toBeNull()
    expect(link[0]).toContain(`href="${REPO_URL}"`)
    expect(link[0]).toContain('target="_blank"')
    expect(link[0]).toContain('rel="noopener noreferrer"')
  })

  it('位于「授权」tab 组右侧、且在 .setup-header-actions 之前', () => {
    // 紧跟 tab-groups 循环收尾 —— 「授权」是最后一组，所以 ⭐ 就贴在它右边
    expect(SETUP).toMatch(/\{\/each\}\s*<\/div>\s*\{\/each\}\s*<a\s+class="star-link"/)
    const starAt = SETUP.indexOf('class="star-link"')
    const actionsAt = SETUP.indexOf('<div class="setup-header-actions">')
    expect(actionsAt).toBeGreaterThan(-1)
    expect(starAt).toBeLessThan(actionsAt)
  })

  it('悬停文案走 i18n，且 zh/en 两份字典都有内容', () => {
    expect(SETUP).toContain("title={t('starRepoTip')}")
    // 纯 emoji 链接的可访问名
    expect(SETUP).toContain("aria-label={t('starRepoAria')}")
    expect(ZH).toMatch(/starRepoTip:\s*'如果您觉得不错，给我点一个星星吧！'/)
    expect(EN).toMatch(/starRepoTip:\s*'[^']+'/)
  })

  it('.star-link 是纯文字链接：不带按钮框（无 border / background）', () => {
    const rule = SETUP.match(/\.star-link \{([^}]*)\}/)
    expect(rule, '缺少 .star-link 样式').not.toBeNull()
    expect(rule[1]).not.toMatch(/\bborder(?!-radius)\s*:/)
    expect(rule[1]).not.toMatch(/\bbackground\s*:/)
    expect(rule[1]).toMatch(/text-decoration:\s*none/)
  })

  it('与相邻 tab 视觉一致：字号同 .tab-btn，且不自己加水平 padding', () => {
    const star = SETUP.match(/\.star-link \{([^}]*)\}/)[1]
    const tab = SETUP.match(/\.tab-btn \{([^}]*)\}/)[1]
    const fontSize = (rule) => rule.match(/font-size:\s*([^;]+);/)[1]
    // ⭐ 是 emoji 图标，字号必须和「🔐 授权」里的 emoji 一样大
    expect(fontSize(star), '⭐ 字号应当等于 .tab-btn 字号').toBe(fontSize(tab))
    // 间距交给 .tabs 的 gap（8px）统一决定：自己再加 padding 就会比别的按钮疏远
    expect(star).not.toMatch(/\bpadding\s*:/)
  })
})
