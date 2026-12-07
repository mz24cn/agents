/**
 * HTML 消毒（审计 FE-03 / FE-04）
 *
 * 旧实现是手写正则：删 <script>…</script>、全局删 `on\s*=\s*[^;"\s<>]*` 子串、
 * 把 `javascript:` 换成 `about:blank`。两类问题：
 *   - FE-04：正文里的 `once=true`、`online=1`、`on_error=1`、`on_submit="…"` 等
 *     普通文本会被正则连同 `on…=` 一起删掉，用户看到的内容被静默篡改；
 *   - FE-03：挡不住 `<svg onload=>`、`<iframe>`、`<base>`、`<style>`、`data:` 导航
 *     等向量（只覆盖了 script / on* / javascript: 三类）。
 *
 * 现在改用 DOMPurify：白名单式 DOM 消毒（解析成 DOM 后按标签/属性白名单重建），
 * 只在这里放宽渲染管道真正需要的属性，其它一律用默认策略，不做额外放宽。
 */
import DOMPurify from 'dompurify'

const CONFIG = {
  // marked 给外部链接加了 target=_blank（MarkdownRenderer/聊天依赖“新窗口打开”语义），
  // DOMPurify 默认白名单不含 target，需显式放行；rel 由 marked 自己写 noopener noreferrer。
  ADD_ATTR: ['target'],
  // 聊天与文档预览不需要表单。GFM 任务列表的 <input> 不在 <form> 内，禁 form 不影响它。
  // style 元素默认是在 DOMPurify 白名单里的（它会做 CSS 过滤，但 @import / url() 仍会
  // 发外部请求，而且 <style> 一旦进 body 就是全局样式，能把整个界面改样式做钓鱼界面），
  // 这里直接禁掉元素与内联 style 属性：渲染管道自身只用 class，不依赖内联样式。
  FORBID_TAGS: ['form', 'style'],
  FORBID_ATTR: ['style'],
}

/**
 * 消毒一段已经渲染好的 HTML（{@html} 也是插入 DOM，插入前必须过这里）。
 *
 * @param {string} html
 * @returns {string} 安全 HTML
 */
export function sanitizeHtml(html) {
  return DOMPurify.sanitize(String(html ?? ''), CONFIG)
}
