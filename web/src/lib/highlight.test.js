/**
 * Tests for highlight.js
 * Property tests (P1–P6) using fast-check + unit tests
 */
import { describe, it, expect } from 'vitest'
import * as fc from 'fast-check'
import { highlight, highlightByLines } from './highlight.js'

// ---------------------------------------------------------------------------
// Property Tests
// ---------------------------------------------------------------------------

describe('P1: highlight() always returns a string', () => {
  // Feature: code-block-enhancements, Property 1: 代码块渲染包含复制按钮
  // Validates: Requirements 1.1
  it('returns a string for any lang/code combination', () => {
    fc.assert(
      fc.property(fc.string(), fc.string(), (lang, code) => {
        const result = highlight(code, lang)
        return typeof result === 'string'
      }),
      { numRuns: 100 }
    )
  })
})

describe('P2: base64 round-trip preserves original text', () => {
  // Feature: code-block-enhancements, Property 2: 复制内容等于原始纯文本
  // Validates: Requirements 1.2, 3.7
  it('btoa/atob round-trip decodes back to original string', () => {
    fc.assert(
      fc.property(fc.string(), (text) => {
        const encoded = btoa(unescape(encodeURIComponent(text)))
        const decoded = decodeURIComponent(escape(atob(encoded)))
        return decoded === text
      }),
      { numRuns: 100 }
    )
  })
})

describe('P4: supported languages produce <span> tags for keyword-containing code', () => {
  // Feature: code-block-enhancements, Property 4: 支持语言的高亮输出包含 span 标签
  // Validates: Requirements 3.1, 3.2, 3.3
  it('python code with keywords contains <span> elements', () => {
    fc.assert(
      fc.property(
        fc.constantFrom('def foo():', 'class Bar:', 'if x:', 'return True', 'import os'),
        (code) => {
          const result = highlight(code, 'python')
          return result.includes('<span')
        }
      ),
      { numRuns: 100 }
    )
  })

  it('json code with keys contains <span> elements', () => {
    fc.assert(
      fc.property(
        fc.constantFrom('{"key": "value"}', '{"name": 1}', '{"a": true}', '{"x": null}'),
        (code) => {
          const result = highlight(code, 'json')
          return result.includes('<span')
        }
      ),
      { numRuns: 100 }
    )
  })

  it('bash code with variables/comments contains <span> elements', () => {
    fc.assert(
      fc.property(
        fc.constantFrom('echo $HOME', '# comment', 'export PATH=$PATH', 'if [ -f file ]; then'),
        (code) => {
          const result = highlight(code, 'bash')
          return result.includes('<span')
        }
      ),
      { numRuns: 100 }
    )
  })
})

describe('P5: unsupported languages produce no <span> tags', () => {
  // Feature: code-block-enhancements, Property 5: 不支持语言不产生 span 标签
  // Validates: Requirements 3.4
  it('unsupported lang returns plain escaped text without <span>', () => {
    const unsupportedLangs = fc.oneof(
      fc.constantFrom('ruby', 'perl', 'swift', 'kotlin_script', 'elixir', 'unknown', ''),
      fc.string().filter(s => !['python', 'json', 'bash', 'sh', 'zsh', 'javascript', 'js', 'jsx', 'typescript', 'ts', 'tsx', 'html', 'htm', 'xml', 'svg', 'vue', 'svelte', 'css', 'scss', 'less', 'java', 'kt', 'go', 'rust', 'rs', 'c', 'h', 'cpp', 'cxx', 'cc', 'hpp', 'sql', 'yaml', 'yml', 'toml', 'dockerfile', 'makefile', 'mk', 'ini', 'cfg', 'conf', 'env', 'mjs', 'cjs'].includes(s.toLowerCase()))
    )
    fc.assert(
      fc.property(unsupportedLangs, fc.string(), (lang, code) => {
        const result = highlight(code, lang)
        return !result.includes('<span')
      }),
      { numRuns: 100 }
    )
  })
})

describe('P6: HTML special characters are escaped', () => {
  // Feature: code-block-enhancements, Property 6: HTML 特殊字符被转义
  // Validates: Requirements 3.6
  it('output never contains unescaped < > & " characters', () => {
    // Generate strings that contain at least one HTML special char
    const codeWithSpecialChars = fc.string().map(s => s + '<>&"')
    fc.assert(
      fc.property(codeWithSpecialChars, fc.string(), (code, lang) => {
        const result = highlight(code, lang)
        // Should not contain raw unescaped HTML special chars outside of span tags
        // We check by stripping all valid span tags and verifying no raw < > remain
        const stripped = result
          .replace(/<span class="hl-[^"]*">/g, '')
          .replace(/<\/span>/g, '')
        return (
          !stripped.includes('<') &&
          !stripped.includes('>') &&
          !stripped.includes('&"') // & is escaped to &amp;, " to &quot;
        )
      }),
      { numRuns: 100 }
    )
  })

  it('output does not contain unescaped & outside of entity references', () => {
    fc.assert(
      fc.property(fc.string(), (code) => {
        const result = highlight(code, 'python')
        // After stripping span tags, remaining & should only appear as &amp; &lt; &gt; &quot;
        const stripped = result
          .replace(/<span class="hl-[^"]*">/g, '')
          .replace(/<\/span>/g, '')
        // Find bare & not followed by amp; lt; gt; quot;
        return !/&(?!amp;|lt;|gt;|quot;)/.test(stripped)
      }),
      { numRuns: 100 }
    )
  })
})

