/**
 * SSE 字节流 → 行的公共读取（审计 D4）。
 *
 * 只管「字节 → 行」这一段，四件事在调用点之间完全一样、出错代价也一样高：
 *   1. TextDecoder(stream:true)：多字节字符被分块切开时不能出乱码；
 *   2. 半行留在 buffer：行可能横跨两个分块，最后一块可能没有结尾换行；
 *   3. CRLF：SSE 的行分隔按规范是 LF，但 \r\n 在代理链路上确实出现过，
 *      行尾的 \r 必须在交给调用点之前去掉；
 *   4. reader 的释放/取消：任何出口（EOF、halt、主动 stop、连接换代、read 抛错）
 *      都不能把 reader 锁在半路上。
 *
 * 刻意 **不做** 的事：
 *   - SSE 字段语义（event: / id: / data: / [DONE]）留在各调用点 —— 同一个 hub
 *     对一行的处理各不相同（frames 带 id 与游标、events 只有 data、infer 还要
 *     handoff），合并那一层等于把协议差异塞进参数里；
 *   - 下载字节进度（api.js 的 requestWithDownloadProgress）不是 SSE：它读的是
 *     一个完整 JSON 响应，语义是「进度」，与「按帧交付」不是一种东西，不合并。
 *
 * 调用点：api.js 的 inferStream（带 handoff halt/resume）、sessions/frames hub、
 * sessions/events hub。
 */

/**
 * @param response 已经 ok 的 Response
 * @param handlers
 *   onLine(line)      交付一行（已去掉行尾 \r）。返回 'halt' 表示「这个连接到此为止
 *                     地停住」：同一块里剩下的行会留给 resume()，reader 不释放。
 *                     （inferStream 的 post-init handoff 就是这个语义）
 *   onBytes(n)        每收到一个分块回调一次字节数（SSE 注释心跳也算）——hub 用它
 *                     判断连接是否还在吐数据
 *   onEof()           服务端结束流（无换行的最后一行也已交付）
 *   onError(err)      read()/解码抛错；AbortError 不在此分档，由调用点按自己的语义处理
 *   isStale()         连接已换代：立刻停止交付并把底层流交回去
 */
export function createSseLineReader(response, {
  onLine,
  onBytes,
  onEof,
  onError,
  isStale,
} = {}) {
  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  let deferred = []
  let stopped = false
  let released = false

  const stripCr = (line) => (line.endsWith('\r') ? line.slice(0, -1) : line)

  function release() {
    if (released) return
    released = true
    // 老实现从头到尾没释放过 reader；这里统一在一个地方释放，任何出口都不漏。
    try { reader.releaseLock?.() } catch { /* 已被释放/不支持 */ }
  }

  /** 交付一批行，返回因为 halt 而没交付的剩余行。 */
  function deliver(lines) {
    for (let i = 0; i < lines.length; i += 1) {
      if (stopped) return lines.slice(i)
      if (onLine?.(stripCr(lines[i])) === 'halt') return lines.slice(i + 1)
    }
    return []
  }

  function quietCancel() {
    // cancel 只是「别再吐数据了」，失败（比如连接已经断了）不影响我们要达到的效果
    return Promise.resolve()
      .then(() => reader.cancel?.())
      .catch(() => {})
      .finally(release)
  }

  function pump() {
    if (stopped || released) return Promise.resolve()
    return reader.read().then(({ done, value }) => {
      if (stopped) return
      if (isStale?.()) {
        stopped = true
        return quietCancel()
      }
      if (done) {
        // 结尾没有换行的最后一行也要交付，否则最后一帧会静默丢掉
        if (buffer) {
          const tail = buffer
          buffer = ''
          deliver([tail])
        }
        release()
        return onEof?.()
      }
      onBytes?.(value?.byteLength || 0)
      buffer += decoder.decode(value, { stream: true })
      const lines = buffer.split('\n')
      buffer = lines.pop() || ''
      deferred = deliver(lines)
      if (deferred.length) return    // 调用点会 resume()
      return pump()
    }).catch((err) => {
      // read() 抛错（含 AbortError）：先释放，再把分档权交给调用点
      release()
      onError?.(err)
      return undefined
    })
  }

  return {
    start: pump,

    /** halt 时同一分块里没读走的行（handoff 回退要继续交付它们） */
    deferredLines: () => deferred.slice(),

    /** 交回本连接：先补交付 halt 留下的行，再继续读 */
    resume() {
      if (stopped) return Promise.resolve()
      const pending = deferred
      deferred = []
      const leftover = deliver(pending)
      deferred = leftover
      if (leftover.length) return Promise.resolve()
      return pump()
    },

    /** 主动结束：不再读，取消底层流并释放 reader */
    stop() {
      stopped = true
      return quietCancel()
    },

    isStopped: () => stopped,
  }
}
