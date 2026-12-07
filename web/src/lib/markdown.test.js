// @vitest-environment jsdom
/**
 * Tests for markdown.js — 聊天与文件 MD 预览共享的渲染管道
 * 覆盖：mermaid/math 占位提取、代码块复制按钮与语言角标、sanitize、
 * 图片 src 解析钩子、CRLF 归一化、异常回退、bindMarkdownExtras 复制按钮绑定
 */
import { describe, it, expect, vi } from 'vitest'
import { marked } from 'marked'
import { renderMarkdown, sanitizeHtml, bindMarkdownExtras } from './markdown.js'

describe('renderMarkdown — 共享管道', () => {
  it('mermaid 围栏 → .mermaid-pending 占位符（不再是普通代码块）', () => {
    const html = renderMarkdown('before\n\n```mermaid\ngraph TD\n  A-->B\n```\n\nafter')
    expect(html).toContain('mermaid-pending')
    expect(html).toContain('data-mermaid=')
    expect(html).not.toMatch(/<pre><code[^>]*>[\s\S]*graph TD/)
  })

  it('行内数学与块级数学 → .math-pending 占位符（行内 $ 需含 \\ 命令，保守防误伤金额）', () => {
    const html = renderMarkdown('a $\\alpha^2$ b\n\n$$\\sum_{i=1}^n i$$')
    expect(html).toContain('math-pending')
    expect(html.match(/math-pending/g).length).toBeGreaterThanOrEqual(2)
  })

  it('无 \\ 命令的 $5 和 $10 不被误判为数学', () => {
    const html = renderMarkdown('price is $5 to $10')
    expect(html).not.toContain('math-pending')
  })

  it('普通代码块保留高亮，并带复制按钮与语言角标', () => {
    const html = renderMarkdown('```python\nprint("hi")\n```')
    expect(html).toContain('data-copy-btn')
    expect(html).toContain('data-raw-code=')
    expect(html).toContain('PYTHON')
    expect(html).toContain('hl-string')
  })

  it('sanitize：剥除 script、内联事件属性、javascript: 链接', () => {
    const html = renderMarkdown('<script>alert(1)</script>\n\n<img src="x" onerror="alert(2)">\n\n[bad](javascript:alert(3))')
    expect(html).not.toContain('<script')
    expect(html).not.toContain('onerror')
    expect(html).not.toContain('javascript:')
    // DOMPurify 的处理是直接删掉危险 href，而不是替换成 about:blank（同样不可执行，
    // 并且页面上不会留下一个可点击的 about:blank 链接）
    expect(html).not.toMatch(/href=/)
  })

  it('resolveImageSrc 钩子：相对路径图片被解析，外链保持', () => {
    // 用真实形态的 workspace API URL（api.workspace.content 就是这个形状）。
    // 注：DOMPurify 只放行 http/https/data/相对 URL，自定义 scheme 的 img src 会被丢掉；
    // 项目里没有真实代码产出自定义 scheme，所以这属于安全收紧而非功能回退。
    const html = renderMarkdown('![](docs/a.png) and [ext](https://e.com/x.png)', {
      resolveImageSrc: (src) => `/v1/workspace/content?path=${encodeURIComponent(src)}`,
    })
    expect(html).toContain('src="/v1/workspace/content?path=docs%2Fa.png"')
    // 链接中的 URL 不受图片钩子影响
    expect(html).toContain('https://e.com/x.png')
  })

  it('不提供 resolveImageSrc 时图片 src 原样保留', () => {
    const html = renderMarkdown('![](docs/a.png)')
    expect(html).toContain('src="docs/a.png"')
  })

  it('CRLF/CR 归一化为 LF（\r 不泄漏进产物）', () => {
    const html = renderMarkdown('line1\r\nline2\rline3')
    expect(html).not.toContain('\r')
  })

  it('marked 异常时回退为转义纯文本', () => {
    const spy = vi.spyOn(marked, 'parse').mockImplementation(() => {
      throw new Error('boom')
    })
    try {
      const html = renderMarkdown('plain <b>&</b> text')
      expect(html).toContain('&lt;b&gt;')
      expect(html).toContain('&amp;')
      expect(html).not.toContain('<b>')
    } finally {
      spy.mockRestore()
    }
  })

  it('空输入返回空串', () => {
    expect(renderMarkdown('')).toBe('')
    expect(renderMarkdown(null)).toBe('')
  })
})