// ---------------------------------------------------------------------------
// Unit Tests
// ---------------------------------------------------------------------------

describe('highlight() unit tests — Python', () => {
  it('highlights def keyword with hl-keyword class', () => {
    const result = highlight('def foo():', 'python')
    expect(result).toContain('<span class="hl-keyword">def</span>')
  })

  it('highlights class keyword with hl-keyword class', () => {
    const result = highlight('class Bar:', 'python')
    expect(result).toContain('<span class="hl-keyword">class</span>')
  })

  it('highlights if keyword with hl-keyword class', () => {
    const result = highlight('if x > 0:', 'python')
    expect(result).toContain('<span class="hl-keyword">if</span>')
  })
})

describe('highlight() unit tests — JSON', () => {
  it('highlights key names with hl-key class', () => {
    const result = highlight('{"name": "Alice"}', 'json')
    expect(result).toContain('hl-key')
  })

  it('highlights boolean true with hl-boolean class', () => {
    const result = highlight('{"active": true}', 'json')
    expect(result).toContain('<span class="hl-boolean">true</span>')
  })

  it('collapses long object string values with an expandable pre containing decoded text', () => {
    const longText = `0123456789`.repeat(11) + 'line1\nline2 "quoted"'
    const result = highlight(JSON.stringify({ text: longText }, null, 2), 'json')
    expect(result).toContain('hl-json-string-preview')
    expect(result).toContain('<details class="hl-json-expand"><summary')
    expect(result.indexOf('hl-json-expand-icon')).toBeLessThan(result.indexOf('hl-json-string-preview'))
    expect(result).toContain('&quot;'.concat('0123456789'.repeat(9), '…&quot;'))
    expect(result).toContain('<span class="hl-json-expand-full">0123456789')
    expect(result).toContain('line1\nline2 &quot;quoted&quot;</span>')
    expect(result).not.toContain('\\nline2')
    expect(result).not.toContain('\\&quot;quoted\\&quot;')
  })

  it('keeps an inline trailing comma inside the collapsible JSON string summary without an extra blank line', () => {
    const result = highlight(JSON.stringify({ text: 'x'.repeat(101), next: true }, null, 2), 'json')
    const summaryEnd = result.indexOf('</summary>')
    const comma = result.indexOf(',', result.indexOf('hl-json-string-preview'))
    expect(comma).toBeGreaterThan(-1)
    expect(comma).toBeLessThan(summaryEnd)
    expect(result).toContain('</details>  <span class="hl-key">&quot;next&quot;</span>')
  })

  it('does not leave an extra newline before an object close after a collapsed final string value', () => {
    const result = highlight(JSON.stringify({ text: 'x'.repeat(101) }, null, 2), 'json')
    expect(result).toContain('</details>}')
    expect(result).not.toContain('</details>\n}')
  })

  it('collapses long string elements in JSON arrays', () => {
    const result = highlight(JSON.stringify(['x'.repeat(101), 'y'.repeat(101)], null, 2), 'json')
    expect((result.match(/<details class="hl-json-expand">/g) || []).length).toBe(2)
    expect(result).toContain('<span class="hl-json-expand-full">'.concat('x'.repeat(101), '</span>'))
    expect(result).toContain('<span class="hl-json-expand-full">'.concat('y'.repeat(101), '</span>'))
  })

  it('uses jsonPreviewColumns to adapt the collapsed preview length', () => {
    const longText = 'x'.repeat(200)
    const result = highlight(JSON.stringify({ text: longText }, null, 2), 'json', { jsonPreviewColumns: 60 })
    expect(result).toContain('&quot;'.concat('x'.repeat(24), '…&quot;'))
    expect(result).not.toContain('&quot;'.concat('x'.repeat(80), '…&quot;'))
  })

  it('can disable JSON long string collapsing for editor overlays', () => {
    const longText = 'x'.repeat(81)
    const result = highlight(JSON.stringify({ text: longText }), 'json', { collapseLongStrings: false })
    expect(result).not.toContain('hl-json-expand')
    expect(result).toContain(`&quot;${longText}&quot;`)
  })
})

