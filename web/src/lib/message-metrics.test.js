/**
 * D11：`formatOutputSpeed` 从 MessageBubble.svelte / MessageList.svelte 里抽出来后的
 * 行为钉住测试。抽出来的动机就是「两处各写一份、改一处漏一处」，所以这里既测纯函数
 * 的边界（缺字段/坏字段必须给 N/A，而不是 NaN），也守住两个组件不再自带实现。
 */
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { describe, expect, it } from 'vitest'

import { OUTPUT_SPEED_NA, formatOutputSpeed } from './message-metrics.js'

const componentSource = (rel) =>
  readFileSync(fileURLToPath(new URL(rel, import.meta.url)), 'utf-8')

describe('formatOutputSpeed', () => {
  it('按 tok/s 输出，保留一位小数', () => {
    expect(formatOutputSpeed(120, '2026-12-07T00:00:00Z', '2026-12-07T00:00:10Z')).toBe('12.0 tok/s')
    // 除不尽时四舍五入到一位：1000 tok / 3s = 333.333… → 333.3
    expect(formatOutputSpeed(1000, '2026-12-07T00:00:00Z', '2026-12-07T00:00:03Z')).toBe('333.3 tok/s')
    // 亚秒级耗时也要能算，不是整数秒才成立
    expect(formatOutputSpeed(5, '2026-12-07T00:00:00Z', '2026-12-07T00:00:00.500Z')).toBe('10.0 tok/s')
  })

  it('接受 Date 对象与本地可读时间字符串', () => {
    const start = new Date('2026-12-07T00:00:00Z')
    const end = new Date('2026-12-07T00:00:20Z')
    expect(formatOutputSpeed(40, start, end)).toBe('2.0 tok/s')
    expect(formatOutputSpeed(40, start.toISOString(), end)).toBe('2.0 tok/s')
  })

  it('token 缺失或不可用时是 N/A，而不是 0 tok/s', () => {
    // 统计没落地时显示 0 tok/s 会被读成「模型很慢」，与「没有这个数」是两回事。
    for (const tokens of [null, undefined, NaN, Infinity, '120']) {
      expect(formatOutputSpeed(tokens, '2026-12-07T00:00:00Z', '2026-12-07T00:00:10Z')).toBe(OUTPUT_SPEED_NA)
    }
    // 0 是有效值：这一次推理确实没输出 token。
    expect(formatOutputSpeed(0, '2026-12-07T00:00:00Z', '2026-12-07T00:00:10Z')).toBe('0.0 tok/s')
  })

  it('缺任一端时间就是 N/A，不做「当作同一秒」的猜测', () => {
    const at = '2026-12-07T00:00:10Z'
    expect(formatOutputSpeed(120, null, at)).toBe(OUTPUT_SPEED_NA)
    expect(formatOutputSpeed(120, at, null)).toBe(OUTPUT_SPEED_NA)
    expect(formatOutputSpeed(120, undefined, undefined)).toBe(OUTPUT_SPEED_NA)
    expect(formatOutputSpeed(120, '', at)).toBe(OUTPUT_SPEED_NA)
    expect(formatOutputSpeed(120, 0, at)).toBe(OUTPUT_SPEED_NA)
  })

  it('时间戳无法解析就是 N/A，不会露出 NaN', () => {
    expect(formatOutputSpeed(120, 'not-a-date', '2026-12-07T00:00:10Z')).toBe(OUTPUT_SPEED_NA)
    expect(formatOutputSpeed(120, '2026-12-07T00:00:00Z', 'yesterday')).toBe(OUTPUT_SPEED_NA)
  })

  it('结束不晚于开始就是 N/A（零耗时不做除法）', () => {
    const at = '2026-12-07T00:00:10Z'
    expect(formatOutputSpeed(120, at, at)).toBe(OUTPUT_SPEED_NA)
    // 时钟回拨 / 字段写反：给 Infinity 或负数都没有解释价值
    expect(formatOutputSpeed(120, '2026-12-07T00:00:20Z', at)).toBe(OUTPUT_SPEED_NA)
  })
})

describe('组件不再自带实现', () => {
  for (const rel of ['../components/chat/MessageBubble.svelte', '../components/chat/MessageList.svelte']) {
    it(`${rel} 只引用 lib 里的实现`, () => {
      const source = componentSource(rel)
      expect(source).not.toMatch(/function formatOutputSpeed\s*\(/)
      expect(source).toMatch(/import \{ formatOutputSpeed \} from '\.\.\/\.\.\/lib\/message-metrics\.js'/)
      // 调用点仍在：抽函数不是把功能删掉
      expect(source).toMatch(/formatOutputSpeed\(/)
    })
  }
})
