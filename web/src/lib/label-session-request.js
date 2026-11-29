/**
 * "发起新会话"（标签节点 / workspace 目录节点）要送出去的东西。
 *
 * 1) 首轮系统消息带 ``label_origin`` 标记：后端据此知道这条系统消息是标签聚合
 *    上下文（概要+记忆），必须与所选 AI 代理自己的系统提示词合并进同一条
 *    ``system``，而不是被覆盖掉。没有这个标记的系统消息（用户自己"作为系统提示
 *    词"贴进来的）仍按原语义被代理提示词替换。
 * 2) 创建会话的那次请求带 ``source_labels``：来源标签跟着会话建档落到
 *    index.json / tree.json 的标签根下，而不只是在前端草稿上显示一次。
 *
 * 与后端 ``runtime/system_context.py``（读标记、合并）和
 * 3) workspace 目录节点发起的新会话带 ``workspace_origin`` 标记（复合键
 *    ``规范化环境||规范化路径``）：它是**强制目标**（环境 + 工作区），后端据此补齐
 *    remote_env / workspace；环境在登记表里解析不到直接 400，绝不静默降到本地。
 *    它与标签来源互不相干 —— 不参与 labels / source_labels 语义，只走
 *    ``workspace_origin`` 这一条通道（runtime/system_context.py 的 WORKSPACE_ORIGIN_KEY）。
 *
 * 与后端 ``runtime/system_context.py``（读标记、合并）和
 * ``SessionManager.on_session_created``（写 labels / workspace_origin）成对；
 * 环境有效性校验在 ``handler_infer._workspace_origin_environment_id``。
 */

/** 会话还没建立（草稿态）即为"创建会话的那一次请求"。 */
export function isNewSessionRequest(sessionId) {
  return sessionId === null || sessionId === undefined || sessionId === 'new' || sessionId === '__new__'
}

/**
 * 组装首轮请求里的系统消息（最多一条）。
 *
 * @param {{text?: string, template?: {template_id: string, arguments?: object}|null, origin?: string}} prompt
 * @returns {Array<object>} 可直接 push 进 ``messages`` 的数组
 */
export function buildFirstTurnSystemMessages(prompt = {}) {
  const origin = String(prompt.origin || '').trim()
  const workspaceOrigin = String(prompt.workspaceOrigin || '').trim()
  const marker = {}
  // 两个来源标记各写各的：标签上下文进 labels，工作区上下文只进 workspace_origin
  if (origin) marker.label_origin = origin
  if (workspaceOrigin) marker.workspace_origin = workspaceOrigin
  const template = prompt.template
  if (template && template.template_id) {
    const message = {
      role: 'system',
      content: '',
      prompt_template: template.template_id,
      ...marker,
    }
    // arguments 缺省时不发该字段：后端把 undefined 与 {} 都当作"无参数"，
    // 但少一个字段少一处协议面差异（旧代码就是不发的）。
    if (template.arguments !== undefined && template.arguments !== null) {
      message.arguments = template.arguments
    }
    return [message]
  }
  const text = String(prompt.text || '')
  if (text) return [{ role: 'system', content: text, ...marker }]
  return []
}

/**
 * 创建会话请求里的 ``source_labels``；非创建请求或无来源标签时返回 ``null``
 * （调用方据此决定完全不写这个字段，而不是送一个空数组）。
 */
export function sourceLabelsForRequest({ sessionId, origin }) {
  if (!isNewSessionRequest(sessionId)) return null
  const label = String(origin || '').trim()
  return label ? [label] : null
}

/**
 * 创建会话请求里的 ``workspace_origin``（复合键）；非创建请求或没有来源工作区时返回
 * ``null``（调用方完全不写这个字段）。只在创建那一次带：会话已存在时环境/工作区已经
 * 落进 meta，再带一次没有意义，还可能盖掉用户后来改过的绑定。
 */
export function workspaceOriginForRequest({ sessionId, originKey }) {
  if (!isNewSessionRequest(sessionId)) return null
  const key = String(originKey || '').trim()
  // 必须是带分隔符的复合键：只有半截（比如只有路径）后端无法判定环境，
  // 宁可不带也不让后端把它猜成本地。
  if (!key || !key.includes('||')) return null
  return key
}