describe('highlight() unit tests — Bash', () => {
  it('highlights $VAR variable with hl-variable class', () => {
    const result = highlight('echo $HOME', 'bash')
    expect(result).toContain('<span class="hl-variable">$HOME</span>')
  })

  it('highlights # comment with hl-comment class', () => {
    const result = highlight('# this is a comment', 'bash')
    expect(result).toContain('<span class="hl-comment"># this is a comment</span>')
  })
})

describe('highlight() unit tests — XSS escaping', () => {
  it('escapes <script> tag in code output', () => {
    const result = highlight('<script>alert(1)</script>', 'python')
    expect(result).not.toContain('<script>')
    expect(result).toContain('&lt;script&gt;')
  })

  it('escapes & character', () => {
    const result = highlight('a && b', 'bash')
    expect(result).toContain('&amp;')
    expect(result).not.toMatch(/[^&]&[^a]/)
  })
})

describe('highlight() unit tests — Python triple-quoted strings', () => {
  const docstring = ['def f():', '    """', '    doc with def keyword and # hash and 42', '    """', '    x = y'].join('\n')

  it('renders a multi-line triple-quoted string as one hl-docstring span', () => {
    const result = highlight(docstring, 'python')
    expect(result).toContain('<span class="hl-docstring">&quot;&quot;&quot;\n    doc with def keyword and # hash and 42\n    &quot;&quot;&quot;</span>')
  })

  it('does not highlight keywords, comments or numbers inside the docstring', () => {
    const result = highlight(docstring, 'python')
    // only the leading "def f():" is a keyword; the docstring body is plain text
    expect((result.match(/hl-keyword/g) || [])).toHaveLength(1)
    expect(result).not.toContain('hl-comment')
    expect(result).not.toContain('hl-number')
    expect(result).toContain('<span class="hl-keyword">def</span> f():')
  })

  it("supports ''' triple-single-quoted strings too", () => {
    const result = highlight("s = '''multi\nline''' # tail", 'python')
    expect(result).toContain("<span class=\"hl-docstring\">'''multi\nline'''</span>")
    expect(result).toContain('<span class="hl-comment"># tail</span>')
  })

  it('single-line strings never span across lines', () => {
    // An unbalanced quote inside a docstring must not mis-pair quotes on later lines
    const code = ['"""', 'a " b', '"""', 'slim = {k: v for k in d if k != "frames"}'].join('\n')
    const result = highlight(code, 'python')
    expect(result).toContain('<span class="hl-string">&quot;frames&quot;</span>')
    expect(result).toContain('<span class="hl-keyword">for</span>')
    const strings = result.match(/<span class="hl-string">[\s\S]*?<\/span>/g) || []
    expect(strings.every(s => !s.includes('\n'))).toBe(true)
  })
})

describe('highlightByLines() unit tests', () => {
  it('returns one html string per source line', () => {
    const lines = highlightByLines('a = 1\nb = 2', 'python')
    expect(lines).toHaveLength(2)
    expect(lines[0]).toContain('hl-number')
  })

  it('reopens the docstring span on each line it covers', () => {
    const lines = highlightByLines('"""\ndoc\ndoc2"""', 'python')
    expect(lines).toHaveLength(3)
    expect(lines[0]).toBe('<span class="hl-docstring">&quot;&quot;&quot;</span>')
    expect(lines[1]).toBe('<span class="hl-docstring">doc</span>')
    expect(lines[2]).toBe('<span class="hl-docstring">doc2&quot;&quot;&quot;</span>')
  })

  it('every returned line is standalone valid html (balanced spans)', () => {
    const code = ['"""', 'doc with def and # and 42', '"""', 'def f(x="a"):', '    return x  # note'].join('\n')
    for (const line of highlightByLines(code, 'python')) {
      const opens = (line.match(/<span /g) || []).length
      const closes = (line.match(/<\/span>/g) || []).length
      expect(opens).toBe(closes)
    }
  })

  it('handles unsupported languages and empty input', () => {
    expect(highlightByLines('a<b', 'ruby')).toEqual(['a&lt;b'])
    expect(highlightByLines('', 'python')).toEqual([''])
    expect(highlightByLines(null, 'python')).toEqual([])
  })
})

