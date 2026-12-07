// 移动端「消息框拉满宽度、不留左右外边距」的防断线测试。
//
// jsdom 不会注入 Svelte scoped 样式，也不会按视口宽度求值 @media，所以这里只能守源文件
// （与 MessageList.historyFold.test.js、lib/mermaid.test.js 同一手法）。要守住的三点：
//   - 断点必须和 Layout.svelte / app.css 的 max-width: 1023px（即 JS 侧 window.innerWidth
//     < 1024）是同一档：PC 上把窗口缩到该宽度以下也应当表现出移动版特征，这是预期的。
//   - MessageBubble 的宽度上限（85% / 90% / width: 85%）在该断点下被拉到 100%。
//   - MessageList 列表那侧的 16px 内边距在该断点下左右清零 —— 卡片满宽但列表仍留
//     16px 内边距的话，两侧各空一截，等于没满。
import { describe, it, expect } from 'vitest'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

const read = (...parts) => readFileSync(join(__dirname, ...parts), 'utf8')

const bubbleSrc = read('MessageBubble.svelte')
const listSrc = read('MessageList.svelte')
const layoutSrc = read('..', 'Layout.svelte')
const appCss = read('..', '..', 'app.css')

/** 取某文件里 max-width: 1023px 断点内部的样式文本（按大括号配对，跳过嵌套块）。 */
function mobileBlock(source) {
  const start = source.indexOf('@media (max-width: 1023px)')
  if (start === -1) return null
  const open = source.indexOf('{', start)
  let depth = 0
  for (let i = open; i < source.length; i++) {
    if (source[i] === '{') depth++
    else if (source[i] === '}') {
      depth--
      if (depth === 0) return source.slice(open + 1, i)
    }
  }
  return null
}

describe('移动端消息框：贴边铺满整行', () => {
  it('断点与 Layout.svelte / app.css 一致（<=1023px，即 PC 缩窗同样按移动版）', () => {
    expect(layoutSrc).toMatch(/@media \(max-width: 1023px\)/)
    expect(appCss).toMatch(/@media \(max-width: 1023px\)/)
    expect(mobileBlock(bubbleSrc), 'MessageBubble.svelte 需要 1023px 断点').toBeTruthy()
    expect(mobileBlock(listSrc), 'MessageList.svelte 需要 1023px 断点').toBeTruthy()
  })

  it('MessageBubble：user / assistant / tool / system 全部拉满整行', () => {
    const block = mobileBlock(bubbleSrc)
    const rule = (selector) => {
      const m = block.match(new RegExp(selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + '\\s*\\{([^}]*)\\}'))
      expect(m, `移动端缺少 ${selector} 规则`).toBeTruthy()
      return m[1]
    }
    // width: 100% 让短消息也占满一行；max-width: 100% 才是真正解掉 85% 上限的那一刀。
    expect(rule('.message')).toMatch(/width:\s*100%/)
    expect(rule('.message')).toMatch(/max-width:\s*100%/)
    // tool 的基线是 width: 85%（特异性高于 .message），不点名覆盖就仍是 85%。
    expect(rule('.message.tool')).toMatch(/width:\s*100%/)
    expect(rule('.message.system')).toMatch(/max-width:\s*100%/)
  })

  it('MessageList：列表左右内边距清零（上下仍留呼吸），紧凑卡片跟随满宽', () => {
    const block = mobileBlock(listSrc)
    const listRule = block.match(/\.message-list\s*\{([^}]*)\}/)
    expect(listRule, '移动端缺少 .message-list 规则').toBeTruthy()
    // 两值写法 padding: <上下> 0 —— 左右为 0 才贴边，写成 padding: 0 会连上下呼吸一起丢掉。
    expect(listRule[1]).toMatch(/padding:\s*\d+px\s+0/)
    const compactRule = block.match(/\.agent-block\.compact\s*\{([^}]*)\}/)
    expect(compactRule, '移动端缺少 .agent-block.compact 规则').toBeTruthy()
    expect(compactRule[1]).toMatch(/width:\s*100%/)
  })
})
