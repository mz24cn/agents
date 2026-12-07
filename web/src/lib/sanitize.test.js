// @vitest-environment jsdom
/**
 * lib/sanitize.js 的窄配置契约（审计 FE-03 / FE-04）。
 *
 * 这里只盯“包装层”的约定，markdown 管道的端到端行为在 markdown.test.js：
 *  - 恶意向量必须被剥掉；
 *  - 渲染管道依赖的标签/属性必须保留（代码块复制按钮 data-*、math/mermaid 占位符、
 *    链接 target/rel、GFM 表格与任务列表 input）；
 *  - 正文文本不被改写（旧正则的 on…= 误伤就是死在这里的）。
 */
import { describe, it, expect } from 'vitest'
import DOMPurify from 'dompurify'
import { sanitizeHtml } from './sanitize.js'

describe('sanitizeHtml — 环境前提', () => {
  it('消毒器在浏览器/jsdom 环境里可用（不可用时 DOMPurify 会原样返回，必须被测试发现）', () => {
    expect(DOMPurify.isSupported).toBe(true)
  })

  it('非字符串输入不抛异常', () => {
    expect(sanitizeHtml('')).toBe('')
    expect(sanitizeHtml(null)).toBe('')
    expect(sanitizeHtml(undefined)).toBe('')
  })
})

describe('sanitizeHtml — 放宽项（渲染管道依赖）', () => {
  it('链接 target/rel 保留', () => {
    const out = sanitizeHtml('<a href="https://e.com/x" target="_blank" rel="noopener noreferrer">x</a>')
    expect(out).toContain('target="_blank"')
    expect(out).toContain('rel="noopener noreferrer"')
  })

  it('代码块复制按钮的 data-copy-btn / data-raw-code 保留', () => {
    const out = sanitizeHtml('<button class="copy-btn" data-copy-btn data-raw-code="YWJj=">copy</button>')
    expect(out).toContain('data-copy-btn')
    expect(out).toContain('data-raw-code="YWJj="')
  })

  it('math / mermaid 占位符（class + data-*）保留', () => {
    const out = sanitizeHtml(
      '<span class="math-pending" data-math="XGFscGhh">x</span>' +
        '<span class="mermaid-pending" data-mermaid="Z3JhcGg=">y</span>',
    )
    expect(out).toContain('class="math-pending"')
    expect(out).toContain('data-math="XGFscGhh"')
    expect(out).toContain('class="mermaid-pending"')
    expect(out).toContain('data-mermaid="Z3JhcGg="')
  })

  it('NUL 会被消毒器丢弃 —— 所以占位符标记必须在消毒之前还原（PlaceholderInputs 的顺序约定）', () => {
    const token = '\u0000PH_START\u0000name\u0000PH_END\u0000'
    // 若把消毒插到 mark 还原之前，NUL 会被丢掉，后面的 replace 再也匹配不上，
    // 占位符高亮就静默失效 —— 这条断言锁住这个顺序。
    expect(sanitizeHtml(`<p>${token}</p>`)).toBe('<p>PH_STARTnamePH_END</p>')
    // 还原之后消毒：mark.ph 必须活着（样式靠它）
    expect(sanitizeHtml('<p><mark class="ph">name</mark></p>')).toBe('<p><mark class="ph">name</mark></p>')
  })

  it('GFM 表格与任务列表 input 保留', () => {
    const out = sanitizeHtml(
      '<table><thead><tr><th>h</th></tr></thead><tbody><tr><td>d</td></tr></tbody></table>' +
        '<ul><li><input checked="" disabled="" type="checkbox"> done</li></ul>',
    )
    expect(out).toContain('<table>')
    expect(out).toMatch(/<input[^>]*type="checkbox"/)
    expect(out).toContain('done')
  })

  it('workspace API 形态的图片 src 保留（本地图片预览）', () => {
    const out = sanitizeHtml('<img src="/v1/workspace/content?path=a.png&amp;restrict=0" alt="a">')
    expect(out).toContain('/v1/workspace/content?path=a.png')
    expect(out).toContain('<img')
  })
})

describe('sanitizeHtml — 收紧项（相对旧正则新增的拦截）', () => {
  it('<form> 被禁，但里面的 input 不被牵连（任务列表不受影响）', () => {
    const out = sanitizeHtml('<form action="https://evil.example/"><input name="u" value="x"></form>')
    expect(out).not.toContain('<form')
    expect(out).not.toContain('evil.example')
    expect(out).toContain('<input')
  })

  it('<style> 元素与内联 style 属性被禁（全局 CSS 注入 / CSS 外带）', () => {
    expect(sanitizeHtml('<p>a</p>\n<style>@import url(https://evil.example/x.css);</style>')).not.toContain('style')
    const out = sanitizeHtml('<a href="/ok" style="position:fixed">x</a>')
    expect(out).toBe('<a href="/ok">x</a>')
  })

  it('内联事件、script、危险协议、iframe/base/object/embed 一律移除', () => {
    const dirty =
      '<script>alert(1)</script>' +
      '<img src="x" onerror="alert(1)">' +
      '<a href="javascript:alert(1)">j</a>' +
      '<a href="vbscript:msgbox(1)">v</a>' +
      '<a href="data:text/html;base64,PHNjcmlwdD4=">d</a>' +
      '<iframe src="https://evil.example/"></iframe>' +
      '<base href="https://evil.example/">' +
      '<object data="https://evil.example/"></object>' +
      '<embed src="https://evil.example/">' +
      '<link rel="stylesheet" href="https://evil.example/e.css">' +
      '<meta http-equiv="refresh" content="0;url=https://evil.example/">'
    const out = sanitizeHtml(dirty)
    expect(out).not.toMatch(/on\w+\s*=/i)
    expect(out).not.toContain('<script')
    expect(out).not.toContain('javascript:')
    expect(out).not.toContain('vbscript:')
    expect(out).not.toContain('<iframe')
    expect(out).not.toContain('<base')
    expect(out).not.toContain('<object')
    expect(out).not.toContain('<embed')
    expect(out).not.toContain('<link')
    expect(out).not.toContain('<meta')
    expect(out).not.toContain('evil.example')
  })

  it('正文里的 on…= 文本不被误删（FE-04 的核心回归）', () => {
    for (const text of [
      'set once=true and online=1 ok',
      'the flag on_error=1 is set',
      'shell: on_submit="echo hi"',
      '{"on_submit": 1, "once": true}',
      'value one=1 today',
      'flag xxx_on=1 _on=1',
    ]) {
      expect(sanitizeHtml(`<p>${text}</p>`)).toBe(`<p>${text}</p>`)
    }
  })
})
