/**
 * 推理输出的派生指标。
 *
 * D11：这段格式化原先在 MessageBubble.svelte 与 MessageList.svelte 各写了一份，
 * 两处都要在「缺起止时间」「时间戳非法」「耗时为 0」时给出同样的 N/A，改一处漏一处。
 * 纯函数放进 lib 后组件只负责取字段——两侧取的字段并不相同，这正是不能合并成
 * 一个「消息 → 速度」函数的原因：
 *   - MessageBubble 按单条消息渲染，用该条自己的 `msg.started_at` / `msg.stat.completed_at`；
 *   - MessageList 紧凑模式展示的是整轮推理，必须用末次 assistant 的
 *     `outputStartedAt` / `loopCompletedAt`（见 MessageList.svelte 的注释），
 *     否则会跨过中间的工具执行阶段把耗时算长。
 * 所以共享的是「怎么把 tokens + 起止时间写成 tok/s」，起止时间仍由调用方决定。
 */

/** 时间缺失或非法时的占位显示；调用方据此判断，不要再自己造字符串。 */
export const OUTPUT_SPEED_NA = 'N/A'

/**
 * 推理输出速度：输出 token 数 / 耗时，单位 tok/s。
 *
 * @param {unknown} tokens 本次推理的输出 token 数（缺失/非有限值 → N/A）
 * @param {unknown} startAt 起始时间，`new Date()` 可解析的字符串或 Date
 * @param {unknown} endAt 结束时间，同上
 * @returns {string} 例如 `12.3 tok/s`；缺 token / 缺时间 / 无法解析 / 耗时 ≤ 0 → `N/A`
 */
export function formatOutputSpeed(tokens, startAt, endAt) {
  if (tokens == null || !Number.isFinite(tokens)) return OUTPUT_SPEED_NA
  if (!startAt || !endAt) return OUTPUT_SPEED_NA
  const startMs = new Date(startAt).getTime()
  const endMs = new Date(endAt).getTime()
  if (Number.isNaN(startMs) || Number.isNaN(endMs) || endMs <= startMs) return OUTPUT_SPEED_NA
  const seconds = (endMs - startMs) / 1000
  return `${(tokens / seconds).toFixed(1)} tok/s`
}