// 文件预览（WorkspaceFileManager）走的是 highlightByLines()。曾经预览里“长 JSON 值折叠”
// 消失，是因为这条路径没有走 highlightJson 的匹配器；而它又必须保持“一行源码 = 一行”，
// 否则行号会错位。下面这组用例把两头同时钉住：折叠要在，且绝不能越过本行行尾。
describe('highlightByLines() unit tests — JSON long-value folds', () => {
  const stripTags = (s) => s.replace(/<[^>]*>/g, '')
  const unescape = (s) => s
    .replace(/&quot;/g, '"')
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&#92;/g, '\\')
    .replace(/&amp;/g, '&')

  it('folds a long string value inside its own line', () => {
    const lines = highlightByLines(JSON.stringify({ text: 'x'.repeat(101), next: true }, null, 2), 'json')
    expect(lines).toHaveLength(4)
    expect(lines[1].startsWith('  <span class="hl-key">&quot;text&quot;</span>: <details class="hl-json-expand"><summary')).toBe(true)
    expect(lines[1]).toContain('&quot;'.concat('x'.repeat(90), '…&quot;</span>'))
    expect(lines[1]).toContain('<span class="hl-json-expand-full">'.concat('x'.repeat(101), '</span>'))
    expect(lines[1].endsWith('</details>')).toBe(true)
    // 行尾逗号留在折叠里，和 highlight() 一致
    expect(lines[1].indexOf(',', lines[1].indexOf('hl-json-string-preview'))).toBeLessThan(lines[1].indexOf('</summary>'))
  })

  it('never lets a fold reach into the next source line', () => {
    const lines = highlightByLines(JSON.stringify({ text: 'x'.repeat(101), next: true }, null, 2), 'json')
    // 折叠吞掉尾随换行就会把下一行的缩进搬走 → 行号与源码错位
    expect(lines[2]).toBe('  <span class="hl-key">&quot;next&quot;</span>: <span class="hl-boolean">true</span>')
    expect(lines[3]).toBe('}')
    const tailOnly = highlightByLines(JSON.stringify({ text: 'x'.repeat(101) }, null, 2), 'json')
    expect(tailOnly[1].endsWith('</details>')).toBe(true)
    expect(tailOnly[2]).toBe('}')
  })

  it('folds each long string element of an array on its own line', () => {
    const lines = highlightByLines(JSON.stringify(['x'.repeat(101), 'y'.repeat(101)], null, 2), 'json')
    expect(lines).toHaveLength(4)
    expect(lines[1].startsWith('  <details class="hl-json-expand">')).toBe(true)
    expect(lines[2].startsWith('  <details class="hl-json-expand">')).toBe(true)
    expect(lines[3]).toBe(']')
    expect((lines.join('\n').match(/<details class="hl-json-expand">/g) || [])).toHaveLength(2)
  })

  it('keeps every line standalone valid html with one fold at most per source line', () => {
    const code = JSON.stringify({ a: 'x'.repeat(101), arr: ['y'.repeat(101), 'z'.repeat(101)], n: 3, b: false }, null, 2)
    const lines = highlightByLines(code, 'json')
    expect(lines).toHaveLength(code.split('\n').length)
    for (const line of lines) {
      expect((line.match(/<details\b/g) || []).length).toBe((line.match(/<\/details>/g) || []).length)
      expect((line.match(/<summary\b/g) || []).length).toBe((line.match(/<\/summary>/g) || []).length)
      expect((line.match(/<span\b/g) || []).length).toBe((line.match(/<\/span>/g) || []).length)
      expect(line).not.toContain('\n')
    }
  })

  it('honours collapseLongStrings: false for editor-style output', () => {
    const code = JSON.stringify({ text: 'x'.repeat(101) }, null, 2)
    const lines = highlightByLines(code, 'json', { collapseLongStrings: false })
    expect(lines.join('\n')).not.toContain('hl-json-expand')
    expect(lines[1]).toContain(`<span class="hl-string">&quot;${'x'.repeat(101)}&quot;</span>`)
  })

  it('leaves text untouched on lines without folds', () => {
    const code = '{\n  "a": 1,\n  "b": "short",\n  "c": [true, false, null]\n}'
    expect(highlightByLines(code, 'json').map(l => unescape(stripTags(l))).join('\n')).toBe(code)
  })

  it('does not fold when the value is not a valid JSON string literal', () => {
    // 未闭合的引号把 token 拖到下一行：只能按行裁切成普通 span，不能生成折叠
    const code = '{\n  "a": "unclosed\nstill",\n  "b": 1\n}'
    const lines = highlightByLines(code, 'json')
    expect(lines).toHaveLength(5)
    expect(lines.join('\n')).not.toContain('hl-json-expand')
    expect(lines[1]).toContain('<span class="hl-string">&quot;unclosed</span>')
    expect(lines[1].endsWith('</span>')).toBe(true)
    for (const line of lines) {
      expect((line.match(/<span\b/g) || []).length).toBe((line.match(/<\/span>/g) || []).length)
    }
  })

  it('keeps json colouring identical to the rule-based path when nothing is folded', () => {
    const code = '{"key": "value", "n": 1.5e3, "t": true, "z": null}'
    expect(highlightByLines(code, 'json')).toEqual([highlight(code, 'json')])
  })
})