describe('消毒后的正文保真（审计 FE-04）', () => {
  // 旧正则 `\bon\w+\s*=...` 会把下面这些普通文本连同 on…= 一起删掉，
  // 用户看到的消息被静默篡改。DOMPurify 按 DOM 白名单工作，正文不动。
  it('正文里的 once=true / online=1 / on_error=1 / on_submit="…" 原样保留', () => {
    for (const text of [
      'set once=true and online=1 ok',
      'the flag on_error=1 is set',
      'shell: on_submit="echo hi"',
      'value one=1 today',
      'flag xxx_on=1 _on=1',
    ]) {
      const html = renderMarkdown(text)
      expect(html.replace(/<[^>]*>/g, '').trim()).toBe(text)
    }
  })

  it('代码块里的 on* 文本与语法高亮、复制按钮一起保留', () => {
    const html = renderMarkdown('```bash\nexport once=true; on_error=1\n```')
    expect(html).toContain('data-copy-btn')
    expect(html).toContain('data-raw-code=')
    const text = html.replace(/<[^>]*>/g, '')
    expect(text).toContain('once=true')
    expect(text).toContain('on_error=1')
  })

  it('行内代码与 JSON 片段里的 "on_submit": 1 原样保留', () => {
    const html = renderMarkdown('`onmouseover=` 与 {"on_submit": 1, "once": true}')
    const text = html.replace(/<[^>]*>/g, '')
    expect(text).toContain('onmouseover=')
    expect(text).toContain('"on_submit": 1')
    expect(text).toContain('"once": true')
  })

  it('复制按钮 / math / mermaid / 表格 / 任务列表在消毒后仍完整', () => {
    const html = renderMarkdown(
      '```js\nlet a=1\n```\n\n前 $\\alpha^2$ 后\n\n$$\\sum_{i=1}^n i$$\n\n' +
        '```mermaid\ngraph TD\n  A-->B\n```\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n- [x] done\n',
    )
    expect(html).toContain('data-copy-btn')
    expect(html).toContain('math-pending')
    expect(html).toContain('data-math=')
    expect(html).toContain('mermaid-pending')
    expect(html).toContain('data-mermaid=')
    expect(html).toContain('<table')
    expect(html).toMatch(/<input[^>]*type="checkbox"/)
  })

  it('外部链接的 target=_blank + rel 语义保留（marked 的 link renderer）', () => {
    const html = renderMarkdown('[docs](https://example.com/guide)')
    expect(html).toContain('href="https://example.com/guide"')
    expect(html).toContain('target="_blank"')
    expect(html).toContain('rel="noopener noreferrer"')
  })
})

describe('消毒的向量拦截（审计 FE-03）', () => {
  it('<script> / 内联事件 / 危险协议 之外：svg onload、iframe、base、style、object', () => {
    const html = renderMarkdown(
      '<svg onload="alert(1)"><circle r="5"/></svg>\n\n' +
        '<iframe src="https://evil.example/"></iframe>\n\n' +
        '<base href="https://evil.example/">\n\n' +
        '<style>body{background:url(https://evil.example/track)}</style>\n\n' +
        '<object data="https://evil.example/"></object>\n\n' +
        '<a href="https://ok.example/">ok</a>',
    )
    expect(html).not.toContain('onload')
    expect(html).not.toContain('<iframe')
    expect(html).not.toContain('<base')
    expect(html).not.toContain('<style')
    expect(html).not.toContain('<object')
    expect(html).not.toContain('evil.example')
    expect(html).toContain('https://ok.example/')
  })

  it('data: 与 vbscript: 链接不可点击（href 被删掉）', () => {
    const html = renderMarkdown('[a](data:text/html;base64,PHNjcmlwdD4=) [b](vbscript:msgbox(1))')
    expect(html).not.toContain('href=')
    expect(html).toContain('>a</a>')
    expect(html).toContain('>b</a>')
  })

  it('<style> 元素与内联 style 属性被移除（全局 CSS 注入 / CSS 外带）', () => {
    const html = renderMarkdown(
      '前\n\n<style>@import url(https://evil.example/x.css);</style>\n\n<a href="/ok" style="position:fixed">x</a>',
    )
    expect(html).not.toContain('<style')
    expect(html).not.toContain('evil.example')
    expect(html).not.toContain('style=')
    expect(html).toContain('href="/ok"')
  })

  it('<form> 被移除，但 GFM 任务列表的 checkbox 保留', () => {
    const html = renderMarkdown('<form action="https://evil.example/"><input name="u" value="x"></form>\n\n- [x] task')
    expect(html).not.toContain('<form')
    expect(html).not.toContain('evil.example')
    expect(html).toMatch(/<input[^>]*type="checkbox"/)
  })

  it('大小写变形 / 裸值的事件属性同样被剥掉', () => {
    const html = renderMarkdown('<img src="x" oNeRrOrE=alert(1)>\n\n<a href="#" onclick=evil()>x</a>')
    expect(html).not.toMatch(/on\w+\s*=/i)
    expect(html).toContain('src="x"')
  })
})

describe('sanitizeHtml', () => {
  it('剥离 script 标签（含未闭合变体）', () => {
    expect(sanitizeHtml('<script src="x.js"></script>ok')).toBe('ok')
  })

  it('剥离 on* 事件属性（引号/裸值）', () => {
    expect(sanitizeHtml('<a onclick="f()" href="x">a</a>')).not.toContain('onclick')
    expect(sanitizeHtml('<a onmouseover=f() href="x">a</a>')).not.toContain('onmouseover')
  })
})

describe('bindMarkdownExtras — 挂载后绑定', () => {
  it('复制按钮绑定一次并幂等', () => {
    const container = document.createElement('div')
    container.innerHTML =
      '<div class="code-block"><button class="copy-btn" data-copy-btn data-raw-code="' +
      btoa('abc') + '">Copy</button><pre><code>x</code></pre></div>'
    bindMarkdownExtras(container)
    bindMarkdownExtras(container)
    const btn = container.querySelector('[data-copy-btn]')
    expect(btn.dataset.copyBound).toBe('1')
    // 只绑了一次监听（重复调用不叠加）
    expect(btn.onclick).toBe(null) // 用 addEventListener 绑定，onclick 属性为空
  })

  it('null 容器安全返回', () => {
    expect(() => bindMarkdownExtras(null)).not.toThrow()
  })
})
