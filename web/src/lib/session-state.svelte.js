// session-state.svelte.js — 全局会话恢复状态（Svelte 5 module-level $state）
// Sidebar 设置 pending，ChatPage 监听并消费

export const sessionRestore = $state({ pending: null })
// pending: { sessionId: string, messages: Array<{role, content}>, meta?: object } | null

// 会话文件下载进度。500ms 内完成时不显示；进度值只使用实际已下载字节和 Content-Length。
export const sessionDownload = $state({ loading: false, visible: false, received: 0, total: 0, token: 0 })

// 用户消息定位请求：Sidebar 选择历史用户输入后，由 MessageList 在目标会话渲染完成后消费。
export const messageScrollRequest = $state({ sessionId: null, messageIndex: null, token: 0 })

// 当前活跃的会话 ID（用于侧边栏高亮）
export const currentSession = $state({ sessionId: null })

// 新会话创建通知：ChatPage 通知 Sidebar 动态添加新会话条目
// firstUserMessage: 用户第一条消息文本，用于在标题生成前作为临时标题
export const newSessionCreated = $state({ sessionId: null, firstUserMessage: null, title: null, labels: null, env: null, workspace: null, createdAt: null })
// sessionId: string | null — 新创建的会话 ID
// title: string | null — 后端生成的会话标题
// labels: string[] | null — 新会话自带的标签（标签节点「发起新会话」时随请求持久化的来源标签）；
//   Sidebar 据此决定是否把这一行补进当前选中的标签节点列表下（主题分类的落点要等摘要分类，猜不出）。
// env / workspace: string | null — 这一轮**请求参数**里的执行环境与工作区（'' = 本地 / 用环境
//   默认目录；null = 没观察过）。工作区目录与创建月份的即时挂载靠它，不再问后端；
//   不带就不猜环境（跨环境同路径是两个节点）。
// createdAt: string | null — 创建时刻（后端事件/init 帧里的时间戳）；缺省时月份退回 sid 前缀，
//   两者都没有就不挂月份。

// 新建会话请求：Sidebar 触发，ChatPage 消费
export const newSessionRequest = $state({ token: 0 })
// token: number — 每点击一次新建会话递增，确保连续点击也能被响应

// 会话删除通知：Sidebar 通知 ChatPage 同步清空右侧面板
export const sessionDeleted = $state({ sessionId: null })
// sessionId: string | null — 被删除的会话 ID

// 衍生会话通知：ChatPage 请求后端 fork 成功后，通知 Sidebar 把新会话插入
// 会话列表并选中（选中即走正常的会话加载路径，不另建加载逻辑）。
export const sessionForked = $state({ sessionId: null, parentSessionId: null, title: null, token: 0, env: null, workspace: null, createdAt: null, labels: null })
// sessionId: string | null — 后端生成的新会话 ID
// parentSessionId: string | null — 被衍生的原会话 ID（侧边栏溯源标记）
// title: string | null — 后端沿用的标题（一般为父会话标题）
// token: number — 每次衍生递增，重复衍生也能被响应
// env / workspace / createdAt — 派生会话**继承**父会话的执行环境、工作区与创建时刻
//   （后端 fork 就是复制 meta；Sidebar 据此即时挂到同一个工作区目录和创建月份下，
//   老会话不会因派生被算进当前月份）。null = 没观察过，不猜。
// labels: string[] | null — 派生会话**继承**的标签（后端建档时已从父会话写入
//   index.json 并挂进 tree.json 标签根）。正看着某个标签列表时衍生，Sidebar 拿它
//   把这一行就地插进去，不必刷一次才出现。null = 后端没回带（旧服务），不猜。

// 终端打开请求：Sidebar 菜单触发，ChatPage 监听并显示终端
export const terminalOpen = $state({ sessionId: null, remoteEnvId: '', commands: [], token: 0 })
// sessionId: string | null — 要打开终端的会话 ID
// remoteEnvId: string — 终端树节点携带的执行环境（''=本地）
// commands: string[] — 嵌套终端层链的进入指令（双击 terminal_layer 节点时），
//   Terminal 连接后按序注入；见 $lib/terminalChain.js
// token: number — 每次点击递增，确保重复打开也能响应

// 标签生成新会话请求：Sidebar 标签节点菜单触发（先新建会话），ChatPage 消费：
// 把标签聚合概要/记忆写为系统提示词，并套用标签的相关配置设定。
export const labelSessionRequest = $state({ token: 0, label: '', summary: '', memory: '', config: null })
// token: number 递增；label/summary/memory: 标签聚合文档文本；
// config: { remote_env_id, workspace, model_id, agent_ids, tool_ids }（众数统计）

// 工作区目录节点的"发起新会话"请求：与标签流程同一套（同一菜单、同一消费路径），
// 只是聚合主体换成「一个执行环境 + 一个 workspace 目录」。ChatPage 消费：概要/记忆写为
// 系统提示词、model/agent/tool 复用聚合众数，但 **环境 + workspace 由节点强制**
// （workspaceKey = 规范化环境||规范化路径，随请求以 workspace_origin 复合键送出，
// 与 labels 互不相干；环境失效时后端直接 400，不静默降到本地）。
export const workspaceSessionRequest = $state({ token: 0, workspaceKey: '', name: '', summary: '', memory: '', config: null })

// 会话日志目录打开请求：Sidebar 菜单触发，ChatPage 监听并打开文件管理器导航到该目录。
// 会话目录始终在本地（父端）：推理在父端发生，conversation.json 所在目录必然存在，
// 即使会话绑定远程环境（file journal 在子端）也打开本地会话目录。
export const openSessionLogDir = $state({ path: null, remoteJournal: null, token: 0 })
// path: string | null — 本地会话日志目录（conversation.json 所在目录）的绝对路径
// remoteJournal: { env_id: string, path: string } | null — 会话绑定远程环境且
//   子端已有 file journal 时，父端 log-dir 响应附带的"软链接"信息（子端会话目录）
// token: number — 每次点击递增，确保重复打开也能响应

// 客户端工具（AskUser）正在等待用户回答的会话列表：ChatPage 维护，Sidebar 标记。
// 问题不会因为切会话或切页面而消失，所以需要一个地方让用户看见"哪条会话在等我"。
export const awaitingUserAnswer = $state({ sessionIds: [] })
// sessionIds: string[] — 至少有一个未回答 AskUser 问题的会话（按提问先后）
