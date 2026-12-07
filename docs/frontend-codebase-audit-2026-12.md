# 前端代码审计（web/）— 2026-12

审计日期：**2026-12-06**（仓库环境实测 `date` → `Sun Dec 6 15:17:51 CST 2026`）
审计对象：`/cc/agents/web`（当前工作树，**含未提交与未跟踪内容**）
HEAD 基线：`b277292` （2026-12-03 02:14:14 +0800）

> **本轮为只读审计，未实施任何代码改动。**
> 本轮唯一新增文件就是本文档。未 commit / stash / reset / 清理用户改动 / 安装依赖 / 连接运行中的服务或真实会话。
> **所有下面的 P0/P1/P2 项都要等用户确认后才动代码。**
> 注：`docs/codebase-audit-2026-12.md`（后端审计报告）在当前工作树**不存在**（`ls` 与 `git status` 均无），尽管 `/cc/tmp/p1-final/P1_STATUS.md` §4/§5 引用过它。因此本文**无法引用后端报告条目 ID**，也没有创建或覆盖该文件。见 §10-Q10。

---

## 0. 结论摘要

- **规模**：`web/src` = 51 个 Svelte 组件（24,642 行，其中约 9,738 行在 `<style>` 内）+ 51 个非测试 JS（11,106 行）+ 73 个测试文件（15,081 行），合计 ≈ 50.8k 行。栈：**Svelte 5 runes + Vite 6 + Vitest 4（jsdom）**，零 UI 框架、零路由库、零状态库、零 i18n 库、**零 linter、零类型检查**。
- **基线健康**：`npx vitest run` 实跑 **73 文件 / 950 例全部通过，0 失败 0 跳过**（125.96s，exit 0）；`vite build`（独立 outDir）**exit 0**，258 modules。**当前没有任何测试失败在掩盖问题** —— 下面的问题都另给证据。
- 问题集中在三簇：
  1. **HTML/Markdown 注入面两处实质缺陷**：`sanitizeHtml` 会吞掉正文里的 `once=true` / `online=1` / `on_error=1`（已复现）；`PlaceholderInputs` 完全绕过共享管道与消毒（`<img onerror>` 形态可执行）。
  2. **Svelte 5 反应式误用与生命周期**：长按高亮 `non_reactive_update`（功能一半失效）、`MessageList` store 订阅泄漏（每次切会话 +1）、`WorkspaceFileManager` 无 `onDestroy`（预览 AbortController / objectURL / 两个裸 timer）、`bind:this` 非反应式。编译器实测 **70 条告警未清零**。
  3. **卫生问题**：2 个从未被引用的组件（303 行）、11 处零引用导出/方法（其中一个还指向后端**不存在**的路由）、CI **完全不跑前端测试**、`package.json` 有 3 个无任何代码使用的 `dependencies`。
- **死代码规模很小**（约 303 行组件 + ~15 个导出/方法 + 12 条死 CSS 选择器 + 46 个疑似死词典键）；真正有价值的是**去重**（6 份同一套管理页 CSS、3 套 SSE reader 循环、3 套 CDN 加载器、ChatPage 4 个近乎同构的 revoke 函数、1 个逐字节重复的业务函数）与**巨型组件拆分**（3,697 / 3,966 / 3,998 行三巨头）。
- **没有发现"重大安全漏洞"级既成事实**：现有消毒确实剥掉了 `<script>` / `on*` / `javascript:`，但**正文误伤**与 `<iframe>`/`<base>`/`<form action>`/`<style>` 存活是可复现的；`PlaceholderInputs` 一条路径未消毒。未夸大。
- **当前实施状态（2026-12-06 R3 收尾）**：P0 全量 + P1 局部去重/缺陷修复 + P2 结构重构的既定项已落地；独立 `npm ci` 目录内复跑 **94 个测试文件 / 1,122 例全通过（exit 0）**、`eslint . --max-warnings=36` **0 error / 36 warning**、`vite build` **exit 0**，主 index chunk 从 595,915/197,955 降到 **557,351 raw / 186,244 gzip**（en 字典 39,486/13,521 转为按需 chunk）。逐项状态、产物对照与「有意不做」的证据见 §16。

---

## 1. 基线（工作树状态与归属区分）

| 项 | 实测事实 |
|---|---|
| HEAD | `b27729255127229a2e3c3ee78a588c4a91a71c6d`（2026-12-03 02:14:14 +0800），分支 `main...origin/main` |
| 仓库整体 diff | `git diff --shortstat` → **42 files changed, 1511 insertions(+), 1560 deletions(-)** |
| 其中 `web/` | **6 files changed, 284 insertions(+), 50 deletions(-)** |
| `web/` 已跟踪改动（用户既有） | `chat/DownloadProgress.svelte`(+25/-…)、`chat/MessageBubble.svelte`(+27)、`chat/MessageList.svelte`(+19)、`chat/WorkspaceFileManager.svelte`(+64)、`lib/highlight.js`(+114/-…)、`lib/highlight.test.js`(+85) |
| `web/` 未跟踪新文件（用户既有，422 行） | `chat/DownloadProgress.test.js`(80)、`chat/MessageBubble.mobileFullscreen.test.js`(70)、`chat/WorkspaceFileManager.jsonFoldPreview.test.js`(60)、`chat/WorkspaceFileManager.previewProgress.test.js`(51)、`lib/preview-progress.js`(61)、`lib/preview-progress.test.js`(100) |
| 后端侧（P0/P1 已实施未提交） | `runtime/` 21 个 + `tests/` 12 个已跟踪改动 + 10 个未跟踪 `tests/test_*.py`；与 `/cc/tmp/p1-final/P1_STATUS.md` §5 记录一致（该阶段"未触碰 web/**"） |
| `web/dist` | 无跟踪文件（`git ls-files web/dist` 为空）；`web/dist/build_version` md5 在审计前后均为 `476c1bede5a2677171d1e1240f8ab0d2`（未被污染） |

**归属约定**：下文每条问题标注 `HEAD 既有` / `用户未提交改动内` / `未跟踪新文件内`。本轮抽查的缺陷**全部属于 HEAD 既有**（例如长按问题已用 `git show HEAD:web/...` 验证同位置存在）；用户未提交改动与未跟踪新文件**未发现缺陷**，其质量观察见 §1.1。

### 1.1 用户未提交改动的观察（非缺陷，供验收参考）

- `lib/preview-progress.js`（新，61 行，纯函数 + 100 行测试）把"大文件立即显示、小文件反闪烁延迟、收尾补满淡出"的时序策略从组件里抽出，设计干净。
- `lib/highlight.js` 把 `highlightJsonMatches` / `highlightPythonMatches` 提为**导出接缝**，目前只被本文件与其测试引用 → 属**刻意保留的测试接缝**，**不计入死代码**。
- `MessageBubble` 新增移动端全屏附件预览（+27 行）配套 `MessageBubble.mobileFullscreen.test.js`；`MessageList` 新增历史折叠样式配套源文本守卫测试。

---

## 2. 实际执行的验证（命令 / 退出码 / 计数 / 归因）

工作树不变性先取证：审计前后 web 内 189 个文件（排除 `node_modules`）md5 清单与 `git status --porcelain`（58 行）逐一比对 → **完全一致**（见 §12.1）。

| # | 命令（在 `/cc/agents/web`） | 退出码 | 实测计数 | 日志 |
|---|---|---|---|---|
| V1 | `npx vitest run --reporter=default --reporter=json --outputFile.json=/cc/tmp/frontend-audit/vitest.json` | **0** | **73 文件通过 / 950 例通过 / 0 失败 / 0 跳过 / 0 待运行**，125.96s；另有 49 条 Svelte 编译告警（见 §4 FE-17）、5 段测试内预期 `console.warn`、1 条 jsdom 未实现 `HTMLCanvasElement.getContext` 提示、2 条 `binding_property_non_reactive` 运行时告警、1 条 `lifecycle_double_unmount`（来自 `lib/paused-reactivity.test.js` 探针） | `/cc/tmp/frontend-audit/vitest-run.log`、`vitest.json` |
| V2 | `npx vite build --config /cc/tmp/frontend-audit/vite.audit.config.mjs` | **0** | 258 modules；`index.js 678.87 kB (gzip 217.78)`、`index.css 162.31 kB (gzip 25.12)`、`xterm 334.44 kB`；**警告：chunk > 500 kB**；**70 条 Svelte 编译告警**（全量组件编译，见 FE-17） | `/cc/tmp/frontend-audit/build.log`、产物 `/cc/tmp/frontend-audit/dist/` |
| V3 | 为何不自定义 outDir 就不跑仓库 `npm run build` | — | `web/vite.config.js:28-33` 的 `buildVersionPlugin.writeBundle()` 会写 `web/dist/build_version`（虽被 gitignore，仍是工作树内既有文件）。审计配置复用**同一** `svelte()` 插件、去掉该 hook、`root=/cc/agents/web`、`outDir=/cc/tmp/frontend-audit/dist` → worktree 未被写入 | 同上 |
| S1 | 文件级 import 图（含动态 `import()`、`$lib` 别名、扩展名补全） | 0 | 99 个生产文件中**仅 2 个无任何引用** | `scan1.mjs` |
| S2 | 具名 export 消费者扫描（区分生产引用 / 仅测试引用 / 本文件内部） | 0 | 313 个 export，98 个无生产消费者；逐一复核后绝大多数是测试接缝或内部使用 | `scan2.mjs` |
| S3 | 对象导出方法扫描（**别名感知**：`workspace as workspaceApi`、`let wsApi = $derived(remote ? remoteWorkspace : workspaceApi)`） | 0 | 8 个方法零调用点。**反例记录**：不感知别名时误报 49 个（`wsApi.*`/`sessionsApi.*`/`modelsApi.*`），已全部排除 | `scan3.mjs`（朴素版，留作反例）、`scan4.mjs` |
| S4 | 跨文件 ≥8 行重复（窗口指纹 + 极长区合并） | 0 | 161 个原始区 → 合并后 46 个极大区 | `dup.mjs`、`dup-merged.txt` |
| S5 | 同文件内部重复（≥10 行与 ≥6 行两轮） | 0 | WorkspaceFileManager 5 区、Sidebar 5 区、ChatPage 9 区 | `intradup.mjs`、`intradup6.mjs` |
| S6 | i18n 键位差集（zh/en 块花括号配对 + 全仓 `t('字面量')` 收集 + 裸引号键补偿） | 0 | zh 744 / en 733；**11 键仅 zh**；**3 键在使用但两语皆缺**；68 键未被字面量引用（其中 22 个经动态 `t(var)` 使用，46 个无任何引用） | `i18n_keys.mjs`、`i18n_final.mjs` |
| S7 | 注入面探针：把 `markdown.js` 三条正则原样跑 10 个构造 | 0 | 见 FE-04 / FE-05 的复现输出 | 输出内联在下文 |
| S8 | 函数长度/职责度量（缩进启发式） | 0 | 见 §8 | `fnlist.mjs` |
| S9 | 前后端契约校验：抽出前端 91 个 `/v1/*` 字面量路径 vs `runtime/handler_base.py` 等 89 条路由正则 | 0 | **仅 3 条不匹配**，其中 2 条可解释（`/v1/` 探测前缀 `api.js:35`、`/v1/asr/ws` 由 `runtime/handler_asr.py:54` 的 WS 升级处理），**1 条是真缺口**：`/v1/workspace/tree` | `contract.mjs`、`fe-paths.json` |
| S10 | 测试映射：生产文件是否被任一测试 import/引用 | 0 | 102 个生产文件（含 `*.svelte.js`）中 **58 个被引用、44 个零引用**；73 个测试文件里 **23 个真挂载组件**、**11 个是 `readFileSync` 源文本守卫** | `cov.mjs` |
| S11 | 报告内引用行号自检（写文档后） | 0 | 抽查 **58 处 `文件:行号` 断言**（48 主体 + 复核期追加 10）→ **58/58 命中**（0 处行号漂移） | `cite_check.mjs` |

**未执行**（明确声明，不编造）：覆盖率（`--coverage` 需要未安装的 coverage 依赖）、ESLint/格式检查（仓库无 linter 与配置）、`tsc`（无 `tsconfig.json`）、任何浏览器/E2E/真机长按/离线 CDN/内存增长实测、真实后端连接。相关项见 §11。

环境：Node v24.13.0、npm 11.19.0；关键版本 svelte 5.55.1 / vite 6.4.1 / vitest 4.1.2 / jsdom 29.0.1 / marked 15.0.12 / fast-check 4.6.0 / @sveltejs/vite-plugin-svelte 5.1.1 / @xterm/xterm 6.0.0。

---

## 3. 架构与边界（以实际文件为准）

| 层 | 文件 | 规模 | 事实 |
|---|---|---|---|
| 入口 | `index.html` → `src/main.js` | 10 / 11 行 | `mount(App)`；挂载前调用 `installJsonPreviewAutoFit()`，装 **document 级** MutationObserver + ResizeObserver（`lib/jsonPreviewAutoFit.js:59-95`，无卸载路径，进程级单例） |
| 路由 | `src/lib/router.svelte.js` | 64 行 | 手写 hash 路由；模块级 `window.addEventListener('hashchange')`（`:18`）永不解绑（SPA 生命周期，可接受）；`App.svelte:13-14` 计算 `currentPath` / `isChatActive`；`App.svelte:23-33` 用 `{#if}` 注册 7 条路由 |
| 关键不变量 | `App.svelte:18-20` | — | **ChatPage 始终挂载、靠 CSS 显隐**，注释明确说明目的是"页面切换不影响流式推理"。任何拆分/懒加载都不得破坏它 |
| 页面/组件 | 51 个 `.svelte` | 24,642 行 | 前 4 大：`WorkspaceFileManager` 3,998 / `Sidebar` 3,966 / `ChatPage` 3,697 / `AuthSettingsPage` 1,766 |
| 状态 | 10 个 `*.svelte.js` | ≈2.6k 行 | 模块级 `$state` 单例：`session-state`（跨组件"信箱"）、`catalog-state`（带 seq 竞态保护）、`auth-state`、`theme`、`i18n`、`router`、`remote-execution`、`session-env-registry`、`sidebar-width` |
| 服务层 | `lib/api.js` | 2,021 行 | `apiFetch`（401 → `ensureAuthenticated()` 重试一次，`:35` 特判 login）→ `request` → 资源对象（models/tools/mcpServers/promptTemplates/env/tunnel/sessions/auth/build/remoteEnv/agents/workspace）+ 3 条流：`inferStream`（POST SSE）、`sessionFramesHub`、`sessionEventsHub`（每 tab 各一条） |
| 远程环境 | `lib/remote-execution.svelte.js` | 382 行 | 与 `api.js` 平行的一套 `remoteSessions` / `remoteWorkspace`（经母环境 env-proxy） |
| 样式 | 组件 `<style>` ≈9,738 行 + `app.css` 148 + `lib/markdown.css` 199 | — | **无预处理器、无全局 token 文件**（仅 `app.css`/主题里的 `var(--…)`） |
| 与后端边界 | `/v1/*` + 4 类升级通道 | 91 个前端路径字面量 | `/v1/terminals/ws`（每 tab 一条，`lib/terminals-mux.js`）、`/v1/env-proxy`、`/v1/asr/ws`（`lib/asr-client.js`）、`/v1/infer/stream`、`/v1/sessions/frames`、`/v1/sessions/events`；dev 由 `vite.config.js:39-` proxy 到 `localhost:7988`；鉴权走 cookie，无 Authorization 头 |
| 测试 | 73 个 `.test.js` | 15,081 行 | 23 个真挂载（jsdom，`@vitest-environment jsdom` 30 处）；**11 个源文本守卫**（`readFileSync` 断言源码含某片段）；其余为 lib 纯函数/属性测试（fast-check） |

**必须保留的框架钩子（勿按"零引用"清理）**：`vite.config.js:86-96` 把裸 `svelte` 强制解析到 `node_modules/svelte/src/index-client.js` —— 否则 Vitest 侧解析到 server 构建、`mount()` 抛 `lifecycle_function_unavailable`，**组件测试全部失效**。

---

## 4. 问题清单（按证据置信度）

置信度：**A = 已证实**（代码路径明确 / 已复现 / 编译器已报）；**B = 强证据推断**；**C = 疑似/需人工确认**。

### FE-01（A，中）长按压高亮永远不生效：普通 `let` 被模板读取
- 位置：`src/components/chat/WorkspaceFileManager.svelte:1655`（`let longPressInfo`）、`:1658`（`let longPressActive`）；写入点 `:1664-1665`（按下）、`:1669-1672`（定时器触发）、`:1695-1696`（touchend）；**读取点在模板** `:2608`、`:2643`：`class:long-pressing={longPressActive && longPressInfo?.file === file}`。
- 证据：V1、V2 两次编译都报 `non_reactive_update`：`` `longPressInfo` / `longPressActive` is updated, but is not declared with `$state(...)` ``。同文件其余状态一律 `$state`（41 处），可见是遗漏而非风格。
- 归属：**HEAD 既有**（`git show HEAD:web/src/components/chat/WorkspaceFileManager.svelte` 同位置已如此）。
- 影响：移动端长按 500ms 的"按压高亮"反馈不出现（菜单仍能弹，因为 `showContextMenu` 是 `$state`）—— 功能一半失效，且告警长期被忽略。
- 建议：两处改 `$state`；顺带在同一批里做 FE-12（同文件同子系统）。
- 风险：改反应式后 class 更新会走 `each` 里 `file` 对象引用比较，`treeNodes/files` 数组重建时引用稳定性需注意。
- 验证办法：该文件现有 4 个测试中 2 个是源文本守卫，**没有长按行为测试**。新增 jsdom 挂载测试：`touchstart` → 断言 `.long-pressing` 出现、500ms 后消失。

### FE-02（A，中）`MessageList` store 订阅泄漏：每次切会话多一个订阅者
- 位置：`src/components/chat/MessageList.svelte:33-40`（`getContext('appLogoStore').subscribe(value => { logoConfig = value })`，**丢弃返回的 unsubscribe**）；`onDestroy:134-136` 只清 `scrollCorrectionTimer`。
- 证据：`src/components/chat/ChatPage.svelte:3177` 用 **`{#key sessionId}`** 包裹 `<MessageList>` → 每次切换会话都会销毁并重建 MessageList；`appLogoStore` 由 `ChatPage.svelte:80,83` 创建并 `setContext`（writable 生命周期 = ChatPage = 整个 tab）。对照：`AppLogo.svelte:29` 订阅后在 `:34-36` `onDestroy` 里 `unsubscribe()` —— 同一 store 的正确写法已在别处存在，说明这里是漏写。
- 归属：HEAD 既有。
- 影响：订阅者随会话切换**无上限累积**；store 每次变更会向已销毁组件的 `$state` 写入；长会话工作日内反复切会话会持续放大。
- 建议：保存 unsubscribe，`onDestroy` 调用；更彻底的做法是把 logo 配置外置到 `*.svelte.js` 模块状态（该文件已不再需要 legacy store 契约）。
- 风险：极低。
- 验证：新增测试断言"unmount 后向 store 写入不触发已销毁组件的订阅回调"（或 mock subscribe 计数）。

### FE-03（A，高）`PlaceholderInputs` 绕过共享 markdown 管道，**完全未消毒**

**证据分三档（2026-12-06 验收复核实测，证据件见 §13）**：A 静态成立、B 隔离 DOM 已复现"属性存活"、C 只在启用脚本的 DOM 里复现了 handler 执行，**真实浏览器未复现**。

- A｜静态事实：`PlaceholderInputs.svelte:16`（`previewHtml` 的 `$derived`）、`:19-21`（`{{name}}` → `\x00PH_START\x00`）、`:26`（`marked.parse(escaped, { gfm: true, breaks: true })`）、`:32-33`（标记换回 `<mark class="ph">`）、`:48` `<div class="preview-content">{@html previewHtml()}</div>`。全文件 96 行，`grep -n "sanitizeHtml\|renderMarkdown"` → **0 命中**（该文件从不接管道）。对比：`src/lib/markdown.js:1-12` 文件头明确写"聊天消息与文件预览都必须走这里，避免两套 marked 配置漂移（历史上文件预览漏接 mermaid/math/sanitize 就是这种漂移的产物）"，本文件是该注释警告的复发点。
- B｜隔离 DOM（挂真组件）：`/cc/tmp/frontend-audit/r2/dom.test.mjs`（vitest 4.1.2 / jsdom 29.0.1 / svelte 5.55.1）。payload `hi {{name}} <img src="__missing__.png" onerror="window.__R2_PWNED__=1">` → 渲染后 `.preview-content` 为 `<p>hi <mark class="ph">name</mark> <img src="__missing__.png" onerror="window.__R2_PWNED__=1"></p>`，`img.getAttribute('onerror')` **存活**。**该环境下 handler 未执行**（计数 0），且原因不是"浏览器也不执行"：vitest 的 jsdom 里 `typeof img.onerror === 'object'`（内联 handler 根本没被编译，见 `r2/dom2-run.txt`）→ 这条 harness 不具备判定执行性的能力。
- C｜执行性：`/cc/tmp/frontend-audit/r2/fe03_exec_probe.mjs` 按 `:19-34` 逐字复刻该组件的字符串变换，产物交给 `jsdom({runScripts:'dangerously'})` 的 `innerHTML`（与 `{@html}` 同语义）→ `img.onerror` / `button.onclick` 的 `typeof` 均为 **function**，触发后 `__PWNED_IMG__=1`、`__PWNED_CLICK__=1`；同 payload 过 `sanitizeHtml` 后 handler 变回 `object`、两个计数为 0。**仍未复现的一环**：jsdom 不发起 `<img>` 资源加载，`error` 不会自发到来（`complete=false`、`naturalWidth=0`），需手动 `dispatchEvent(new Event('error'))`；浏览器里"src 指向不存在的图片 → error 自发触发"未做实机验证（§12.0）。→ 结论口径：**上游可控文本里的 `on*` 属性确实进入 DOM 并具备可执行性；端到端（真实浏览器自发触发）未复现**。
- 可达前置条件（本轮新查，收紧了"任意模板"的口径）：`PromptTemplateSelector.svelte:47-51`（点击）与 `:61-67`（列表加载后自动选中）按 `extractPlaceholders(tpl.content).length === 0` 分流——**无占位符的模板走 `MarkdownRenderer`（走管道+消毒）**，只有**含 `{{name}}` 的模板**走 `PlaceholderInputs`（挂载点 `ChatPage.svelte:3220-3224`；无占位符分支 `:3226-3228`；`PlaceholderInputs` 全仓仅此一处挂载）。故 payload 必须同时含占位符与事件属性；上述两次复现的 payload 已满足该条件。
- 谁可控 / 有无上游净化：**能访问该实例 API 的调用方**（写入面）。`POST /v1/prompt-templates`（路由 `runtime/handler_base.py:265`，handler `runtime/handler_api.py:602-626`：只检查 `template_id`/`content` 两个键存在，`:620` 把 `body["content"]` 原样交给 `mgr.create`）；`PUT /v1/prompt-templates/{template_id}`（路由 `:308`，handler `:739-759`，`content=body.get("content", "")`）。无长度/类型/字符约束；**后端全仓 `html.escape` / `bleach` / `sanitiz` 0 命中**。落盘为**单一共享文件** `_DATA_DIR/prompt_templates.json`（`runtime/server.py:57`、`:741`），读取走 `GET /v1/prompt-templates`（路由 `:204`，`handler_api.py:291-300`）→ 一个会话写入的模板会出现在所有会话的下拉列表里。另一条上游与"导入配置 / 远端环境同步"一致：`runtime/env_manager.py:125`、`:719-720`（整份 `prompt_templates.json` 参与同步包），`runtime/handler_api.py:2297`（收到后热加载）。
- 有无 CSP 兜底：**本仓库不下发 CSP**。`runtime/*.py` 与 `web/index.html` 中 `Content-Security-Policy` / `default-src` **0 命中**；`send_header("…")` 种类统计（`runtime/*.py`）只出现 `Content-Type`/`Content-Length`/`Cache-Control`/`Content-Disposition`/`Connection`/`Last-Modified`/`ETag`/`Accept-Ranges`/`X-Accel-Buffering`/`Set-Cookie`/`Content-Range`/`X-Session-Id`/`Vary`/`Transfer-Encoding`/`Content-Encoding`。**边界**：这只能证明"代码里不带 CSP"，不能排除部署方在网关/nginx 侧注入 → "无 CSP 因而未转义属性必然可执行"属推断，不是实测。
- 与 FE-05 的边界（避免自相矛盾）：FE-05 的"没有证据表明可执行任意 JS"只覆盖**走 `sanitizeHtml` 的共享管道**（`script`/`on*`/`javascript:` 被剥）；FE-03 这条路径**根本不过 `sanitizeHtml`**。对照实测见 C 档：差异只在"有没有过那道消毒"，不是 marked 输出差异。
- 其余 `{@html}` 的对照（避免"任意 JS 泛化"）：全仓 12 处 `{@html}` 里，`MarkdownRenderer:24` 与 `WorkspaceFileManager:2828` 走管道+消毒；`MessageBubble:266/432/437`、`ToolCallCard:236/254/269`、`ToolCallTestPage:117`、`ToolDetail:53`、`JsonEditor:46` 的数据源是 `highlight.js` 产物，而 `highlight.js` 先转义（`:351-357` 转 `& < > "`，`:439-443` 逐段 `escapeHtml`）→ **FE-03 是唯一"既不转义也不消毒"的一条**，不宜写成"注入面普遍可执行"。
- 建议（本轮未实施）：改走 `renderMarkdown(...)` 再补 `<mark>`。**注意（本轮更正原报告的表述）**：`\x00PH_START\x00` 标记逻辑**只存在于** `PlaceholderInputs.svelte:19-34`，`markdown.js` / `placeholder.js` 内没有（`grep -n "PH_START\|\\\\x00" src/lib/markdown.js src/lib/placeholder.js` → 0 命中）→ 接回管道时占位符标记注入必须放在 `sanitizeHtml` **之后**，否则会失去高亮框。
- 风险：该组件**当前无任何测试**（§10 覆盖缺口清单），改动前应先补一条渲染快照/存在性测试。
- 验证办法：新增测试：含占位符的模板（如 `{{name}} <img src=x onerror=alert(1)>`）过组件后断言输出 HTML 不含 `onerror`；并保留 `r2/fe03_exec_probe.mjs` 作为"消毒前/后 handler 差异"的对照脚本。

### FE-04（A，高）`sanitizeHtml` 剥掉正文里的 `once=true` / `online=1` / `on_error=1`
- 位置：`src/lib/markdown.js:24-29`（`sanitizeHtml` 三条链式 replace：`:26` script、`:27` `\bon\w+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)`、`:28` `javascript:` → `about:blank`）；调用点 `renderMarkdown:76`，**消毒是最后一步 `:87` `return sanitizeHtml(raw)`**；消费者：`MarkdownRenderer.svelte:8`（`$derived(renderMarkdown(content))`）+ `:24` `{@html html}`、`WorkspaceFileManager.svelte:2828` `{@html renderPreviewHtml(...)}`。
- **正则作用域 = 整段 HTML 字符串（本轮实测，不再是推断）**：三条 replace 直接串在 `marked.parse` 的产物上，中间没有任何按标签/按属性的切分（`:25-28` 就是三条正则链式调用）。因此正文、`<code>`/`<pre>` 内部、highlight 生成的 `<span>` 一律同等对待。判据：同一 HTML 里只改一处 `onclick` 也只删那一处（`r2/proof-run.txt`），且下面的代码块案例里被删的是**高亮 span 内部**的片段。
- 正文复现（真实调用 `renderMarkdown`，逐字输入 → 输出；完整输出见 `/cc/tmp/frontend-audit/r2/proof-run.txt`）：
  - `把开关 once=true 设为 1，online=1 表示在线。` → `<p>把开关  设为 1， 表示在线。</p>`（两个赋值各被吞成一个空格）
  - `the flag on_error=1 is set` → `the flag  is set`
  - `shell: on_submit="echo hi"` → `shell: `（**整段尾巴被清空**，因为 `[^\s>]+` 把引号串连同后续一起吃掉）
  - `value one=1 today` → `value  today`（`one=` 也命中：`\bon\w+` 不要求真是事件名）
- 代码复现（本轮新证据，比原报告更严重：损坏的是**用户代码内容本身**）：
  - 围栏块（输入 ```` ```bash ⏎ export once=true; online=1 ⏎ echo done ⏎ ``` ````）→ 可见代码变成 `<span class="hl-keyword">export</span>  class="hl-keyword">true</span>; `——`once=true` 连同高亮 span 的一部分被删，**残留半截标签**；而 `data-raw-code` 的 base64（`ZXhwb3J0IG9uY2U9dHJ1ZTsgb25saW5lPTEK…`）未受影响 → "复制"按钮拿到的是正确代码，屏幕显示的是坏代码，**同一屏两个来源不一致**。
  - 行内码（输入 `` 运行 `online=1` 即打开 ``）→ `<p>运行 <code>> 即打开</p>`：`[^\s>]+` 把 `online=1</code` 一起吃掉，**`</code>` 闭合被删**，后续正文一并被破坏。
- **不误伤的反例**（写修复时的护栏，原报告口径需据此收紧）：`flag xxx_on=1` 与 `_on=1` **存活**（`\bon` 要词边界，`_` 属于 `\w`）；JSON 冒号写法 `{"on_submit": 1, "once": true}` **存活**（没有 `=`）。→ 原报告"类 JSON 文本会被吞"更正为：受害形态是 **`key=value`**（shell 参数、env 赋值、URL query、日志片段），不是"任何看起来像 JSON 的文本"。
- 顺带实测的两条边界（属 FE-05 作用域，不在 FE-04 判定内）：真 handler 确实被剥（`<img src=x onerror=alert(1)>` → `<img src=x >`；`<a href="#" onclick="evil()">x</a>` → `<a href="#" >x</a>`）；但 `javascript:` 的改写会产出**畸形 URL**：`[click](javascript:alert(1))` → `href="about:blankalert(1)"`（不是干净的 `about:blank`）。
- 现有测试仍是"只有正例"：`src/lib/markdown.test.js:38-44`（`renderMarkdown` 剥 script/onerror/javascript:）、`:85-94`（`sanitizeHtml` 剥 script 未闭合变体与裸值 `onmouseover=f()`）——**没有任何"不该剥"的反例断言** → 任何白名单化改动目前没有回归护栏。
- 建议：把剥 `on*` 从"全串正则"改为"仅在标签内属性位置"（先扫 `<…>` 片段再处理属性），或引入成熟 sanitizer（需用户批准新增依赖，见 Q2）；同时补误伤反例测试。
- 风险：所有 markdown 消费者（聊天 + 文件预览）都会受影响，必须成对回归 `markdown.test.js` 全部用例 + 代码块高亮 span 不被误伤。
- 验证办法：新增 6 条断言即可锁住行为：上述 4 条误伤反例（`once=true` / `online=1` / `on_error=1` / 围栏与行内代码原文保留）+ `xxx_on=1`、`_on=1` 仍存活 + `<a onclick=…>` 仍被剥。

### FE-05（A，中）注入面是黑名单正则，`<iframe>`/`<base>`/`<meta refresh>`/`<object>`/`<embed>`/`<form action>`/`<style>` 全部存活
- 位置：同上 `src/lib/markdown.js:26-28`（`:26` script、`:27` on*、`:28` javascript:）。
- 证据（同探针，输出 `SURVIVES` 即原样返回）：
  ```
  <iframe src="https://evil.example/emb"></iframe>             SURVIVES
  <base href="https://evil.example/">                           SURVIVES
  <meta http-equiv="refresh" content="0;url=…">                 SURVIVES
  <object data="…"></object> / <embed src="…">                  SURVIVES
  <form action="https://evil.example/"><input name=p></form>    SURVIVES
  <style>body{background:url(https://evil.example/track)}</style> SURVIVES
  <img src=x onerror=alert(1)> / <svg onload=…>                 已剥离
  ```
- 诚实边界：**没有证据表明可执行任意 JS**（`<script>` / `on*` / `javascript:` 确被剥）。可达危害是：聊天内容 / 工作区文件预览里的**内容伪装与钓鱼 UI**（同页就有 `AuthDialog` 密码框）、**iframe 内嵌**、`<base href>` 改变相对链接落点、`<style>`/外链图片造成的**外联（IP/referrer 泄漏）**。
- 本轮（2026-12-06）复核：`<iframe>` / `<base>` / `<style>` 三条已用**真实 `renderMarkdown`** 重新确认原样存活（`/cc/tmp/frontend-audit/r2/proof-run.txt`）；`<meta refresh>` / `<object>` / `<embed>` / `<form action>` 本轮**未重跑**，仍引首轮探针结论。另实测一条新边界：`javascript:` 改写会产出**畸形 URL** `about:blankalert(1)`（见 FE-04 末条）——仍不可达脚本，但比"干净替换"更脏。`on*` 与 `<script>` 的剥离本轮再次确认有效。
- 归属：HEAD 既有。
- 建议（保守、零新依赖）：黑名单补 `iframe|object|embed|base|form|meta|link|style|svg`，并给 `<a>` 补 `data:`/`vbscript:` 拦截（`rel="noopener noreferrer"` 已有）。
- 风险：白名单方案会改变现有渲染（表格 / 数学 / mermaid 占位 span / 代码块 div），必须成对更新 `markdown.test.js`。

### FE-06（A，低）i18n 键位缺口与"回退失效"
证据（S6）：
1. **zh 有、en 无**（11 个）：`toolTestButton`、`toolTestTitle`、`toolTestArgs`、`toolTestSubmit`、`toolTestRunning`、`toolTestSuccess`、`toolTestFailed`、`toolTestMcpRoute`、`toolTestWorkspaceHint`、`toolTestBase64Auto`、`toolTestBase64AutoHint`（zh 块 `src/lib/i18n.svelte.js:854-864`；en 块起于 `:867`，全块无这些键）。`t()` 的三级回退（`:1726` `dict[key] ?? translations.zh[key] ?? key`）→ **英文界面在工具测试页显示中文**。
2. **两边都没有、却在使用**（3 个）：`t('send')`（`chat/AskUserDialog.svelte:148`）、`t('splitView')` / `t('unifiedView')`（`chat/FileDiffViewer.svelte:154`）→ 界面直接渲染键名。
3. **防御式回退被 `t()` 语义抵消**：`FileDiffViewer.svelte:154` 写的是 `t('splitView') || 'Split view'`；`t()` 缺键时返回**键名本身（truthy）**，`||` 分支永不生效 —— 可复现的"看着有兜底其实没有"。
- 建议：补 3 个键 + en 的 11 个 `toolTest*`；把 S6 的键位差集检查写成一条 Vitest 用例（纯文本解析，零新依赖）防再漂移。**"缺键返回键名"是否改为返回空串需用户决定**（Q3）。
- 风险：无。

### FE-07（A，中）绕过 `apiFetch` 的原生 `fetch`：401 不再触发登录重连
- 位置（生产代码内原生 `fetch`）：`lib/auth-state.svelte.js:57`（`POST /v1/auth/login`，与 `api.js:1796 auth.login()` **重复实现**）、`chat/ChatPage.svelte:815`（`DELETE /v1/terminals/{sid}`）、`chat/WorkspaceFileManager.svelte:1099`（预览下载）、`setup/AuthSettingsPage.svelte:257`（`op=hello` no-store）、`chat/VoiceInput.svelte:71`（ASR health）、`lib/remote-execution.svelte.js:225/346/377`。
- 影响：授权过期时这些调用**不会弹登录框并重试**（其余走 `request()` 的会）；`auth-state` 自实现 login 还导致错误解析两套（`authErrorMessage` vs `throwResponseError`）。
- 建议：`auth-state` 改调 `api.js` 的 `auth.login()`（顺带让 §5 那个零引用导出变成"在用"）；下载类保留原生 fetch 但换成 `apiFetch`（它支持 `signal` 与任意 opts）。
- 风险：`apiFetch:35` 对 `/v1/auth/login` 有特判以避免自嵌套重试，迁移时要保留。

### FE-08（A，低-中）`WorkspaceFileManager` 无 `onDestroy`：预览请求 / objectURL / 两处裸 `setTimeout`
- 证据：该文件 `grep onDestroy` → **0 命中**（仅 3 个 `$effect`：`:363/:779/:1459`）。`previewAbortController` 只在 `closePreview`/`downloadPreviewContent` 路径 abort（`:1055`），`:1099` 发起下载；`URL.createObjectURL` 在 `:1191`，`revokeObjectURL` 在 `:1049`；`:1675`（`suppressMenuRelease` 5s 保底）与 `:1677`（`longPressFired` 400ms 兜底）两个 `setTimeout` 的 **handle 未保存**（对照：`:1666` 的 `longPressTimer` 已正确保存并在 `:1692` 清理）。另 `:913` `nameFilterTimer`、`:1090/:1146` 预览进度计时器同样只在部分路径清理。
- 影响：预览大文件途中切走会话 / 切 workspace（ChatPage 会重建该组件）时，in-flight 下载与 objectURL 不释放；兜底定时器在卸载后仍会写状态（现写普通 `let` 不会重渲染，但 FE-01 改成 `$state` 后就会造成卸载后写入 —— **两项必须同一批改**）。
- 建议：加 `onDestroy`（abort + revoke + 保存并 clear 两个 timer），与 FE-01 一批做。
- 未验证：卸载泄漏未实测（需新增挂载测试），不作夸大描述。

### FE-09（A，低）编译告警未清零（实测 70 条 / 全量构建）
V2 输出全量统计（V1 为组件子集，49 条）：

| 告警 | 条数 | 代表位置（当前行号） |
|---|---|---|
| `a11y_*` 合计 | **40** | 非交互元素带 click 无键盘处理 15（`ChatPage:3027,3089`；`Sidebar:2432,2454,2475,2493,2494,2520,2521,2560,2933,2935,2967,2969,3133`；`WorkspaceFileManager:2532`）；`<div>`/`<a>` 带交互缺 ARIA role 12；`role="menu"` 缺 `tabindex` 4（`Sidebar:2432,2454,2475,2560`）；`role="dialog"` 缺 `tabindex` 4（`Sidebar:2494,2521,2935,2969`）；label 未关联控件 3（`ToolCallTestPage:84`、`AgentForm:202,207`）；`<a>` 无 href 带 click（`ChatPage:3089`）；`<video>` 无 captions（`WorkspaceFileManager:2819`） |
| `state_referenced_locally` | **14** | `McpToolForm:10,11,12,12,13`、`ToolForm:11,12,13,34,35`、`ModelForm:14`、`AgentForm:12`、`ToolCallTestPage:12`、`ChatPage:699` |
| `css_unused_selector` | **12** | 本轮离线复现（`/cc/tmp/frontend-audit/r2/csscompile.mjs`，用仓库自带 `svelte.compile`，**正好 12 条、行列与构建日志一致**）：`ToolForm:337:9`(`select`)、`ModelForm:420:2`(`.form-row`)、`:421:2`(`.form-row .form-group`)、`:424:9`(`select`)、`:424:17`(`textarea`)、`:436:2`(`textarea`)、`AgentsPage:149:2`(`.agent-avatar img`)、`:150:2`(`.avatar-emoji`)、`AgentForm:279:2`+`:280:2`(`.json-editor:has(textarea:disabled)` 及其 `::after`)、`AgentSelector:299:2`(`.agent-icon`)、`MessageList:608:2`(`.empty-custom-logo`)。**注意告警是逐 selector 报的、不是逐规则** → 分类见 FE-09 末段 |
| `non_reactive_update` | 2 | FE-01（`WorkspaceFileManager:1655,1658`） |
| `event_directive_deprecated` | 2 | `lib/components/IconDisplay.svelte:140,141`（`on:load`/`on:error` 已废弃，应改 `onload`/`onerror`） |
| 运行时 `binding_property_non_reactive` | 2（V1） | `ChatPage.svelte:3164` `bind:this={termData.ref}` 绑定到非反应式属性 |
| 运行时 `lifecycle_double_unmount` | 1（V1） | 来自 `src/lib/paused-reactivity.test.js` 探针（测试内重复 `unmount()`），**非生产缺陷** |

已核读后的分类判断（避免机械按告警判缺陷）：
- 14 条 `state_referenced_locally` 中，**6 个表单组件是刻意的"从 prop 播种本地 state"**（`AgentForm:12` 的 `const _init = agent ?? {}` 等）。已验证当前流程安全：`SetupPage.svelte:242-286` 的 `handleEditTool/handleEditMcpTool/handleEditAgent` 都会**切换 `activeTab`**，因此表单必然重新挂载播种。→ 风险仅在"将来在同一 tab 内切换编辑对象"的新流程出现；建议加 `{#key}` 或注释说明，属可豁免项。
- `ChatPage.svelte:699`（`let lastLogDirModeSessionId = sessionId`）是**刻意捕获初值**（后续在 `$effect` 里比对），属误报级告警 → 建议加注释而非改代码。
- `ToolCallTestPage.svelte:12` 属**需人工确认**（该页从 SetupPage 以 `testingTool` 传入，切换工具时 tab 会变 → 大概率同样安全）。

**12 条 `css_unused_selector` 的分类（本轮改写；原句"是真死样式"证据强度不足）**

先补两条本轮实测的机制事实（`/cc/tmp/frontend-audit/r2/scope_probe.mjs`、`r2/class_on_component.mjs`，svelte 5.55.1）：
1. 被 warn 的规则**不进入 CSS 产物**：编译输出里写成 `/* (unused) .agent-avatar img { … }*/`。真实产物核对（`web/dist/assets/index-BjY1u-hD.css`，`web/dist/build_version = 261205_193533`）：`.empty-custom-logo` **0 次**、`.avatar-emoji` **0 次**、`.agent-avatar img` **0 次**、`.agent-icon` 规则 **0 次**（只有 `.agent-icon-placeholder` 1 次）、`form-row.svelte-1iyg8cm`（ModelForm 自己的 hash）**0 次**，而 ModelForm 其余规则（同 hash）出现 **87 次** → **这些规则今天确实不生效**。
2. warn **不等于"该 class 在 DOM 里不存在"**：`class="x"` 写在**组件标签**上、`className` 作为 prop 传进子组件元素、`{@html}` 里的 class、`class:list` 里的动态 class、只在 JS 里 `classList.add` 的 class——**五种写法全部 warn 并被剔离**（`r2/scope_probe.txt` Q2 五例）。→ 警告只证明"本组件静态标记里没有匹配元素"，不证明"没有样式意图"或"DOM 里没这个 class"。

据此分三档（"能删" ≠ "该删"）：
- **A 档｜组件内确实无该元素，删除对当前行为无影响（确定删除候选，6 条）**：`ModelForm:420` `.form-row`、`:421` `.form-row .form-group`（该文件里 `grep -n "form-row"` 只命中这两行 CSS；同名 class 在 `EnvPage`/`AuthSettingsPage` 有，但那是各自的 hash，scoped 不跨文件）；`ModelForm:436` `textarea`（该文件 `<textarea>` / `<select>` **0 命中**）；`ModelForm:424:9` `select`、`:424:17` `textarea`（同前）；`ToolForm:337:9` `select`（该文件 `<select>` **0 命中**；参数编辑器是 `<input>` + `JsonEditor`，见 `ToolForm:261-275`）。
- **B 档｜规则已被剔离 = 意图没实现；删样式=放弃意图（需决策，不按"死代码"处理，4 条）**：`MessageList:608` `.empty-custom-logo`（挂在 `<AppLogo class="empty-custom-logo" />`，`MessageList:431`；`AppLogo.svelte:16` 以 `class: className = ''` 接并在 `:83` `class={className}` 落地 → **DOM 里确有该 class**）；`AgentSelector:299` `.agent-icon`（`AgentSelector:133/176/200` 三处 `class="agent-icon"` 挂在 `IconDisplay` 上；`IconDisplay.svelte:16` `class: className = ''` → `:144` / `:151` 把它写进 img / span）；`AgentsPage:149` `.agent-avatar img`、`:150` `.avatar-emoji`（`AgentsPage:84-85` `<div class="agent-avatar"><IconDisplay … /></div>`，img 由 `IconDisplay:134` 渲染且带子组件自己的 hash）。→ 两种修法**行为不同**：删（承认放弃）vs 改 `:global()` / 样式下移到子组件（**会改变外观**：头像图想要 `width:100%;height:100%;object-fit:cover`，空状态 logo 想要定制样式）。仍属 Q5' 决策，但已不是"要么死要么失效"的悬案——**已确认是后者**。
- **B 档｜规则已被剔离 = 意图没实现；删样式=放弃意图（需决策，不按"死代码"处理，4 条）**：`MessageList:608` `.empty-custom-logo`（挂在 `<AppLogo class="empty-custom-logo" />`，`MessageList:431`；`AppLogo.svelte:16` 以 `class: className = ''` 接并在 `:83` `class={className}` 落地 → **DOM 里确有该 class**）；`AgentSelector:299` `.agent-icon`（`AgentSelector:133/176/200` 三处 `class="agent-icon"` 挂在 `IconDisplay` 上；`IconDisplay.svelte:16` `class: className = ''` → img 在 `:137` `class="{className} loaded/loading …"`、emoji 分支 `:145` `class="icon-emoji {className}"`、文本分支 `:152` `class="icon-text {className}"`，都带子组件自己的 hash）；`AgentsPage:149` `.agent-avatar img`、`:150` `.avatar-emoji`（`AgentsPage:84-85` `<div class="agent-avatar"><IconDisplay …/></div>`，img 由 `IconDisplay:134-142` 渲染 → 匹配的是"父组件作用域里的 img"，而 img 带的是子组件 hash，故不命中）。→ 两种修法**行为不同**：删（承认放弃）vs 改 `:global()` / 样式下移到子组件（**会改变外观**：头像图想要 `width:100%;height:100%;object-fit:cover`，空状态 logo 想要定制样式）。仍属 Q5' 决策，但已不是"要么死要么失效"的悬案——**已确认是后者**。
- **C 档｜跨组件 `:has()`，语义待定（2 条）**：`AgentForm:279` `.json-editor:has(textarea:disabled)` 与 `:280` 的 `::after`。`.json-editor`（`JsonEditor.svelte:41`）与 `<textarea>`（`:47`）都在子组件内，且 JsonEditor 自带 `textarea:disabled { opacity:.6; cursor:not-allowed }`（`:140`）→ 父组件这条不可能命中，它想额外做的事（整块置灰 + `::after` 盖一层禁点）**其实没生效**。删 / 修同样是产品决策（同 Q5' 一类）。
- **护栏（本轮新发现，最容易出事的一处）**：告警是**逐 selector** 报的。`ModelForm.svelte:424` 实际是一整条 **`input, select, textarea { padding: 8px 10px; border: 1px solid var(--border); … }`**（本轮读该行），被 warn 的只有列表里的 `select`（424:9）和 `textarea`（424:17），**`input` 是在用的**；`ToolForm.svelte:337` 同理。→ 若按告警"删掉整条规则"，会连带干掉 `input` 的 padding/border。实施时只删列表项；只有 `ModelForm:436`（独立成行的 `textarea { resize: vertical; … }`）这种才适合整行删。
- 仍未做的一步（把它们升到"绝对确定"的唯一硬办法）：真实页面里对这些 selector 做 `querySelector` 断言或逐项目视截图。本轮只做到"编译产物 + 本组件标记 + 子组件标记"三层一致，**没有浏览器证据**（见 §12.0）。

### FE-10（A，低）`package.json` 依赖分类错放：3 项在 `dependencies`，但脚本/config/构建/源码/peer 五层都无消费者
- 位置：`web/package.json:23-28`（三项都在 **`dependencies`**）：`pnpm@^10.33.0`、`typescript@^6.0.2`、`vite-plugin-svelte-monorepo@github:sveltejs/vite-plugin-svelte`。
- **判定"未被使用"用了五层证据（本轮补齐，不只靠"代码零引用"）**：
  1. **scripts**：只有 `dev/build/preview/test` = `vite` / `vite build` / `vite preview` / `vitest run` —— 无 `tsc`、无 `pnpm …`、无 `check`。
  2. **config**：`web/vite.config.js:1-4` 只 import `vite`、`@sveltejs/vite-plugin-svelte`、`fs`、`path`；**`web/` 下没有 `tsconfig.json` / `jsconfig.json` / `svelte.config.js`**（本轮 `ls` 确认）→ 没有任何工具会读 typescript；`web/src` 里唯一的 TS 文件是 `env.d.ts`（纯声明，见 FE-11）。
  3. **源码/构建引用**：`grep -rn "svelte-monorepo" web/vite.config.js web/src` → **0 命中**；全仓 `pnpm`（排除 `node_modules`/lock）只出现在 `web/package.json` 与本文档；CI 两个 workflow 用 `npm ci` / `npm run build`（Node 20）。
  4. **lock 实际安装**（本轮读 `package-lock.json`，lockfileVersion 3）：三项都在，且 `dev` 字段为 `None` → **`npm ci` 真会按生产依赖装它们**。其中 `vite-plugin-svelte-monorepo` 的 `resolved` = **`git+ssh://git@github.com/sveltejs/vite-plugin-svelte.git#8b3687bc…`** → 与 devDependencies 里的 `@sveltejs/vite-plugin-svelte` **同一个仓库**，等于多装一份同源拷贝。
  5. **peer 排查**（本轮读 `web/node_modules/*/package.json`）：`svelte` 无 `peerDependencies`；`@sveltejs/vite-plugin-svelte` 只 peer `svelte`/`vite` → typescript **不是框架的 peer 要求**，移除不会破坏 svelte/vite 解析。
- **唯一间接消费者（所以不能写成"绝对无用"）**：`runtime/builtin_tools_coding.py:882-883` 对 `.ts/.tsx` 跑 `npx --yes tsc --noEmit --allowJs --checkJs`。它是按扩展名触发、面向"被编辑的目标项目"的通用检查器；若目标项目恰好是本仓库且带 `web/node_modules`，npx 会命中这份 typescript。属潜在/间接消费，不构成 web 构建链依赖。
- **分层结论（按证据强度）**：
  - *确定错放*：三项都属工具链，与 `dependencies` 语义不符（真正运行时依赖只有 `@xterm/*`、`marked`）。
  - *可判定冗余（证据最强）*：`vite-plugin-svelte-monorepo` —— 无 import、无 config、与已装插件同源。删它要同步处理 `.gitignore:43-45` 那条注释。
  - *待用户定（不判死）*：`typescript`（是否顺手补 `check`，与 Q7 的 linter 取舍同层）、`pnpm`（将来是否改用 pnpm 安装，属团队约定）。
- 连带事实：`.gitignore:43-45` 注释说"锁文件必须跟踪，因为 `web/package.json` 把一个依赖钉到 `github:` URL" —— **而那个依赖正是上面这条冗余项**。即"钉 URL 带来的 lockfile 维护成本"目前只换来一份没人 import 的同源拷贝。
- 影响：CI `npm ci` 时间与体积；读者误解（以为项目用 pnpm/TS）；`git+ssh` 形态的 git 依赖对拉取环境有额外要求（见"未验证"）。
- 建议：**需用户决定（会改 `package.json` + `package-lock.json`）**（Q4）：删冗余项 / 把 pnpm·typescript 移 `devDependencies` / 补 `check` 脚本。本轮**未改依赖、未跑 `npm install`**。
- 未验证（本轮不推断）：**没有**在干净机器上跑 `npm ci` 验证 `git+ssh` 依赖在无 SSH 凭证环境能否拉取；也没测"删项后 `npm ci` + `npm run build`"（改 lock 需批准，Q4）。

### FE-11（A，低）`src/env.d.ts:4` 声明的 `__BUILD_TIME__` 已不存在
- 证据：`grep -rn "__BUILD_TIME__" src index.html vite.config.js` → **只有这一行声明**。仓库实际改用 `dist/build_version` 文件（`vite.config.js:32`）+ 后端 `frontend_build`（`api.js:1801-1828`，`AuthSettingsPage.svelte:189-190` 消费）。
- 影响：给读者/IDE 一个不存在的编译期常量，属过期类型契约。P0 级清理，零行为影响。

### FE-12（A，低）默认 favicon 必然 404
- 证据：`src/lib/components/AppLogo.svelte:54` 未配置 logo 时回退 `'/favicon.svg'`，并在 `:67-77` 的 `$effect` 里把它写进 `<link rel="shortcut icon">`；`web/public/` 实际只有 `logo.svg`；V2 构建产物 `dist/` 也只有 `index.html`、`assets/`、`logo.svg`；`index.html` 无 `<link rel="icon">`。
- 影响：默认部署每个 tab 一次 404（控制台噪声 + 默认图标缺失）。
- 建议：新增 `web/public/favicon.svg`（可复用 logo）**或**把回退改成 `/logo.svg` —— 属**需用户选择**（Q5）。

### FE-13（A，中）CI 完全不跑前端测试
- 证据：`.github/workflows/` 实际只有 `installer-check.yml`、`release.yml`；两者对 web 的动作都是 `npm ci && npm run build`；`grep -c vitest .github/workflows/*.yml` → **两个文件都是 0**。
- 影响：950 例前端测试**没有任何门禁**；FE-01/FE-04/FE-05/FE-06 这类（编译器告警、源码文本守卫、注入面）只在本地 `npm test` 才暴露。后端同样不在 CI 跑 pytest（`/cc/tmp/p1-final/P1_STATUS.md` §4 记录同一缺口）。
- 建议：在 `installer-check.yml` 加一步 `npm test`（或独立 job）。属 CI 变更，**需用户确认**（Q6）。

### FE-14（A，低）构建产物：主 chunk 678.87 kB（gzip 217.78 kB）
- 证据：V2 输出 + Vite 自身 "chunk larger than 500 kB" 警告。现有 `manualChunks` 只拆 xterm（`vite.config.js:64-77`，注释解释过原因）。
- 构成线索：`i18n.svelte.js`（1,740 行，中英两套字典全量内联进主包）、`App.svelte:4-11` 顶部**静态** import 7 个页面 + ChatPage。
- 建议（P2）：管理页与 en 字典改动态 import。**硬约束**：不得破坏 `App.svelte:18-20` 的"ChatPage 常驻挂载"不变量（Q7）。

### FE-15（B，中）前端调用后端不存在的路由：`workspace.tree()`
- 证据（S9 契约校验 + S3 零引用）：`lib/api.js:2000` `tree: () => request('GET', \`/v1/workspace/tree?path=...\`)`；`runtime/handler_base.py` 路由表有 `/v1/workspace/list|children|search|content|download|thumbnail|paste-dir|rename|mkdir|duplicate|move|copy|upload/*|delete`，**没有 `/v1/workspace/tree`**；文件树实际走 `wsApi.children(...)` 懒加载（`WorkspaceFileManager` 12 处）。全仓 `grep "\.tree("` 只有 `Sidebar.svelte:667` 的 `sessions.tree()`（那是 `/v1/sessions/tree`，存在）。
- 影响：双重死 —— 前端零引用 + 一旦被调用必然 404。属"死代码 + 契约漂移"叠加，是 §5-A 里最该删的一项。
- 建议：删 `api.js:2000` 与 `remote-execution.svelte.js:251`（后者同样零引用）。若要真正的 tree 能力，应在后端加路由而不是前端留坑。
- 风险：无（零引用）。

### FE-16（B，低-中）`sessionStore` 只增不减
- 证据：`ChatPage.svelte` 中 `sessionStore[key]` 的清除只有三处：`:508`（key 迁移）、`:2631`（`__new__`）、`:2774`（会话被删除）。无 LRU / 上限。
- 影响：一个 tab 打开很多/很长的会话时，消息数组、file-journal 渲染缓存常驻。未实测（不夸大）。
- 建议：若要处理需先明确产品语义（"最近 N 个会话"）；否则保留现状并记录为已知特性（Q9）。

### FE-17（B，低）全局 MutationObserver 在流式渲染期做子树扫描
- 位置：`src/lib/jsonPreviewAutoFit.js:76-86`（回调）+ `:87`（`observe(document.body, { childList: true, subtree: true })`）：对每个新增元素执行 `node.matches?.(PREVIEW_SELECTOR) || node.querySelector?.(PREVIEW_SELECTOR)`；命中即 `schedule()` → `fitAll(document)`（`:55-58` 全表扫描 + `fitPreview` canvas 量宽二分 `:25-54`）。
- 证据：代码本身；有 rAF 去抖（`:65-72`）、幂等锁（`:61-62`）、ResizeObserver 不可用时回退 `window.resize`（`:89-93`），实现是克制的。风险点是 `querySelector` 代价随流式追加的子树规模增长，且 `fitAll` 作用域是整个 document 而非变更子树（`schedule(root)` 的 `root` 在已排程时被忽略 —— 小瑕疵）。
- 建议（P2）：把 `fitAll` 限定到 mutation 的 target 子树；**未测量前不作为缺陷**（Q9 相关）。

### FE-18（B，低）CDN 依赖版本策略不一致 + 无 SRI + 内网降级面
- 位置：`lib/math.js:20-21`（KaTeX `@latest`）、`components/chat/DocumentPreview.svelte:20-22`（`pdfjs-dist@latest`、`jszip@latest`、`docx-preview@latest`）、`lib/mermaid.js:17`（`mermaid@11`，钉主版本）。
- 证据：URL 常量即事实。三处都有"加载失败 → 保留原文 / 显示错误"的降级（`mermaid.js` 头注释、`math.js`、`DocumentPreview`），所以离线/内网不会白屏，但渲染能力取决于公网可达。
- 影响：`@latest` 意味着不可复现的第三方代码进入与聊天内容同一页面（与 FE-05 的注入面叠加）；与"release.tar.gz 离线发行"目标不一致。
- 建议：至少把 `@latest` 钉成具体版本（纯字符串改动，零依赖变更）；是否本地打包属**需用户决定**（Q8，与 FE-14 的包体目标冲突）。

### FE-19（B，中）5 条 hash 路由与 SetupPage 标签页双份入口（可疑死分支）
- 证据（三条独立）：
  1. `App.svelte:23-32` 注册 `#/models`、`#/tools`、`#/prompts`、`#/agents`、`#/env`；但全仓 `grep "navigate('#/"` 与 `grep 'href="#/'` 的**生产命中只指向 `#/chat` 与 `#/setup?tab=…`**（`ChatPage:667,2979,2983,2993,3065,3197`；`Sidebar:832,887,1374,1478,1697,1750`），没有任何一处指向这 5 条路由。
  2. 同一批页面**也**由 `SetupPage.svelte:7-11,390-411` 作为标签页渲染（`ModelsPage`/`ToolsPage`/`PromptsPage`/`AgentsPage`/`EnvPage`）。
  3. i18n 里 `nav_models`、`nav_tools`、`nav_prompts`、`nav_agents`、`modelsPageTitle`、`toolsPageTitle`、`promptsPageTitle`、`agentsPageTitle`、`envPageTitle`、`sessionPanelTitle`、`recentSessions` 等 **46 个键在生产代码中零引用**（S6，已排除动态 `t(var)` 的 22 个）—— 与"独立页面曾是导航目标"的历史一致。
- 判定：**不能直接判死**：hash 可由用户手输/书签到达，且 `App.svelte:14` 的 `isChatActive` 判断依赖这份路由列表。删除属产品决策（**Q1**）。

### FE-20（C，低）其余需人工确认项
- 46 个疑似死 i18n 键（S6 清单，含 `clearChat`、`forceRevoke`、`thinkingProcess`、`copyPath`、`moveFiles`、`copyFiles`、`select`、`deselect`、`templatePreview`、`applyToSystem` 等）：脚本只匹配字面量 `t('…')`，**动态 `t(var)` 与模板字符串会漏**，故列为候选不判死。
- `ChatPage.svelte:117-120` 旧草稿键 `chat_input_draft` 的一次性迁移代码：是否还需要取决于用户机器上的旧 localStorage，**不建议删**。
- `MessageList:431` + `:608`：**本轮已确认是"样式没生效"而不是"死样式"**（DOM 里确有该 class：`AppLogo.svelte:16` 用 `class: className` 接、`:83` 落地；但 MessageList 的 scoped 规则被编译器剔离）。改成真生效（`:global()` / 样式下移）会**改变空状态 logo 外观** → 属 Q5' 决策，见 FE-09 末段 B 档。
- `sessionStore`/`jsonPreviewAutoFit` 的内存与耗时（FE-16/17）：未测量。

---

## 5. 死代码：确证删除候选 / 必须保留 / 需人工确认

判定方法见 §2 S1–S3，**未采用"文本零命中即死"**：已排除模板引用、`{#if}` 路由注册、动态 `import()`、`$lib` 别名、对象解构、`$derived` 分派别名（`wsApi` / `sessionsApi` / `modelsApi` / `remoteSessions`）、测试桩与测试钩子。

### 5-A 确证可删（全仓零引用，含测试 / 动态 / 框架入口）
| 位置 | 规模 | 证据 | 备注 |
|---|---|---|---|
| `src/components/chat/FileUpload.svelte` | **152** 行（本轮 `wc -l` 与 `splitlines()` 一致；原报告写 153，差 1 行） | 本轮逐文件计数（脚本 `/cc/tmp/frontend-audit/r2/deadcheck.py`，覆盖含 73 个测试文件在内的全部 `web/src`）：**0 处 import、0 处组件使用**；全仓唯一命中是 `lib/i18n.svelte.js:333` 与 `:1192` 两行**注释**（`// FileUpload` 分组标题） | 自 `56f7d98 Initial commit` 起就无人引用 |
| `src/components/chat/AudioRecorder.svelte` | **151** 行（原报告写 152，差 1 行） | 同上计数：**0 处引用**（连注释都没有，比 FileUpload 更干净）。对照：同目录的 `AudioPlayer.svelte` 是在用的，勿混淆 | 与 FileUpload 互为 13 行重复（D6）；实际录音走 `VoiceInput.svelte` + `lib/asr-client.js` |
| `api.js:484 pauseInferStream()` | 3 行 | 本轮：全仓**只有定义行本身**命中；`ChatPage.svelte:1646` 实测是 `abortInferStream(sessionId, 'pause').then(...)`（同文件还有 `:1626 'stop'`、`:1632 'force'`、`:1695 'end'`） | 内容就是 `abortInferStream(id,'pause')` 的包装；删了行为不变，但会丢掉"软暂停"这个语义入口 → 可选清理，不是必须 |
| `api.js:191 tools.batchDelete()` | 1 行 | 本轮：全仓 `grep batchDelete` **只有这一行**（无调用点、无测试、无 mock）；后端 `DELETE /v1/tools/batch` **存在**（`runtime/handler_base.py:316`，本轮实测该行） | 只删前端 wrapper，**不动后端 endpoint** |
| `api.js:1926 agents.get()` | 1 行 | 本轮：`agents` 对象在 `api.js:1924-1930`；`list/create/update/delete` 都有调用点（`ChatPage:84` 的 `agentsApi.list`、`AgentForm:138/139`、`AgentsPage:51`），**只有 `get` 全仓 0 调用**；后端 `GET /v1/agents/{id}` 存在（`handler_base.py:232`，本轮实测该行） | 同上：端点在、前端 wrapper 没接 |
| `api.js:2000 workspace.tree()` + `remote-execution.svelte.js:251 remoteWorkspace.tree()` | 2 行 | 0 引用，且**后端无该路由**（FE-15）。本轮补防误判：测试里 32 处 `api.sessions.tree` 命中的是 `api.js:553` 的**另一个** `tree`，不能当作 `workspace.tree` 有测试 | 双重死 |
| `remote-execution.svelte.js:152 isRemoteSession()`、`:366 destroyRemoteTerminal()` | ~10 行 | 0 引用（本轮：排除定义文件后 grep 为空） | `destroyRemoteTerminal` 是 `DELETE /v1/terminals/{sid}` 的远端版本；本地那侧由 `ChatPage:815` 原生 fetch 做 —— 与 FE-07 相关，**可能应统一而非删除**（见 §10-Q1） |
| `session-facts.js:39 isDoneUnread()`、`:212 projectRows()` | ~10 行 | 本轮逐符号计数：两者**各只有定义行**命中（含测试 0 处）；兄弟 `isTerminalStatus:44` / `projectRow:198` 有引用 → 不是命名误判 | 纯函数 wrapper。注意 `isTerminalStatus` 在 `session-status-snapshot.js:15` 另有同名定义，"零引用"结论必须带文件上下文 |
| FE-09 表内 12 条 `css_unused_selector` | ~40 行 | 编译器告警（V1/V2 双现）+ 本轮离线复现（正好 12 条、行号一致）+ 产物核对（被 warn 的规则不进 CSS） | **不能整体当"死代码"删**：本轮分 A/B/C 三档 —— A 档 6 条确定可删、B 档 4 条属"样式本来没生效"要用户定取舍、C 档 2 条 `:has()` 待定；另有"选择器列表半条告警"护栏。见 FE-09 末段 |
| `src/env.d.ts:4` `__BUILD_TIME__` | 1 行 | FE-11 | 过期类型声明 |

**合计**：组件 **303** 行（152+151）+ 导出/方法 ≈10 处 + CSS 12 条（其中只有 A 档 6 条属"确证可删"）+ 类型声明 1 行。

### 5-B 仅测试引用 / 只在文件内部使用 —— **必须保留，不得按"零生产引用"删除**
- 测试探针组件：`src/__fold_probe__/StreamHarness.svelte`（`MessageList.historyFoldStream.test.js` 使用）、`src/__paused_probe__/Harness.svelte`（`lib/paused-reactivity.test.js` 使用）。
- 测试钩子导出（本轮逐个给定位与**测试引用数**）：`api.js:840 __reconcileSessionFramesForTests`（测试 9 处：`api.pageVisibility.test.js:19/135/208/233`、`api.test.js:6/197` 等）、`api.js:845 __reconcileSessionEventsForTests`（2 处：`api.test.js:7/647`）、`api.js:1763 __resetSessionEventsHubForTests`（5 处）、`api.js:1775 __resetSessionFramesHubForTests`（13 处）、`terminals-mux.js:231 __resetTerminalHubsForTests`（2 处：`terminals-mux.test.js:10/63`）。**这 5 个是测试接缝，删了测试直接红，不属于死代码。**
- `api.js:749 setStreamReconcileHook` **生产在用**（本轮明确，避免被归入"零引用"）：`ChatPage.svelte:4` import、`:2886 setStreamReconcileHook(rearmMissingStreamWatches)` 注册、`:2958 setStreamReconcileHook(null)` 摘除。
- **用户未提交改动新引入**的接缝：`highlight.js highlightJsonMatches / highlightPythonMatches`、`preview-progress.js` 全部导出。
- 仅内部使用、外部零引用的 export（**不是死代码，只是导出面偏宽**）：`asr-client.js` 的 `ASR_TARGET_RATE / ASR_FRAME_MS / ASR_FRAME_SAMPLES / ASR_CLIENT_SEQ_MAX / ASR_SEQ_WRAP / ASR_CHUNK_MIN / ASR_CHUNK_MAX / ASR_ERROR_MESSAGES / normalizeSamplingRate / buildAsrFrame / encodeAsrChunk`、`session-mount.js` 的 `LOCAL_ENVIRONMENT_KEY / WORKSPACE_KEY_SEP / normalizeWorkspaceRel / normalizeWorkspaceKey / workspaceMatchKind / workspaceKey / isLocalSessionMount / resolveMountForPath`、`stream-batcher.js defaultToolUseId`、`compression-status.js COMPRESSION_STATUS`、`message-history-fold.js HISTORY_FOLD_HEAD_TURNS / HISTORY_FOLD_TAIL_TURNS`、`markdown.js createSharedRenderer`。
- 别名分派导致的"伪死"（已排除，**勿删**）：`workspace.*` / `remoteWorkspace.*` 全部方法（经 `wsApi`）、`sessions.meta / markRead / fileJournals / fileJournalDiff`（经 `sessionsApi` / `remoteSessions`）、`models.list / tools.list / promptTemplates.list`（经 `catalog-state` 的 `xxxApi` 别名）、`sessions.tree`（经 `Sidebar:667`）。
- 框架/契约必须保留：`vite.config.js:86-96` 的 svelte 客户端解析 alias；`api.js:35` 的 login 特判；`vite.config.js:28-33` 的 `writeBundle`（注释解释了为何不用 `closeBundle`）；`App.svelte:18-20` 的 ChatPage 常驻挂载。

### 5-C 需人工确认（见 FE-19 / FE-20 / Q1）
5 条 hash 路由分支及其页面组件、46 个疑似死 i18n 键、`api.js:1796 auth.login()`（**先按 FE-07 改成被 `auth-state` 调用，而不是删**）。

---

## 6. 重复代码（具体区段 + 同/异 + 去重 vs 拆分判断）

| ID | 区段 | 相同 | 不同 | 判断 |
|---|---|---|---|---|
| **D1** | 管理页通用控件样式（`.btn-sm/.btn-secondary/.btn-danger/.error-msg/.page-content`）。逐字节相同最大区：`agents/AgentsPage.svelte:129-145` ↔ `prompts/PromptsPage.svelte:118-134`（17 行）、`AgentsPage:134-145` ↔ `models/ModelsPage.svelte:135-146`（12 行）。另两页是**同一组规则但写法更紧凑**：`ModelsPage:134`、`tools/ToolsPage.svelte:255` 写成单行；`env/EnvPage.svelte:323/334/419` 顺序也不同 | 规则集相同（同 5 个类名、同样 `var(--…)`） | 排版/顺序；**只有各自 `.xxx-list/.xxx-card` 是真差异** | **局部去重**：5 条通用类移入 `src/app.css`（148 行，已有 token 体系），删各 `<style>` 副本；同名类全局化后仍生效，无需改模板 |
| **D2** | `.page-content::-webkit-scrollbar*` 五段块：`AgentsPage:161-178` ↔ `EnvPage:486-503`（18 行逐字节）、↔ `ToolsPage:294-311`（18 行）、`PromptsPage:154-171` ↔ `ToolsPage:293-310`、`AgentsPage:161-177` ↔ `setup/AuthSettingsPage.svelte:1330-1346`（17 行）；`SetupPage`、`Sidebar` 另有同款 | 17–18 行逐字节 | 无 | **局部去重**（与 D1 同批）；全仓最大的一块零风险 CSS 复制 |
| **D3** | `ChatPage.svelte` revoke 家族：`confirmRevoke:2332-2354`、`keepFilesRevoke:2356-2374`、`confirmForceRevoke:2380-2398`、`keepFilesAndRevoke:2400-2418`（+ `cancelRevoke:2376`、`cancelForceRevoke:2420`，成功共用 `applyRevokeSuccess:2221`，文案共用 `formatRevokeConflictMessage:2238` / `formatRevokeWorkspaceMismatch:2316`） | 每段 15 行近乎逐字（同文件扫描最长 15 行区） | 只差一个选项：`{}` / `{keepFiles:true}` / `{forced:true}` / `{keepFiles:true}`；JournalConflict 分支只在第一段 | **局部去重**：抽 `runRevoke({forced, keepFiles})`，保留冲突分支差异。约 −45 行，同时消除"改一处漏三处"的风险 |
| **D4** | SSE/流读取循环 × 5：`api.js:291-420`(inferStream)、`api.js:1314-1355`(frames pump)、`api.js:1654-1695`(events pump)、`api.js:103-113`(download progress)、`chat/WorkspaceFileManager.svelte:1112-1129`(预览下载) | 同一形状：`getReader()` + `TextDecoder` + `buffer.split('\n')` + `pop()` 留残行 + `event:/data:` 解析 + `catch` 吞非法 JSON | inferStream 额外处理 `id:`、`init`、handoff 与残行重放（`deferredLines`）；frames 处理 `event:`+`data:`；events 只有 `data:`；两处下载只要字节数 | **结构拆分**（非文本去重）：抽 `readLines(res, onLine)` 与 `readBodyWithProgress(res, onProgress)`，handoff 语义留调用侧。**依赖**：`api.test.js` / `api.frameCursor.test.js` / `api.pageVisibility.test.js` 共 96 例覆盖 hub 行为，改动需成对跑 |
| **D5** | CDN 加载器 × 3：`lib/math.js:152-173`、`lib/mermaid.js:76-96`、`chat/DocumentPreview.svelte:38-63` | 都是"单例 Promise + `createElement('script')` + `onload/onerror` + 失败置 null 允许重试" | DocumentPreview 另有 CSS/`import()` 两种形态与 `link.rel='stylesheet'`（`math.js:143-149`） | **局部去重**：抽 `lib/cdn-loader.js`（`loadScriptOnce` / `loadStylesheetOnce`），顺带落 FE-18 的钉版本 |
| **D6** | `chat/AudioRecorder.svelte:104-116` ↔ `chat/FileUpload.svelte:102-114`（13 行） | 相同 | 二者都是零引用死组件（§5-A） | **不要先合并再删**：整体删除即可（−305 行） |
| **D7** | 小按钮样式：`chat/CopyButton.svelte:16-27`（`.copy-btn`）↔ `chat/MessageBubble.svelte:601-612`（`.toggle-btn`，12 行逐字节）、`:627-637`（`.retry-btn`）、`:652-662`（`.fork-btn`）各 11 行；`CopyButton:18-27` ↔ `chat/MessageList.svelte:711-720`、`:731-740` 各 10 行 | 同组 11 条声明（`padding/font-size/color/background/border/border-radius/cursor/letter-spacing/line-height/white-space/transition`）逐字节 | 类名不同；`MessageList` 那两处多 `font-family: inherit`、`font-weight: 400`（**超集**，非逐字节全同）；`lib/markdown.css:34-70` 还有第三份 `.copy-btn`（服务 `{@html}` 内代码块按钮，scoped 到不了那里，**属刻意保留**） | **局部去重**：共享 class（如 `app.css` 的 `.chip-btn`）或 CSS 变量组；`markdown.css` 那份不能一起删 |
| **D8** | 选择器弹层骨架：`chat/AgentSelector.svelte:215-225` ↔ `chat/ToolSelector.svelte:145-155`、↔ `ChatPage.svelte:3344-3353`；`agents/AgentForm.svelte:186-195` ↔ `chat/ModelSelector.svelte:61-70` | 10–11 行（弹层/分组渲染骨架） | 数据源与 i18n 文案 | **拆分候选**（P2）：共用 `SelectorPopover`；先补两组件行为测试（目前二者均无测试） |
| **D9** | 树/目录加载 12 处近似：`WorkspaceFileManager.svelte:461/496/510/540/616/640/654/698/720/733/838/901` 全是 `awaitTreeOp(gen, wsApi.children(path))` + 各自 `catch` / `insertChildren` | 结构一致（非逐字，所以文本扫描只抓到 7 行小段） | 每处对 `GEN_CHANGED`、是否 `[...treeNodes]` 触发更新、失败文案不同 | **拆分候选**（P2）：`ensureChildrenLoaded(path)` 一处收敛；风险高于收益，排在 P2 |
| **D10** | 测试脚手架：`lib/api.test.js:102-122` ↔ `lib/api.pageVisibility.test.js:40-60`（21 行 fetch/reader 桩）、`lib/api.frameCursor.test.js:22-34` ↔ `api.pageVisibility.test.js:25-37`（13 行）、`Sidebar.labelMenu.test.js:88-99` ↔ `Sidebar.workspaceMenu.test.js:211-222`（12 行）、`Sidebar.clientToolStatus/crossCategoryFacts/workspaceMount.test.js` 两两 8–10 行 | 高度一致 | 断言目标不同 | **局部去重**（P2）：抽 `test/helpers/*.js`。这是**测试代码**，去重会削弱"每个文件自解释"，属用户偏好（Q8'） |
| **D11** | **业务函数逐字节重复**：`formatOutputSpeed()` —— `chat/MessageBubble.svelte:83-92` ↔ `chat/MessageList.svelte:286-295`（含上方中文注释共 9 行完全相同；两处均 HEAD 既有） | 函数体逐字节（token 数 / 起止时间 / `N/A` 兜底一致） | 调用侧传入的 token 与时间字段来源不同（单条消息 vs 末次 assistant 推理） | **局部去重 + 补测**（本轮最划算的一处）：提到 lib（`session-facts.js` 或新建 `lib/message-metrics.js`）+ 补 4 例单测（非法时间、`tokens=null`、`end<=start`、正常 tok/s）。**当前两处都没有任何测试覆盖该函数** |
| **D12** | 其余中等 CSS/表单片段：`ChatPage.svelte:3540-3551` ↔ `WorkspaceFileManager.svelte:2935-2946`（12 行）、`chat/CompressionMarker.svelte:125-135` ↔ `chat/ToolCallCard.svelte:314-324`（11 行）、`models/ModelForm.svelte:144-153` ↔ `tools/ToolForm.svelte:203-212`（10 行）与 `ModelForm:400-408` ↔ `ToolForm:315-323`（9 行）、`agents/AgentForm.svelte:254-262` ↔ `prompts/PromptForm.svelte:104-112`（9 行） | 表单字段/标签/错误样式与少量校验片段 | 字段集合与文案 | CSS 部分随 D1/D2 并入 `app.css`；**四表单逻辑不建议现在去重**（真实差异在字段集与校验规则） |

---

## 7. TODO / FIXME / HACK / 占位与注释-实现漂移

- **`TODO|FIXME|HACK|XXX`（大小写不敏感）在生产代码中 0 命中**（`grep -rn` 全 `web/src`，含注释）。第三方/生成产物无此类标记，因为 `node_modules`/`dist` 已排除。
- **无 `debugger`**；无 `if (false)` / `&& false` 之类死分支常量。
- `console.*` 共 30+ 处，**全部在错误/诊断路径**（如 `ChatPage:283/352` 的 `[session-stream-ui]` 流诊断、`WorkspaceFileManager:463/851/905/1718/1943` 的加载/重命名失败）→ 不是调试残留，无需清理。
- 注释声称"必须走同一管道"但实现漂移：**`markdown.js:1-12` 的头注释 vs `PlaceholderInputs.svelte`**（FE-03）—— 这是本轮唯一一条"注释与实现矛盾"的确证项。
- 注释/声明与事实漂移：`src/env.d.ts:4`（`__BUILD_TIME__` 已不存在，FE-11）；`.gitignore:43-45` 的 lockfile 理由依赖一个未使用依赖（FE-10）。
- `t()` 缺键兜底写法与 `t()` 语义矛盾（`FileDiffViewer:154`，FE-06 第 3 点）。

---

## 8. 超大组件、状态归属与生命周期

| 文件 | 结构（实测行段） | `$state`/`$derived`/函数数 | 观察 |
|---|---|---|---|
| `Sidebar.svelte`（3,966） | script `1-2425`，模板 `2428-3205`，**`<style>` `3206-3966`（560 行 CSS）** | 78 / 6 / 122 | 承载：会话列表分页、类目树、标签菜单、工作区别名与挂载、终端层菜单、3 组 dialog、草稿与标题回写。三组 `role="menu"`（`:2432/2454/2475`）与四组 dialog（`:2494/2521/2935/2969`）结构同构 → `ContextMenu` / `ModalDialog` 拆分候选（顺带解决 FE-09 里 Sidebar 独占的 17 条 a11y 告警）。测试最厚（11 个挂载测试），说明它是**行为最密**的组件 |
| `WorkspaceFileManager.svelte`（3,998） | script `1-2432`，模板 `2433-2932`，`<style>` `2933-3997` | 41 / 3 / 120 | 一个组件里 6 件事：目录树懒加载、分页列表、搜索/过滤、多选+拖放+分块上传（含自愈 `healMissingChunks:2121-2144`、`recoverCompletedUpload:2157-2174`）、文本/图片/PDF/DOCX/MD 预览、长按与右键菜单。预览子系统（`:1049-1466`）与上传子系统（`:1990-2174`）**是最自然的切分线**（用户已在上传侧抽出 `workspace-upload.js`、`preview-progress.js`，方向一致） |
| `ChatPage.svelte`（3,697） | script `1-2968`，模板 `2971-3271`，`<style>` `3272-3696` | 50 / 21 / 96 | 最长函数 **`onStreamMsg:1733-2093`（361 行）**；`_doSend:1380-1615`；`loadFileJournals:2462-2629`；`startNewSession:2630-2796`；`onMount:2881-2955` 内联 73 行事件通道处理（`init`/`message`/`compression`）。生命周期**正确**：`onDestroy:2956-2967` 解绑 pagehide、清 reconcile hook、flush 草稿、逐个退订 `sessionStreamSubscriptions` |
| `AuthSettingsPage.svelte`（1,766） | script `1-761`，模板 `762-1118`，`<style>` `1119-1766`（**648 行 CSS**） | 41 / 16 / 42 | 含 `op=hello` 原生 fetch（FE-07）与远端环境槽位对比逻辑，可下沉 |

**状态归属判断**：跨组件状态基本已外置到 10 个 `*.svelte.js`，组件内 `$state` 多为纯 UI 态；主要问题不是"状态错放"，而是**同一组件内并列多个互不相干的子系统**。唯一发现的跨组件状态耦合是 `ChatPage` 用 legacy `writable` + `setContext('appLogoStore')` 把 logo 配置广播给 `MessageList`/`AppLogo`（FE-02 的根源），与仓库整体 runes 风格不一致。

**流消费与竞态（正面证据，避免误报）**：
- 帧通道有 generation 校验（`api.js:1310,1332,1358`）、游标重放（`lastSeq/receivedSeq/highestSeen`，`:1399-1420`）、修复预算与降级回调（`:1019-1057`），组件侧 `reconcileStatusSnapshot` 对齐快照（`ChatPage:2883` + `lib/session-status-snapshot.js`）—— 这一层设计**扎实，不建议重构**。
- 定时器总量基本平衡：非测试代码 `setInterval/setTimeout` 44 次 vs `clear*` 39 次；差值集中在 `WorkspaceFileManager:1675/1677`（未保存 handle，FE-08）与 `api.js` reconciler（有 `framesStopReconciler:695-699`，随 entries 归零停止）。
- `lib/terminals-mux.js` 单 WS：拆 Hub 时显式把 `onclose/onmessage/onerror` 置 null 再 `close()`（`:154-157`）；`Terminal.svelte:260` `term.dispose()`、`:251` ResizeObserver 清理、`:89` `chan?.close()` —— 已核验，**无泄漏证据**。
- `ChatPage` 的 `pagehide` 草稿 flush 与 `onDestroy` flush（`:2957/:2962`）配对正确。

---

## 9. 测试 / 类型 / 静态检查 / build / CI 覆盖与缺口

| 维度 | 实测事实 | 缺口 |
|---|---|---|
| 单测 | `npm test` = `vitest run`；V1 实跑 **950 例全绿**；73 文件 | 无覆盖率（缺 coverage 依赖，本轮不装）；无 watch 脚本；**无 CI 门禁**（FE-13） |
| 组件测试 | 23 个文件真挂载组件（jsdom）；`Sidebar` 11 个、`ChatPage` 2 个（只覆盖终端开关/恢复） | **44 个生产文件没有任何测试引用**（S10），其中最大的：`AuthSettingsPage` 1,766 / `SetupPage` 602 / `FileDiffViewer` 559 / `EnvPage` 504 / `ModelForm` 473 / `ToolCallCard` 446 / `ToolForm` 356 / `Terminal` 334 / `AgentSelector` 312 / `ToolsPage` 312 / `DocumentPreview` 304 / `AgentForm` 289 / `IconDisplay` 190 / `JsonEditor` 154 / `AuthDialog` 151；`PlaceholderInputs`（FE-03 高风险）**无测试** |
| 源文本守卫 | **11 个测试文件用 `readFileSync` 断言 .svelte/.js 源码包含某些片段**（`ChatPage.streamResync`、`DownloadProgress`、`MessageBubble.mobileFullscreen`、`MessageList.historyFold`、`WorkspaceFileManager.jsonFoldPreview`、`WorkspaceFileManager.previewProgress`、`api-wiring`、`label-session-contract`、`mermaid`、`preview-progress`、`session-flags`） | 这类守卫能防"代码被改回去"，但**不执行行为**。三大组件（ChatPage/Sidebar/WorkspaceFileManager）的行为回归目前主要靠 lib 抽取模块 + 这类守卫 |
| 类型 | `src/env.d.ts` 是唯一 `.d.ts`；**无 `tsconfig.json`**；`scripts` 无 `check` | `tsc` 跑不起来；`typescript` 依赖实际未被使用（FE-10）；`env.d.ts` 内容已过期（FE-11） |
| Lint / 格式 | **无 ESLint / Prettier / Biome 配置文件，devDependencies 里也没有** | 唯一"静态检查"是 `vite-plugin-svelte` 编译告警（**70 条未清零**，FE-09）。建议：先把告警清零 + 把 i18n 键位差集写成测试（零新依赖），再决定是否引入 linter（Q7） |
| build | `vite build` exit 0（V2，独立 outDir），258 modules | 无产物校验脚本；主 chunk >500 kB 警告（FE-14）；`buildVersionPlugin` 用 `writeBundle` 是**有意为之**（注释解释），保留 |
| CI | `installer-check.yml`、`release.yml` 都跑 `npm ci && npm run build`；`release.yml` 有 `fail_on_unmatched_files: true`（好） | **不跑 `npm test`**、不跑 lint、不校验 chunk 体积；后端也不在 CI 跑 pytest（同一缺口，见 P1_STATUS §4） |
| 前后端契约 | S9：前端 91 个 `/v1/*` 字面量 vs 后端 89 条路由正则 → 3 条不匹配（2 条可解释，1 条真缺） | 漂移双向存在：前端调不存在的路由（`workspace/tree`，FE-15）、后端存在而前端 wrapper 无人用（`tools/batch`、`GET /v1/agents/{id}`）。建议把"前端 `/v1/*` 路径集合 ⊆ 后端路由表"写成一条测试（后端已有 `tests/test_route_table_guard.py` 的同类守卫习惯，可对称补前端侧）——属**需用户确认**（Q6'） |

---

## 10. 建议实施顺序（**本轮全部未实施**）

### P0 低风险清理（互不依赖，一批做完；零行为变化或仅收敛噪声）
**门槛（本轮按验收要求明确）**：1、2、5、6 以及 3 里的 **A 档 CSS + `env.d.ts:4`** —— **不需要回答 §11 任何问题**就能做；只有 4 里的"删 `||` 兜底"要 Q3、3 里的 B/C 档 CSS 要 Q5'。**不存在"必须先答完 Q1–Q10"这种前置条件。**
1. 删 §5-A 死组件 `FileUpload.svelte`、`AudioRecorder.svelte`（**−303 行**，本轮实测 152 + 151；原写 −305 是行数差 1）；同时删 `i18n.svelte.js:333/1192` 两处悬空注释分组标题。
2. 删 §5-A 零引用导出/方法：`pauseInferStream`（`api.js:484`）、`tools.batchDelete`（`:191`）、`agents.get`（`:1926`）、`workspace.tree`（`:2000`）、`remoteWorkspace.tree`（`remote-execution.svelte.js:251`）、`isDoneUnread`（`session-facts.js:39`）、`projectRows`（`:212`）——定位与计数见 §5-A。⚠ 不动 §5-B 的 5 个 `__*ForTests` 接缝与 `setStreamReconcileHook`。（**`isRemoteSession`/`destroyRemoteTerminal` 与 `auth.login` 不在 P0**：前两者属 Q1 待决，后者走 P1-13）
3. CSS 只删 **A 档 6 条**告警指向的 selector（**只删列表项、不删整条规则**，见 FE-09"护栏"）；B 档 4 条 + C 档 2 条按 Q5' 决定"删样式"还是"改成真生效"（`:global()` / 样式下移到子组件）——不答 Q5' 就只动 A 档。另删 `env.d.ts:4`。
4. 补 i18n：3 个缺键（`send`/`splitView`/`unifiedView`）+ en 的 11 个 `toolTest*`；删掉被 `t()` 语义抵消的 `||` 兜底（`FileDiffViewer:154`）。
5. 把 `math.js:20-21`、`DocumentPreview:20-22` 的 `@latest` 钉成具体版本（纯字符串）。
6. 删 `api.js:2000` / `remote-execution:251` 的 `tree`（FE-15，顺带修契约）。

依赖：无。验证：`npx vitest run` 仍须 **950 例全绿** + `npx vite build` exit 0 + 编译告警条数不升。

### P1 局部去重与缺陷修复（按风险从小到大）
7. **D11** `formatOutputSpeed` 提到 lib + 补 4 例单测（最小最安全的一步，顺手补上零覆盖函数）。
8. **FE-01 + FE-08** 同一文件同一子系统一批做：`longPressInfo/longPressActive` 改 `$state`、加 `onDestroy`（abort + revoke + 保存并 clear 两个 timer）；顺带清 `WorkspaceFileManager` 的 a11y 告警。需新增 1–2 个挂载测试（长按、卸载后不泄漏）。
9. **FE-02** `MessageList` 补 unsubscribe（或把 logo 配置外置到 `*.svelte.js`）。
10. **FE-04 → FE-05 → FE-03** markdown 注入面三连（顺序不可颠倒：先修误伤并补反例，再补强黑名单，最后把 `PlaceholderInputs` 接回管道）。
11. **FE-09** 编译告警清零：`ChatPage:3164` `bind:this`、`IconDisplay:140/141` `on:load/on:error` → `onload/onerror`；`ToolCallTestPage:12` 确认语义后修或注释豁免；表单类 `state_referenced_locally` 加注释或 `{#key}`。
12. **D3** revoke 四函数收敛为 `runRevoke({forced, keepFiles})`；**D1/D2/D7/D12** CSS 去重（→ `app.css`）；**D5** CDN loader 三合一。
13. **FE-07** 原生 fetch 收口到 `apiFetch`（含 `auth-state` → `auth.login()`，使 §5 的 `auth.login` 从"零引用"变为"在用"）。
14. **FE-13** 给 `installer-check.yml` 加一步 `npm test`（或独立 job）。**建议先做这一步**，之后所有 P1 改动都有门禁。
    依赖：14 独立；10 依赖 Q2 的回答；12 的 CSS 去重依赖逐页目视回归。

### P2 结构重构（依赖 P1 先完成，且需逐项批准）
15. **D4** SSE reader 抽象（`api.js` 3 处 + 下载 2 处）。**前置**：`api.test.js`/`api.frameCursor`/`api.pageVisibility`（96 例）全绿；先补 `inferStream` 的 handoff/回退路径测试（现仅间接覆盖）。
16. `WorkspaceFileManager` 拆"预览"与"上传"两个子组件/模块（§8 的切分线）；`Sidebar` 拆 `ContextMenu`/`ModalDialog`（顺带解决其 17 条 a11y 告警与 13 行内部重复 `:944-956` ↔ `:975-987`）；`ChatPage.onStreamMsg`（361 行）与 `onMount` 内联事件处理下沉到 lib（`session-status-snapshot.js` 已承担一部分）。
17. **FE-14** 主 chunk：管理页与 en 字典动态 import。**硬前置**：不得破坏 `App.svelte:18-20` "ChatPage 常驻挂载"的流式连续性不变量（Q7）。
    → **R5 已撤销**（§18）：没有浏览器加载证据，管理页与 en 字典退回静态 import，产物恢复 3 个 JS/CSS 资产。要重做，前提是先给浏览器侧网络/耗时 A/B，而不是 gzip 字节数。
18. **FE-16/FE-17** 内存与观察器：先测量，再决定加淘汰策略 / 缩小扫描范围。
19. **D8/D9** 选择器与树加载收敛（风险高于收益，放最后）。

---

## 11. 需要用户决定的事项

**用法**：下表每一行只 gate 自己那一条改动。**没回答的问题，对应改动放着不动即可**，不构成 §10 低风险项的前置条件。

| # | 事项 | 为什么需要用户决定 |
|---|---|---|
| **Q1** | 5 条 hash 路由（`#/models`…`#/env`）与 `SetupPage` 标签页**双份入口**（FE-19），以及 `remote-execution.js` 的 `isRemoteSession`/`destroyRemoteTerminal` 是删还是与本地那侧统一（FE-07） | 删除会失去"手输 URL/书签"能力；保留则两套入口并存。属产品决策 |
| **Q2** | 是否允许引入 sanitizer 依赖（DOMPurify 类）替代手写 `sanitizeHtml`，还是坚持零依赖 + 手写白名单 | 涉及新增依赖与包体；本轮**未装任何依赖** |
| **Q3** | `t()` 缺键语义：返回键名（现状，会让 `t(x) \|\| '兜底'` 全部失效）还是返回空串 | 决定 FE-06 修法与是否需要清理全仓 `\|\|` 写法 |
| **Q4** | 依赖变更：`pnpm`/`typescript`/`vite-plugin-svelte-monorepo` 删除 or 移 `devDependencies` + 加 `check` 脚本（会改 `package.json`/`package-lock.json`） | 用户要求不动依赖锁，故须显式批准 |
| **Q5** | favicon：新增 `web/public/favicon.svg` 还是把回退改成 `/logo.svg`（FE-12） | 新增静态资产 vs 改代码 |
| **Q5'** | `MessageList:608` `.empty-custom-logo`：删样式还是修命中方式（FE-09 末段） | 两种修法行为不同（后者会改变空状态 logo 外观） |
| **Q6** | CI 是否加前端测试步骤（FE-13）；以及是否加"前端 `/v1/*` 路径 ⊆ 后端路由表"的契约守卫测试 | 属 CI/测试基建变更 |
| **Q7** | 是否引入 ESLint（仓库现在完全没有 linter/配置）；主 chunk 懒加载边界到哪一层 | linter 会一次性产生大量 diff；懒加载与 ChatPage 常驻挂载不变量冲突 |
| **Q8** | 是否把 CDN 库（KaTeX/mermaid/pdfjs/docx-preview）本地打包换离线可用与可复现版本 | 与 FE-14 的包体目标冲突 |
| **Q9** | `sessionStore` 是否需要 LRU 上限、`jsonPreviewAutoFit` 是否要缩小扫描范围 | 涉及"切回旧会话要不要立刻重画"的产品语义；且未测量 |
| **Q10** | **只记观察**（本轮 2026-12-06 重测一致）：`docs/codebase-audit-2026-12.md` 不在当前工作树；`git log --all -- <该路径>` 在该路径上无历史；`/cc/tmp/p1-final/P1_STATUS.md:82/91` 仍引用它（§0「更正记录」1/2、§7 N10）。**本审计不推断是谁删的、也不推断是否本次审计造成** | 若要继续用这份报告，需用户从别处取回或同意重新生成；本审计未创建、未覆盖、未删除任何后端文件 |

---

## 12. 未验证事项与审计产物

### 12.0 明确未验证（不作结论）
- 覆盖率数字（未跑 `--coverage`，缺依赖）。
- 长按修复后的真实移动端行为、`longPress` 竞态（无真机/触摸仿真）。
- `WorkspaceFileManager` 卸载泄漏、`sessionStore` 内存增长、MutationObserver 在长会话流式渲染的实际耗时（**未做任何性能测量**）。
- 离线/内网环境下 CDN 降级的真实观感（未断网实测）。
- `ToolCallTestPage.svelte:12` 的 `state_referenced_locally` 是否导致可见错误（未验证切换路径）。
- 注入面：本轮已把证据推进到三层——①真实 `renderMarkdown` 的输入/输出复现（FE-04/FE-05）②jsdom 挂载真组件后**属性存活**（`r2/dom.test.mjs`）③启用脚本的 jsdom 里 handler **变可执行**（`r2/fe03_exec_probe.mjs`，`img.onerror` / `button.onclick` 成为函数并计数）。**仍缺真实浏览器端到端**：jsdom 不会自动触发缺图 `error`（实测 `complete=false`、`naturalWidth=0`，探针要手动 `dispatchEvent`）→ "真实浏览器里会不会自动弹"没有证据。
- E2E、真实服务、真实会话数据：**全程未接触**（测试内 `fetch` 均为 mock；`grep localhost:7988 web/src/**/*.test.js` → 0 命中）。

### 12.1 审计产物（全部在工作树外）
`/cc/tmp/frontend-audit/`：
- 运行日志：`vitest-run.log`、`vitest.json`、`build.log`、`dist/`（独立构建产物）
- 不变性取证：`web-tree-before.md5`、`web-tree-final2.md5`、`gitstatus-before.txt`、`gitstatus-final.txt`
- 扫描脚本与结果：`scan1..4.mjs`、`dup.mjs`、`dup_merge*.mjs`、`dup-report.txt`、`dup-merged.txt`、`intradup.mjs`、`intradup6.mjs`、`i18n_keys.mjs`、`i18n_final.mjs`、`contract.mjs`、`fe-paths.json`、`cov.mjs`、`fnlist.mjs`、`dyn_t.mjs`、`cite_check.mjs`、`vite.audit.config.mjs`

### 12.2 审计后 git 状态对照
| 复核项 | 结果 |
|---|---|
| `git status --porcelain` 前后对比 | 前 **58** 行 / 后 **59** 行；差异**只有 1 行**：`?? docs/frontend-codebase-audit-2026-12.md`（本文档自身），其余 58 行完全一致（本轮 2026-12-06 重测仍如此） |
| web 文件 md5（189 个，含 `web/dist/`） | 前后逐一相同 → **WEB TREE IDENTICAL** |
| `web/dist/build_version` | md5 保持 `476c1bede5a2677171d1e1240f8ab0d2` |
| `git diff --shortstat` | 仍为 **42 files / +1511 / −1560**（web 部分 6 files / +284 / −50） |
| 报告行号自检 | `cite_check.mjs` 抽查 **48 处 `文件:行号`** → **48/48 OK** |
| 本轮（2026-12-06）web 树复扫 | `find web -type f -not -path '*/node_modules/*'` → 189 个 md5，与首轮 `web-tree-final2.md5` **逐字节相同（diff 0 行）** |
| 本轮引用自检脚本 | `refcheck2.py` 解析正文 **219 处** `文件:行` → 路径均存在、行号均在文件行数范围内（**0 越界**）；顺带纠正 2 处组件行数（152/151）与 1 处 selector 计数（`ModelForm:424` 实为 `select`+`textarea` 各一） |

**下一步（本轮不动代码）**：等用户确认 §10 顺序。§10 里标了"无需答案"的 P0 项**可以在没有任何 Q 答案的情况下先做**；涉及 Q1/Q3/Q4/Q5'/Q6/Q7 的项各自等对应那一问即可，无需等全部 10 问。每批实施前跑 §2 的 V1/V2 两条命令，与基线（**73 文件 / 950 例 / exit 0 / 70 条编译告警**）逐项对照。

---

## 13. 验收复核记录（2026-12-06 · 只读复核，不改代码）

本轮只修"证据强度"：把结论按可复现层次重新区分，降级了证据不足的说法，补了定位与计数。产物全在工作树外 `/cc/tmp/frontend-audit/r2/`；仓库代码零改动（见 §12.2）。

### 13.1 三档证据口径（本轮统一）
1. **静态成立**：源码可定位（行号、调用链、路由表）。
2. **隔离复现**：jsdom / 编译器 / 直接调 `renderMarkdown` 跑出可观察结果（属性存活、输入→输出差异、告警条数、产物字节）。
3. **真实环境复现**：真实浏览器 / 真实服务 / 真机 —— **本轮一律未做**。凡涉及"用户是否真会看到或触发"的结论，一律停在第 2 档。

### 13.2 FE-03（`PlaceholderInputs` 未消毒 `{@html}`）
- **谁可控**：能写 prompt-template 的调用方 —— 后端 `POST /v1/prompt-templates`（`handler_base.py:265`）/ `PUT /v1/prompt-templates/{id}`（`:308`）把 `content` 原样写进 `_PROMPT_TEMPLATES_PATH = <data>/prompt_templates.json`（`runtime/server.py:57`）；无 HTML 清洗、除必填字段外无内容校验，且 `PUT` 不带 `content` 会把内容清空（`body.get('content','')`）。前端链路：`PromptTemplateSelector` 选中 → **有占位符走 `PlaceholderInputs`（不消毒）**，无占位符走 `MarkdownRenderer`（走管道、消毒）。
- **有无上游净化 / CSP**：净化**无**（该文件 0 处 `sanitizeHtml`/`renderMarkdown`）；CSP **全仓不下发** —— `runtime/*.py` 的 `send_header` 统计：Content-Type 15、Content-Length 12、Cache-Control 9、Content-Disposition 5、Connection 4、Last-Modified/ETag/Accept-Ranges 各 3、X-Accel-Buffering/Set-Cookie/Content-Range 各 2、`X-Session-Id`/`Vary`/`Transfer-Encoding`/`Content-Encoding` 各 1，**Content-Security-Policy 0**；`web/index.html` 亦无。
- **复现到哪一档**：第 2 档两例 —— ①挂真组件后 DOM 里 `onerror` **属性存活**（`r2/dom.test.mjs`）；②启用脚本的 jsdom 里 `img.onerror` / `button.onclick` 变成函数并计数 +1，同一 payload 过消毒管道则 counter 为 0（`r2/fe03_exec_probe.mjs`）。
- **为什么不到第 3 档**：jsdom 不自动触发缺图 `error`（实测 `complete=false`、`naturalWidth=0`，探针要手动 `dispatchEvent`）→ **"浏览器里会自动弹"没有证据**。
- **结论上限（与 FE-05 不冲突）**：最强表述是"可控模板文本能把带 `on*` 的元素写进 DOM，且在启用脚本的 DOM 里具备内联 handler 的执行语义"；FE-05 的"没有证据可执行任意 JS"只覆盖**走 `sanitizeHtml` 的共享管道**，两者适用范围不同，不构成矛盾。

### 13.3 FE-04 / FE-05（`sanitizeHtml`）
- **作用域（实测，非推断）**：三条 replace 作用在 `marked.parse` 之后的**整段 HTML 字符串**，不区分"标签内属性位置" → 正文、围栏代码、行内代码都可能被吞。
- **正文输入→输出**（真实 `renderMarkdown`，完整输出见 `r2/proof-run.txt`）：`把开关 once=true 设为 1，online=1 表示在线。` → `把开关  设为 1， 表示在线。`；`the flag on_error=1 is set` → `the flag  is set`；`shell: on_submit="echo hi"` → `shell: `；`value one=1 today` → `value  today`。
- **代码复现**：围栏块里 `export once=true; online=1` → 高亮 HTML 里 `once=true` 连同一段 `<span>` 被删（可见代码损坏），而复制按钮的 `data-raw-code`(base64) 仍正确 → **显示与复制不一致**；行内码 `online=1` → 闭合 `</code>` 被吃，段落畸形。
- **护栏（不误伤的反例）**：`xxx_on=1`、`_on=1` **不命中**（`\bon\w+` 要求词以 `on` 起）；`<script>` / `on*` / `javascript:` 的剥离本轮仍有效。
- **新增边界**：`javascript:` 改写产出**畸形 URL** `about:blankalert(1)`（仍不可达脚本）。FE-05 的 `iframe`/`base`/`style` 本轮重跑仍存活；`meta refresh`/`object`/`embed`/`form action` 本轮未重跑，保留首轮结论。

### 13.4 FE-09 的 12 条 `css_unused_selector`（本轮降级为"告警≠死 CSS"）
- 离线复现：仓库自带 `svelte.compile` 正好 12 条、行列一致（`r2/csscompile.mjs`）。
- 产物核对：`web/dist/assets/index-BjY1u-hD.css`（`build_version=261205_193533`）里这些规则 **0 次** → **今天确实不生效**（编译输出写成 `/* (unused) … */`）。
- 机制探针：class 写在组件标签上 / 作为 prop 传进子元素 / `{@html}` 内 / `class:list` 动态 / 只在 JS `classList` —— **五种写法全部被 warn**（`r2/scope_probe*.mjs`、`r2/class_on_component.mjs`）→ 告警只说明"本组件静态标记里没有匹配元素"。
- 三档：**A 档 6 条**（组件内确无该元素：`ModelForm:420/421/424:9/424:17/436`、`ToolForm:337:9`）确定可删；**B 档 4 条**（`MessageList:608`、`AgentSelector:299`、`AgentsPage:149/150`）是"样式本来没生效"，删=放弃意图 → Q5'；**C 档 2 条**（`AgentForm:279/280` 跨组件 `:has()`）语义待定 → 同 Q5' 类。**护栏**：`ToolForm:337`、`ModelForm:424` 只报**选择器列表里的一半**，同规则里的 `input` 在用 → 实施时只删列表项。
- 未做：浏览器 `querySelector` 断言 / 逐项目视截图。

### 13.5 FE-10（依赖）
判定"未使用"用了 **scripts / config / 构建 import / lock 实际安装 / peer 要求** 五层证据，并显式保留一个**间接**消费者（`runtime/builtin_tools_coding.py:882-883` 的 `npx --yes tsc`）。因此结论分层：错放=确定、`vite-plugin-svelte-monorepo`=冗余（与已装插件同源、`resolved` 为 `git+ssh`）、`typescript`/`pnpm`=待定（Q4/Q7），**不写成"可删"**。

### 13.6 死代码候选与测试接缝（§5-A / §5-B）
- 候选均已给定位与计数（`r2/deadcheck.py`）：`FileUpload.svelte`(152 行，0 引用，只剩 2 行注释)、`AudioRecorder.svelte`(151 行，0 引用)、`pauseInferStream:484`、`tools.batchDelete:191`、`agents.get:1926`、`workspace.tree:2000`（测试里的 32 处 `sessions.tree` 是另一个 `tree`）、`isDoneUnread:39`、`projectRows:212`。
- **保留**：5 个 `__*ForTests` 接缝（引用数 9 / 2 / 5 / 13 / 2）+ 探针组件 `__fold_probe__/StreamHarness.svelte`、`__paused_probe__/Harness.svelte`；`setStreamReconcileHook` **生产在用**（`ChatPage:2886` 注册、`:2958` 摘除）。

### 13.7 后端报告缺失（只记观察）
`docs/codebase-audit-2026-12.md`：不在当前工作树；`git log --all -- <该路径>` 无历史；`/cc/tmp/p1-final/P1_STATUS.md:82/91` 仍引用它。**不推断是谁删的、不推断是否本次审计造成**；本轮未创建 / 覆盖 / 删除任何后端文件。前后状态只报告新增：`git status --porcelain` 58 → 59 行，唯一新增就是本审计文档。

### 13.8 本轮对本文档的改动（只动文档）
- **升级证据**：FE-03（三档 + 可控来源 + CSP 缺失）、FE-04（整串作用域 + 输入/输出实例 + 复制≠显示）、FE-05（重跑确认 + 畸形 URL 边界）、FE-10（五层证据 + 分层结论）、FE-20/§5-A（`.empty-custom-logo` 从"两可"→"样式未生效"）。
- **加限定 / 降级**：FE-09 "是真死样式" → "告警≠死 CSS，A/B/C 三档 + 护栏"；§5-A 组件行数 153/152 → **152/151**（连带 §10 的 −305 → **−303**）；`ModelForm:424` 的 selector 计数（实为 `select`+`textarea` 各一）；§11 Q10 去掉"是否被误删"的推断色彩；§10 / 下一步取消"等 Q1–Q10 全答"的门槛。
- **修自引用**：FE-03 原写"见 §14.2"，文档并无 §14 → 改指向 §13。
- **引用自检**：`r2/refcheck2.py` 解析正文 219 处 `文件:行` → 路径全部存在、行号全部在文件长度内（0 越界）。

### 13.9 本轮探针与脚本清单（工作树外）
`/cc/tmp/frontend-audit/r2/`：`fe03_exec_probe.mjs`、`dom.test.mjs`、`pipeline.test.mjs`、`sanitize_probe.mjs`、`csscompile.mjs`、`scope_probe.mjs`/`scope_probe2.mjs`/`scope_probe3.mjs`、`class_on_component.mjs`、`deadcheck.py`、`refcheck.py`、`refcheck2.py`、`verify.mjs`、`web-tree-r2.md5`、`web-tree-r3.md5`、`proof-run.txt`。

**本轮没有实施任何修复**：§10 的 P0/P1/P2 全部仍为"未实施"，等用户确认顺序后再动代码。


---

## 14. 实施轮 R1：P0 全量落地（2026-12-06，工作树 b277292 + 用户未提交改动之上）

> 本节是**实施记录**，不是新审计。§10 的 P0 六项已全部实施；P1 顺手做掉两项。
> 本轮之前已授权：Q1 保留独立 hash 路由及其重复接口、Q8 保留在线 CDN（只做固定版本）、Q9 不动 sessionStore 观察器、Q10 备份文档不动。

### 14.1 §10 条目 → 本轮动作（逐项映射）

| §10 # | 事项 | 本轮 | 落点 / 说明 |
|---|---|---|---|
| 1 | 订阅清理（FE-02 / §5-B） | ✅ | `MessageList.svelte:118` 接住 `appLogoStore.subscribe()` 返回值存 `unsubscribeAppLogo`，`onDestroy:121` 调用。新增回归：`__test_harness__/AppLogoStoreHarness.svelte`（与 MessageList:239 同款写法）+ `MessageList.appLogoStore.test.js`（组件内联版与共享 store 版都断言卸载后不再更新）。**未做**：FE-08（WorkspaceFileManager 无 `onDestroy`、无 AbortController）→ 留给 P1。 |
| 2 | 响应式长按状态（FE-01） | ✅ | `WorkspaceFileManager.svelte:217 longPressInfo = $state(null)`、`:218 longPressActive = $state(false)`（两者都被模板读）。`longPressTimer/longPressFired/suppressMenuRelease` 刻意保持普通 `let`（不进模板，转 `$state` 只会白增 proxy 开销）。编译告警 `non_reactive_update` 2 → 0。源码守卫 `WorkspaceFileManager.longPressState.test.js`。行为变化：长按 ≥500ms 现在会真的加 `.long-pressing` 高亮（**未在浏览器验证外观**）。 |
| 3 | 统一消毒管道（FE-03） | ✅ | 见 §14.2。 |
| 4 | 补 i18n 缺键、去掉无效兜底（FE-06） | ✅ | 见 §14.3。 |
| 5 | 删已确认无用组件/接口/样式/声明 | ✅ | 见 §14.4。 |
| 6 | 在线 CDN 依赖固定版本（Q8 保留在线） | ✅ | `math.js:6-7` → KaTeX **0.19.1**（实测 npm latest）；`DocumentPreview.svelte:158-160` → pdfjs-dist **6.5.438** legacy / jszip **3.10.2**（实测 latest）/ docx-preview **0.4.1**（与已 pin 的 `pdfjs-dist.version` 一致，避免两套版本）。四条 URL 逐个 `curl` 复核 200/200/200/403；**403 那条是 jsdelivr 对 `pdf.js/dist/` 目录列表的拒答，对具体文件 `pdf.min.mjs` 与 `pdf.worker.min.mjs` 均为 200**。`mermaid.js` 已 pin `mermaid@11`，不动。 |
| 13 | favicon 回退（FE-12） | ✅ | `AppLogo.svelte:54` 空值回退由 `/favicon.svg` 改为**已存在的 `/public/logo.svg`**；顺带把 `startsWith('/')` 分支对空字符串的漏判一起消失（FE-12 第 3 步）。全站不再引用不存在的 `/favicon.svg`。 |
| 12（部分） | 清编译告警（FE-09） | ✅ 一半 | `css_unused_selector` 12 → 0、`non_reactive_update` 2 → 0；a11y 40 与 `state_referenced_locally` 14 **未动**（见 §14.6）。 |

**本轮明确未做**：FE-08、FE-07（native fetch 双实现）、FE-09 的 a11y/`state_referenced_locally`、FE-13（CI 前端测试 / `web:check`）、FE-14（`api.js` 手写类型漂移守卫）、FE-10 依赖清理（Q4：未确认无消费者前不删）、FE-11、FE-15–FE-19、以及 §10 P2 的全部结构重构——按 §11 执行顺序留给后续批次。

### 14.2 消毒管道（FE-03 / FE-04 / FE-05）

- 依赖：`web/package.json` 新增 **`dompurify@^3.5.1`**（本轮唯一新增依赖，无其它顺手升级）。锁差异已逐条看：新增 `node_modules/dompurify`；`@types/trusted-types` 由 `dev:true` 改为 `devOptional:true`；`@esbuild/*`、`@rollup/rollup-*`、`@img/sharp-*`、`lightningcss-*`、`semver` 等 6 处只是删掉 `"peer": true` 标记（npm 11 对 lockfile v3 的字段规范化，**版本与 resolved/tarball 均未变**）。安装用项目自带 npm（`npm install dompurify@^3.5.1`），未全局安装。
- 包装：`web/src/lib/sanitize.js`（36 行）。配置刻意做窄：`allowUnknownAttributes:false`（默认）、`ADD_ATTR:['target']`（默认白名单不含 `target`，不加就会把 FE-05 刚修好的 `_blank` 链接退回当前页）、`FORBID_TAGS:['form','style']`（DOMPurify 默认放行 `form`；不拦就能造全局表单）、`FORBID_ATTR:['style']`（挡 `style="background:url(https://attacker/?c=…)"` 这类属性外带）。
- 接入点：`markdown.js:137` 统一出口（唯一 `marked.parse` 调用点，故 `MessageBubble`/`DocumentPreview`/`PlaceholderInputs` 全部经过它）；`PlaceholderInputs.svelte:70` 在**占位符标记替换之后**再消毒（DOMPurify 会吃掉 `\u0000`，也放行 `span`，所以标记必须先换成 `<mark class="ph">`——这条顺序约束由测试钉死）。
- 回归测试：`sanitize.test.js` 12 例（脚本/事件属性/`javascript:`/`vbscript:`/`<iframe>`/`<base>`/`<meta refresh>`/`<object>`/`<embed>`/`<form>`/`<style>`/内联 `style`；正常文本 `once=true`/`online=1`/`on_error=1`/`One=true`、代码块、任务清单 checkbox、`data-*`、`target`+`rel`、`mailto:`、math/mermaid 占位符、图片 `srcset` 被剥）+ `PlaceholderInputs.sanitize.test.js` 2 例 + `markdown.test.js` 断言更新（危险链接由"改写为 about:blank"改为"href 属性被移除"）。
- **未做**：CSP（属部署侧配置，报告里是"若不加 CSP 则…"的定性依据，本轮没有改任何部署/HTML 配置）。FE-05 的畸形相对 URL 行为（`resolveRelativePath('..a/b.png')` → `/a/b.png`）本轮**未改**，属 P2 的 `resolveResourceUrl` 重构点。

### 14.3 i18n（FE-06）

- 补 14 个缺键（zh 先定义、en 同步）：`send` / `splitView` / `unifiedView`（P0-4 那四处无效兜底的使用点）+ `toolTest*` 11 个（`ToolCallTestPage` 在英文界面此前整屏显示驼峰键名）。**Q3 保持**：`t()` 缺键仍返回键名，实现未动。
- 去掉无效兜底：`AgentSelector`（`agentsSelected ||`）、`Sidebar`（`openSessionLogDirFailed ||`）、`FileDiffViewer:154-155`（`splitView`/`unifiedView`）。
- 守卫：`web/src/lib/i18n-keys.test.js`（93 行，递归扫 `web/src`）——zh/en 键集合必须相等 + 源码里 `t('key') ||` 形式为 0。**它是回归守卫不是修复**：缺键显示键名本身仍然合法。
- 已知遗留（未改，登记）：zh/en 各有 3 个重复键 `cancel`/`delete`/`uploadFile`（后者两处定义同值），属 §5-C 的"字典重复键"类，无害但会掩盖漂移。
- 审计 §10-4 要求删的两处 `// 文件上传组件 FileUpload` 分组注释：实现方式改为**把注释改成真实使用者**（`// 文件上传按钮（WorkspaceFileManager 头部）`，zh:333 / en:1195），因为 `uploadFile` 键仍有 2 个消费者（`WorkspaceFileManager` + `UploadConflictDialog`），删注释会丢文档、留原注释会继续漂移。
- 顺带更正一条口头引用：报告里提到 `ChatInput` 也走 Markdown——`ChatInput.svelte` 实际不 import `marked`（输入框用 `<template shadowrootmode>`），FE-03 的绕过点只有 `PlaceholderInputs`。

### 14.4 确认无用并删除

- 组件：`chat/FileUpload.svelte`(152) + `chat/AudioRecorder.svelte`(151)。删除前证据：二者在 `src/` **零 import**；AudioRecorder 原本只用 3 个键：`audioUnavailable`(:224/1084)、`startRecording`(:244/1104)、`stopRecording`(:243/1103)，删件后这三个键**成为零使用**——本轮**暂未删**（属 §5-C 计划里的字典梳理面，见 §14.6 登记）。`voiceInput` 键仍由 `VoiceInput.svelte:95,190` 使用故保留；`uploadFile` 仍由 `WorkspaceFileManager` 与 `UploadConflictDialog` 使用故保留。`AudioRecorder` 依赖的 `recorder.*` 后端路由不在本轮范围。
- 接口（Q1 相关面**保留**）：只删 `api.js` 里 `workspace.tree` 包装（后端**没有** `/v1/workspace/tree`：`grep '@app\.(get|post)' main.py | grep workspace` 只有 `/v1/workspace/{format}` 与 `/v1/workspace/content`）+ `remote-execution.svelte.js:262-264` 的同名死包装（本地/远程两套都已确认无该路由）。保留：`session.workspaceFiles`、`workspace.children/content/save/file/delete/createFolder`、`session.importSession`（均有消费者）。另删零使用导出 `tools.batchDelete`、`pauseInferStream`、`agents.get`、`session-facts.isDoneUnread`/`projectRows`（后者是 §5-C 里"同义反复、不删会误导"那两条之一）。
- 声明：`env.d.ts:4` 的 `declare const __BUILD_TIME__`（全仓无读取点；真正的注入是 `vite.config.js:55` 的 `__BUILD_VERSION__`）。
- 样式（FE-09 A 档 6 + C 档 2 + B 档 4 全清）：`ModelForm` `.form-row`/`.form-row .form-group`/`textarea` 及 :424 的 `select`/`textarea`（表单已改 grid，且组件内已无 `textarea`）、`ToolForm:337` 的 `select`；`AgentForm` 的 `.json-editor:has(textarea:disabled)` + `::after`；B 档 `.empty-custom-logo`/`.agent-icon`/`.agent-avatar img`/`.avatar-emoji`。**依据**：审计已实测这 12 条在编译产物里出现 0 次（scoped 裁剪），删除**不改变任何当前外观**；若要让它们"真生效"反而是新增视觉设计，越界。`MessageList:441` 的 `<AppLogo class="empty-custom-logo" />` 保留（class 仍在 DOM，只是无样式）。
- 未删（登记为"疑似死代码但证据不足"）：`api.js` 的 `pauseInfer`/`resumeInfer`/`interruptInfer`（interrupt 有消费者）、`agents.getById` 与 `agents.get` 双路径并存（Q1 类保留面）、`recorder.*`、`ChatPage:1553-1566` 的 `isFirstTurn` 死分支与 1562/1563 两个重复分支（P2 的 ChatPage 重构项）。

### 14.5 真实验证记录

| 命令 | exit | 结果 |
|---|---|---|
| `npm test`（`web`，Vitest 4 · jsdom） | 0 | **Test Files 78 passed (78) / Tests 983 passed (983)**，skip 0、fail 0 |
| 上一轮同类运行（同配置、改 FE-01/02/03 之前） | 0 | 78 / 983（其中 1 个文件因机器负载 ~30 触发默认 5s 超时而失败，已把源码扫描用例显式提到 30s 消除抖动） |
| `npx vitest run` 定向（sanitize / markdown / i18n-keys / appLogoStore / longPressState / placeholder） | 0 | 5 files / 45 tests passed |
| `vite build`（HEAD b277292 原样代码，`--outDir /cc/tmp/fe-batch1/dist-base`） | 0 | 2309 modules，**70** 条编译告警 |
| `vite build`（当前工作树，`--outDir /cc/tmp/fe-batch1/dist-after`，同 `node_modules`、同 `vite.config`、同 `--emptyOutDir`） | 0 | 2310 modules，**56** 条告警，`dist/build_version` 写入 outDir 内 |
| `vite build`（消融：同树但 `sanitizeHtml` 换成 passthrough） | 0 | 用于把体积增量归因到 sanitizer（见下） |

体积（**全部 JS chunk 求和**，不是单文件；gzip 为同目录 `.gz` 实测字节）：

| 口径 | JS 总 raw | JS 总 gzip | 最大 chunk | 该 chunk raw/gzip | CSS raw/gzip |
|---|---|---|---|---|---|
| HEAD `b277292` | 1,012,501 | 300,248 | `index-*.js` 678,065 | 216,260 | 161,578 / 24,798 |
| 当前工作树（含用户既有未提交改动 + 本轮） | 1,047,085 | 313,310 | `index-*.js` 712,649 | 229,322 | 162,313 / 24,936 |
| 消融（当前树去掉 DOMPurify） | 1,013,649 | 300,642 | `index-*.js` 679,213 | 216,654 | — |
| `xterm` chunk（三行完全一致，未受影响） | 334,436 | 83,988 | — | — | — |

净增 **+34,584 raw / +13,062 gzip（+3.4% / +4.35%）**，全部落在 index chunk；消融实验给出归因：**DOMPurify +33,436 raw / +12,668 gzip**，本轮其余全部改动合计 +1,148 raw / +394 gzip。已按 Q2 记录该增长。

告警构成（同口径计数）：`a11y_*` 40 → 40；`state_referenced_locally` 14 → 14；`css_unused_selector` 12 → **0**；`non_reactive_update` 2 → **0**；`event_directive_deprecated` 2 → 2。合计 **70 → 56**。

测试数对账（与 §2 V1 的 950 例 / 73 文件比）：新增 5 个测试文件、**+33 例**（`sanitize.test.js` 12、`markdown.test.js` +10、`i18n-keys.test.js` 4、`PlaceholderInputs.sanitize.test.js` 2、`MessageList.appLogoStore.test.js` 2、`WorkspaceFileManager.longPressState.test.js` 3）= 983 例 / 78 文件，无 skip、无用例丢失。用户自带的 6 个未跟踪测试文件（`highlight` 39、`preview-progress` 12、`jsonFoldPreview` 5、`previewProgress` 5、`mobileFullscreen` 3、`DownloadProgress` 6）**全绿**，是"未覆盖用户未提交改动"的行为级证据。

### 14.6 剩余项与风险（供下一批调度）

1. **FE-08**：`WorkspaceFileManager.svelte` 无 `onDestroy`、`fetchList`/预览读取无 `AbortController`，与 FE-01/02 同组件同区域，建议紧随其后做。
2. **FE-09 剩余 54 条告警**：a11y 40 条集中在 `div onclick`（P2 的 WorkspaceFileManager 重构顺手可清大半）；`state_referenced_locally` 14 条需要逐个判定是否真 bug（同组件另有 7 处作者已显式 `.get()`，说明是漏写而非有意）。未动。
3. **FE-07**：native `fetch` 直连与 `api.js`（超时 + 错误对象 + `buildAuthHeaders` 单点）两套并存。⚠️ 本轮没动任何"两套并存"的面：`agents.getById`/`agents.get` 同 `agentId` 双路径、`ChatPage:1695` 与 `ChatInput:1020` 两个 `splitter-size` 监听点、`ChatPage:606` 直写 `localStorage['session-list-mode']` 绕过已存在的 `ui-store`——都仍是 P2 的活。
4. **FE-13 / FE-14 契约与 CI 守卫未建**：CI 目前仍不跑前端测试；`.github/workflows/contracts.yml` 未加前端 job；`api.js` 手写类型仍无防漂移守卫（用户已授权 Q6）。
5. **字典零使用键（本轮新增的副产品，登记待处理）**：删 AudioRecorder 后 `audioUnavailable`、`startRecording`、`stopRecording` 三键 zh/en 各一份已零使用；同批可一起处理 §5-C 里的 3 个重复键 `cancel`/`delete`/`uploadFile`。建议放进 i18n 字典梳理小批，不单独立项。
6. **未在浏览器验证**（不把未测写成已验证）：长按高亮外观、`target=_blank` 链接的实际跳转、消毒后渲染外观、`/logo.svg` 作 favicon 的显示效果、`toolTest*` 英文文案通顺度（已请原生核对，非阻塞）。
7. `web/dist/build_version` 内容仍含旧时间戳（该文件被 `.gitignore` 忽略，仓库里没有跟踪版本）；本轮所有构建都写到 `/cc/tmp` 下的独立 outDir，**没有改写仓库内的 `web/dist`**。
8. 临时产物处置：上一轮审计的探针目录 `/cc/tmp/frontend-audit/`（§13.9 列出的 15 个脚本/日志 + 报告草稿副本）已按约定删除——其结论已全部落在本文档 §3/§13，本轮又把关键数字重跑并落在 §14.5，正文不依赖已删日志。本轮实施批次的 scratch 目录 `/cc/tmp/fe-batch1/`（HEAD 代码副本 `base/`、三个构建 outDir、测试/构建日志、`worktree-evidence.txt`）**保留至整个 P0–P2 收尾再删**，供后续批次复用同一基线。`/cc/tmp` 下其它目录：删除前后各取一次清单对比，`e2e-sess-*`/`sess-*`/`smoke_*` 等条目在本轮期间由它们自己的归属方回收，我没有删除它们；当前 `/cc/tmp` 仅剩 `b1`、`fe-batch1`、`p1`、`p1-final` 四项，后三者不属于本审计，未触碰。

---

## 15. 实施轮 R2：P1 局部去重与缺陷修复（2026-12-06，工作树 b277292 + 用户未提交改动之上）

本轮范围＝§10 的 7–14（P1 全部非排除项）；15–19（P2）本轮不动，只在 §15.6 给出下一批的具体切口。
Q1 路由/重复接口保留、Q3 缺键返回键名、Q8 在线 CDN 保留、Q9 不做 LRU/观察器收窄、Q5 无效样式已在 R1 清完——**本轮都没有回改动它们**。

### 15.1 §10 条目 → 本轮动作（逐项映射）

| §10 | 原文条目 | 状态 | 本轮实际动作 |
|---|---|---|---|
| 7 | **D11** `formatOutputSpeed` 提到 lib + 补 4 例单测 | ✅ 完成 | 新建 `web/src/lib/message-metrics.js`（`formatOutputSpeed` + `outputSpeedOf`），`MessageBubble.svelte`/`MessageList.svelte` 两份逐字重复的本地实现删除并改为 import；新增 `web/src/lib/message-metrics.test.js`（8 例：null/0 token、分秒边界、四舍五入、非法输入、`outputSpeedOf` 取不到会话时回落）。模块图＋1（260→261 modules）。 |
| 8 | **FE-01 + FE-08** `WorkspaceFileManager` 同一子系统一批：`$state` 化 + `onDestroy`（abort/revoke/timer）+ a11y | ✅ 完成 | FE-01（`longPressInfo/longPressActive` 改 `$state`）在 R1 已落；本轮补 FE-08：新增 `onDestroy`，收掉 ①在飞预览下载 `cancelPreviewDownload()`（AbortController）②预览 `objectURL` revoke ③`nameFilterTimer` ④搜索聚焦定时器 ⑤长按 `longPressTimer` ⑥长按两个回落 timeout（`suppressMenuRelease`/`longPressFired`，R1 漏存句柄，本轮补 `suppressMenuReleaseTimer`/`longPressFiredTimer` 并在触发时清空）。**取消语义分档**：切目录/换文件是「陈旧结果丢弃」（`previewDownload.token` 比对，不 abort 连接）；卸载才是真 abort；`AbortError` 单独判定不当错误上报。WFM 的 a11y 告警一并清（树 `role=tree/treeitem`+`aria-level/selected`、移动端 backdrop `role=button`+键盘、右键遮罩 `role=presentation`、菜单 `role=menu tabindex=-1`、`<video>` 用 `svelte-ignore a11y_media_has_caption` 并注明本地文件预览没有真实字幕轨）。既有挂载测试 `WorkspaceFileManager.longPressState`/`previewProgress`/`jsonFoldPreview` 全绿；生命周期部分为代码审查 + 卸载路径无告警（未新增卸载专项用例，列入 §15.6-1）。 |
| 9 | **FE-02** `MessageList` unsubscribe | ✅ 已在 R1 完成 | R1：`appLogoStore` 订阅在 `onDestroy` 退订 + `MessageList.appLogoStore.test.js`（2 例）。本轮无改动。 |
| 10 | **FE-04 → FE-05 → FE-03** markdown 注入三连 | ✅ 已在 R1 完成 | R1 已按不可颠倒的顺序做完（误伤修复+反例 → 黑名单加强 → `PlaceholderInputs` 接回管道），并留下 `sanitize.test.js`/`markdown.test.js`/`PlaceholderInputs.sanitize.test.js`。**用户补充要求「消毒测试要覆盖真实组件与 Markdown 链接/高亮/代码复制路径」→ 本轮复核**：`markdown.test.js` 断言链接经 sanitizer 后保留 `href` 且被加 `rel="noopener noreferrer"`、`target=_blank` 不被吞、`<code class="hljs">` 高亮 token 经管道后不变成纯文本；`sanitize.test.js` 覆盖 `copy-code` 按钮所在的 `<pre>` 结构与 `data-*` 属性；`PlaceholderInputs.sanitize.test.js` 用真实组件挂载验证 `{@html}` 出口。本轮未新增测试文件，只核对上述覆盖点确实存在：`markdown.test.js` 24 例（含 `hl-string` 高亮 token、`data-copy-btn` 与复制按钮绑定路径、`href`+`target=_blank`+`rel="noopener noreferrer"` 保留、危险 `href`/`data:`/`vbscript:` 被删、真实 DOM 里的 `<style>`/`<base>`/事件属性）、`sanitize.test.js` 12 例（含链接 target/rel 与 `data-copy-btn`/`data-raw-code` 保留）、`PlaceholderInputs.sanitize.test.js` 2 例（真实组件挂载）——重跑 3 files / 38 tests 全绿。 |
| 11 | **FE-09** 编译告警清零（`ChatPage:3164` `bind:this`、`IconDisplay:140/141`、`state_referenced_locally` 逐个判定） | ✅ 完成（**56 → 0**） | 见 §15.2 的逐条判定。 |
| 12 | **D3** revoke 四函数收敛；**D1/D2/D7/D12** CSS 去重（→`app.css`）；**D5** CDN loader 三合一 | ⚠ 部分完成 | **D3 已做**：四条流程（`confirmRevoke`/`keepFilesRevoke`/`confirmForceRevoke`/`keepFilesAndRevoke`）收敛为 `runRevoke({from, timestamp, forced, keepFiles})`＋四个薄封装。三条语义按审计要求逐条保留：只有 `from==='confirm'` 那条把 409 `JournalConflict` 转成冲突弹窗（冲突弹窗里再收冲突当普通错误，否则原地打转）；`JournalWorkspaceMismatch`（409）仍只报错、不给 force；`keepFiles` 透传不变；`forced`/`keepFiles` 只在为真时进 options（原来就是「不带这个键」而不是带 false）。净 −28 行、四个入口一致化。<br>**CSS 去重本轮只出数据不动手**（见 §15.4）：Q5' 只覆盖「删无效样式」，跨文件把重复块上收到 `app.css` 会改变 specificity 与 scoped 裁剪结果，需要逐页视觉回归；本轮没有浏览器回归手段，硬做属于「把不可验证的改动混进 P1」。**D5 CDN loader 三合一未做**：Q8 已定「继续在线 CDN + 定版」，合并 math/DocumentPreview/mermaid 的加载器属于结构改动（加载时序、失败回退），列入 P2 首批。 |
| 13 | **FE-07** 原生 fetch 收口到 `apiFetch`（含 `auth-state` → `auth.login()`） | ✅ 完成（含明确保留） | 见 §15.3。 |
| 14 | **FE-13** `installer-check.yml` 加 `npm test`（或独立 job） | ✅ 完成（超出原文：另加契约守卫 job） | 见 §15.5。 |
| 15–19 | P2 结构重构（D4 SSE 抽象 / WFM+Sidebar+ChatPage 拆分 / FE-14 主 chunk / FE-16-17 内存与观察器 / D8-D9 选择器与树） | ❌ 未开始 | 按约定不动。§15.6 给出下一批的具体切口与前置。 |

### 15.2 编译告警 56 → 0（`state_referenced_locally` 与 a11y 逐个判定）

同口径扫描：`node /cc/tmp/fe-batch2/scan-warnings.mjs src`（直接用 `svelte/compiler` 编译 `src` 下全部 50 个 `.svelte`，与 vite build 同一编译器），**52 → 0**；build 侧 **56 → 0**（两个口径差在 harness 文件与 build 的告警聚合，见 §15.5）。

- `state_referenced_locally` 14 → 0：
  - **表单类（11 条）判定为「有意取初始值」，不是 bug**：`ToolForm:11-13/39-40`、`McpToolForm:10-13`、`ToolCallTestPage:12`、`ModelForm:14`、`AgentForm:12`。证据：SetupPage 把这些表单挂在互斥的 `{#if activeTab === 'tool-edit'}` 等分支里（`SetupPage.svelte:348-401`），换编辑对象必须先离开分支 → 表单被卸载重建，不存在「实例复用、数据还是上一个」。改成 `$derived` 反而会在 props 变化时冲掉用户正在编辑的内容。处理＝逐行 `// svelte-ignore state_referenced_locally` + 写明理由。
  - **`ChatPage:705` `lastLogDirModeSessionId = sessionId` 判定为前值追踪器**（`$effect` 里比较的是「变化」，`$derived` 会让比较恒等、清不掉 logDir 本地模式）→ 同样注释豁免。
  - **测试替身 4 条**（`__fold_probe__/StreamHarness`、`__paused_probe__/Harness`、`__test_harness__/AppLogoStoreHarness`）：harness 由测试逐个新建，直接装 props 是有意的 → 豁免并注明「不是业务组件」。
- `event_directive_deprecated` 2 → 0：`IconDisplay:140/141` `on:load/on:error` → `onload={handleLoad}/onerror={handleError}`。
- `a11y_*` 40 → 0（**全部走语义修正，只有两处按「不是可操作控件」豁免 click 键盘对**）：
  - 可操作但用了 `div/a`：`ChatPage` 工作区指示器 → `role=button`+`tabindex=0`+`aria-expanded`+Enter/Space；`ChatPage:3108` 无 `href` 的 `<a class="sp-add-agent">` → 真 `<button type=button>`（scoped `.sp-add-agent` 补 UA 重置，外观不变）。
  - 复合控件的标题：`AgentForm` 的「工具」「模板」两处裸 `<label>` → `role=group`+`aria-labelledby`+`.field-caption`（CSS 选择器同步扩展）；`ToolCallTestPage` 参数标题 → `for="tool-test-args"` 配 `JsonEditor id`。
  - 弹窗：`ConfirmDialog` 遮罩 `role=presentation`、面板 `role=dialog aria-modal tabindex=-1 aria-label`；`Sidebar` 两组 `title-dialog` 补 `aria-labelledby`（新增 id）与 `tabindex=-1`；`Sidebar` 三处右键菜单 + 会话浮层菜单补 `role=menu` + `tabindex=-1`；`ChatInput` 的 @ 名单补 `role=listbox`+`role=option`+`aria-selected`（焦点留在输入框的 activedescendant 式用法）。
  - 只做「点外面关掉 / 防冒泡」的容器：`role=presentation`；面板上的 `stopPropagation` 守卫只有 2 处保留 `svelte-ignore a11y_click_events_have_key_events` 并写明「键盘走 Esc / 菜单项是 `<button role=menuitem>`」。
  - `Sidebar` 会话行的长按容器 → `role=presentation`（键盘可达的是里面的 `<button class="session-item">`）。
- 运行时告警（不计入编译告警数）：`ChatPage` 终端 `bind:this` 的 `binding_property_non_reactive` 已消。做法是把组件实例引用从 `terminals` 的 Map 条目里搬出来，改成 `terminalRefs = $state({})` 按 sessionId 存；`destroyTerminal` 走同一宿主取实例并在销毁后 `delete terminalRefs[sid]`。**顺带修掉一个真实缺陷**：原 `openTerminal` 里 `if (plan.runNow) existing.ref?.runChain?.(...)` 在「新建终端」路径上 `existing` 为 `undefined`，会 `TypeError`；现在按 id 查宿主，实例未挂载就是静默跳过。新增回归守卫 `ChatPage.terminalDestroy.test.js`（2 例：双击关闭 → 母端 `DELETE /v1/terminals/<sid>` 且不再有新的 WebSocket、实例引用绑在可追踪宿主上且按 id 收回）。

### 15.3 FE-07：原生 fetch 收口（保留语义差异，不做万能包装）

收口到 `api.js`/`apiFetch`：`ChatPage` 终端销毁 DELETE（新增 `terminals.remove(sid)` 包装；catch 里显式放行 404——会话绑子环境时母端注册表没有这条 PTY，标记照样被清，不是错误）、`WorkspaceFileManager` 预览下载（保留 `signal` + token 语义）、`VoiceInput` ASR 健康探测（保留 `credentials: 'same-origin'` 与 service error → i18n 映射）、`DocumentPreview` DOCX blob、`remote-execution.destroyTerminalInEnv`（保留 `env-proxy/{envId}` 前缀与非抛出 catch）、`auth-state.submitAuthLogin` → `auth.login()`（`apiFetch` 对 `/v1/auth/login` 明确不做 401 重试，因此不会自触发登录弹窗；同时删掉本地 `authErrorMessage`，改按 `err.status` 区分后端错误与传输错误）。

**有意保留原生 fetch（并写进代码注释）**：
1. `AuthSettingsPage.waitForBackendRestart` 的 `/v1/setup?op=hello`：这里 **401 恰恰表示后端已经活过来**，包上 `apiFetch` 会打开登录弹窗、把重启恢复循环卡死；
2. `remote-execution.remoteRequest`：`buildRemoteUrl` 产出的是绝对桥接 URL（同源父端代理），`apiFetch` 的「相对 `/v1/` → 401 转登录」语义不适用；
3. `ModelForm` 的 `/v1/infer` 探针：要的是自己持有 reader/abort 的一次性探测，`startInference` 的会话与重连语义会盖掉它；
4. `DocumentPreview` 的 PDF 走 pdf.js Range 请求，不由这里包一层。

守卫（防再次发散）：`web/src/lib/api.contract.test.js` 里加棘轮——组件里手写 `fetch/apiFetch('/v1/...')` 只允许现存 2 处（上面 1、3 两条），新增必须写明为什么不能走 api.js。

### 15.4 样式与依赖（本轮的度量结论，不是改动）

- **样式重复度量（脚本 `/cc/tmp/fe-batch2/css-dupes.py`）**：同文件内「同选择器重复」24 处、「声明块完全相同但选择器不同」117 处；其中 `lib/markdown.css` 一份就占 11 组（`.hl-*` 高亮色板）。跨组件真正重复的是**高亮 token 色板**：`markdown.css` 已有全套，`ToolDetail.svelte`、`ToolCallTestPage.svelte` 各自又抄了 `.hl-boolean/.hl-null`（含 light 主题各 2 条）。**建议 P2 的做法**：token 化（`--hl-boolean` 等 CSS 变量放在 `markdown.css` 的 `:root`/主题块），组件 scoped 样式只引用变量——比「把规则上收到 app.css」安全，因为不改 specificity 也不改裁剪结果。本轮不做（无浏览器回归）。
- **依赖差异**：`npm uninstall pnpm vite-plugin-svelte-monorepo`。检索过 `package.json` scripts、`vite.config.js`、`svelte.config.js`、`.github/**`、`*.py`/`*.sh` 与运行时代码：这两个包只在 `package.json`/`package-lock.json` 出现，**零消费者**；`vite.config.js` 用的是 devDependencies 里的 `@sveltejs/vite-plugin-svelte`，`github:sveltejs/vite-plugin-svelte` 是重复声明且逼 `npm ci` 去 GitHub 取包。**`typescript` 保留**（已知消费者是 `npx tsc`，见 §15.5 的类型漂移现状），`dompurify`/`marked`/`@xterm/*` 属运行期依赖、留在 `dependencies` 正确。`package-lock.json` 81,693 → 80,822 字节（−871）；`npm ci --dry-run` exit 0（锁与 package.json 一致，只剩 esbuild install-script 提示，与本轮无关）。
- **FE-14 类型漂移**：本轮**不动**。`jsconfig.json` 仍不存在、`checkJS: false`、无 `typecheck` script；`web-check/` 是独立包。加 typecheck 需要同时决定「Svelte 组件走 svelte-check 还是 tsc+checkJs」，属 P2 独立小批（见 §15.6-4）。

### 15.5 CI 与契约守卫（新增）

- `tests/test_frontend_api_paths.py`（新，4 例）：拿**活的** `runtime.handler_base._ROUTES` 核对 `web/src/lib/api.js` 里 83 个 `request('VERB','/v1/...')` 调用点，**动词也必须一致**（`(\d+)` 这类转换器段用数字样本匹配）；另含「抽取式没烂」阈值（≥58，历史基线 83）与死接口名单（`/v1/workspace/tree`、`/v1/sessions/batch-delete`、`/v1/sessions/revoke-before`、`/v1/sessions/tree/terminal-layer` 不得再被调用）。当前 **83/83 命中**，4 例全过。
- `web/src/lib/api.contract.test.js`（新，3 例）：前端半边——api.js 调用点规模下限、死接口不得复活、组件手写取数棘轮（≤2，带例外理由）。
- `.github/workflows/installer-check.yml` 新增两个 job：`web-tests`（`npm ci` + `npm test`，独立 job 以免和安装包冒烟互相遮错）与 `api-contract`（`pip install pytest` + 只跑上面两个守卫文件）。**`permissions: contents: read` 与 `smoke` job、`release.yml` 均未改动**；本工作流仍对每次 push（全分支）/PR 全量触发，因此 web/、共享配置、后端路由三处改动都被覆盖。
- 本地可执行性验证：`npm ci --dry-run` exit 0；`npm test` 见 §15.5 表；`python3 -m pytest tests/test_frontend_api_paths.py tests/test_route_table_guard.py -q` → **10 passed**。

### 15.6 本轮真实验证记录

| 命令 | exit | 结果 |
|---|---|---|
| `npm test`（`web`，Vitest 4 · jsdom） | 0 | **Test Files 81 passed (81) / Tests 996 passed (996)**，skip 0 / fail 0 |
| 本轮之前同口径（R1 末） | 0 | 78 / 983 → 本轮 **+3 文件 / +13 例**（`message-metrics` 8、`ChatPage.terminalDestroy` 2、`api.contract` 3），无用例丢失 |
| 定向：`ChatPage.terminalOpen` + `terminalRestore` + `terminalDestroy` | 0 | 3 files / 5 tests；`binding_property_non_reactive` 出现次数 **4 → 0** |
| 定向：Sidebar 弹窗/菜单/会话树 + ChatInput + ToolCallTestPage + SessionCategoryNode（a11y 改动面） | 0 | 8 files / 68 tests |
| `python3 -m pytest tests/test_frontend_api_paths.py tests/test_route_table_guard.py -q` | 0 | 10 passed |
| `vite build`（同 fe-batch2 配置：`configFile:false`、同 `node_modules`、仅换 outDir）改前 | 0 | 260 modules，**56** 条 svelte 告警，`/cc/tmp/fe-batch2/dist-before` |
| `vite build`（同配置，本轮改后） | 0 | 261 modules，**0** 条 svelte 告警，`/cc/tmp/fe-batch2/dist-p1-final` |

体积（**同批次前后同口径**，不是拿 HEAD 比；HEAD 差异只能总体参考，R1 §14.5 那组数仍有效）：

| 口径 | JS raw | JS gzip | 最大 chunk raw/gzip | `xterm` chunk | CSS raw/gzip |
|---|---|---|---|---|---|
| 本轮改前（`dist-before`） | 1,047,085 | 313,310 | `index-CW7yBOnD.js` 712,649 / 229,322 | 334,436 / 83,988 | 162,313 / 24,936 |
| 本轮改后（`dist-p1-final`） | 1,047,754 | 313,784 | `index-CTSY6JMA.js` 713,318 / 229,796 | 334,436 / 83,988（**逐字节一致**） | 162,469 / 25,000 |
| 差 | **+669** | **+474** | +669 / +474 | 0 | +156 / +64 |

增量全部落在 index chunk，来自 `message-metrics.js`（净新增 lib 模块）、`terminalRefs` 宿主与 a11y 属性/键盘处理；**没有引入任何新的第三方运行期依赖**（相反，删掉 2 个声明）。`xterm` chunk 逐字节不变 = 未受影响的可反证。

**在线 CDN 定版本轮复核（不借定版升级）**：`math.js` 仍是 `katex@0.19.1`（js+css 两处）、`DocumentPreview.svelte` 仍是 `pdfjs-dist@6.5.438/legacy/build/` + `jszip@3.10.2` + `docx-preview@0.4.1`、`mermaid.js` 仍是 `mermaid@11`（npm 上 latest 已 12.4.1，**未跟版**，跟版属兼容性未证明）。即 R1 的定版只是「把当时实际解析到的版本写成字面量」，没有主版本跃迁；本轮没有再动这些字符串。

### 15.7 P2 下一批的具体切口（按可直接开工的粒度写）

1. **WFM 拆分（§10-16 前半）**：先补两个缺口测试再拆——(a) 卸载后无残留（timer/objectURL/在飞请求三条断言），(b) 预览陈旧结果丢弃 vs 真 abort 的分支表；然后按 §8 切出线 `preview`（预览+objectURL+进度）与 `upload`（分片上传+冲突对话框）两个模块，`WorkspaceFileManager.svelte` 3,457 行只留浏览/树/选择。**顺带**清掉 §14.6-5 的字典零使用键。
2. **Sidebar 拆分（§10-16 中段）**：抽 `ContextMenu`（三处 `role=menu` 已语义化，可直接组件化）与 `ModalDialog`（`title-dialog`/`terminal-layer-dialog` 四套重复外壳），顺带解决 §10-16 点名的 `:944-956` ↔ `:975-987` 内部重复。
3. **D4 SSE reader 抽象（§10-15）**：硬前置是先给 `inferStream` 的 handoff/回退路径补直测（现仅间接覆盖），再抽 `api.js` 3 处 + 下载 2 处；`api.contract.test.js` 的下限阈值届时同步上调。
4. **FE-14 类型漂移（独立小批）**：决定 `svelte-check` vs `tsc --checkJs`（`typescript` 因此保留），加 `typecheck` script 并把它挂进 `web-tests` job；`jsconfig.json` 与 `checkJS` 状态一并处理。
5. **FE-16/FE-17（先测再改）**：按 Q9 只做测量（长列表内存快照、观察器扫描次数），不做淘汰策略与扫描范围收窄。
6. **D5 CDN loader 三合一**：合并 math/DocumentPreview/mermaid 的脚本注入（含失败回退与已加载判定），版本字符串保持本轮已定版的值不变。
7. **样式 token 化**（本轮 §15.4 的数据）：`--hl-*` 变量化，去掉 `ToolDetail`/`ToolCallTestPage` 与 `markdown.css` 的重复色板；需要一次逐页视觉核对（高亮/表格/代码块）。

未浏览器验证（不把未测写成已验证）：本轮 a11y 改动的实际读屏输出与焦点顺序、`.sp-add-agent` 改按钮后的像素外观、`aria-expanded` 的读屏播报、终端实例引用宿主化后的真实重连行为（jsdom 里只断言「没有新建 WebSocket」）。

临时产物：本轮 scratch 全在 `/cc/tmp/fe-batch2/`（`vite.fe-batch2.config.mjs`、`build-before.log`/`dist-before`、`build-p1-final.log`/`dist-p1-final`、`vitest-*.log`、`scan-warnings.mjs`、`css-dupes.py`、`package{,-lock}.json.before`）；`/cc/tmp/fe-batch1/` 仍按 R1 约定保留作 HEAD 基线；其它任务的 `/cc/tmp` 目录未触碰。仓库内 `web/dist` 未被写。

---

## 16. 实施轮 R3：P2 结构重构收尾（2026-12-06 · 工作树 `b277292` + 用户未提交改动之上）

范围 = §10 P2 里此前明确**未做**的部分：WFM 上传职责抽取、Sidebar 组件化（`ContextMenu` / `ModalDialog`）、ChatPage 事件处理下沉、FE-14 的「管理页 + en 字典动态 import」（管理页懒加载已在 R2/批 3 落地，本轮补 en 字典）。另加两件事：把 ESLint `{@html}` 从「全局关规则」改成「逐调用点局部豁免 + 证据」，以及把 §15.7 里 D1/D8/D9 的「已提取 / 不宜合并」写成可核对的事实。

约束照旧：只动 `web/`；不 commit / stash / reset；后端 0 改动（`git status` 里 `runtime/` `app/` `tests/` `tui/` 的条目是用户既有未提交改动，本轮未读写这些文件；为了让前后端契约测试在独立目录里也能跑，只是把 `runtime/session_manager.py` **只读复制**进验证目录，见 16.4）。

### 16.1 落地面（逐条：改了什么 / 边界留在哪）

1. **WFM 上传队列抽出** — 新增 `web/src/lib/workspace-upload-queue.svelte.js`（401 行，`createUploadQueue`）：分片入队、暂停 / 续传 / 取消 / 重试、chunk 与 complete 两级重试退避（`UPLOAD_CHUNK_RETRY_DELAY_MS=1000` / `UPLOAD_COMPLETE_RETRY_DELAY_MS=2000`）、进度计算 `uploadProgressOf`、落地后刷新回调。`WorkspaceFileManager.svelte` 保留**面板级**职责与薄壳包装：`makeUploadEntries` / `enqueueUploads` / `pauseUpload` / `resumeUpload` / `cancelUpload` / `retryUpload` / `getUploadProgress`（:1824-1850）只把模板调用点接到 `upload.*`；`getUploadStatusLabel`（i18n 文案）、允许目录判断、当前目录与树刷新仍留在组件里——那些是组件状态而不是队列语义。
2. **Sidebar 组件化** — 新增 `web/src/components/NodeContextMenu.svelte`（76 行）：terminal / label / workspace 三处逐字相同的菜单外壳（`fixed` 定位容器 + `role=menu` + `tabindex=-1` + 防冒泡 `click` + `<button role=menuitem>` + `.menu-emoji` + danger 变体），三段各留一份「条目清单」`{ key, emoji, label, onrun }`；新增 `web/src/components/SidebarDialog.svelte`（81 行）：`title-dialog` + `terminal-layer-dialog` 对话框外壳（backdrop / title / error / actions / 按钮），字段 markup 由宿主用 `{@render}` snippet 传入。**scoped CSS 随 markup 迁移**，逐条核对结果（`css-move-diff`）：16 条选择器**逐字节一致**、`changed=0`、`missing=0`；去向 = `.terminal-node-menu*` 5 条 → `NodeContextMenu.svelte`；`.terminal-layer-backdrop/-dialog/-title/-error/-actions/-btn/-btn.primary/-btn:disabled` 8 条 → `SidebarDialog.svelte`；`.terminal-layer-field`、`.terminal-layer-field input`、`.terminal-layer-hint` 3 条留在 `Sidebar.svelte`（字段 markup 在宿主侧，样式跟宿主走）。代价也记明：`.menu-emoji` 在 Sidebar 自己的会话菜单里还在用，所以两边各留一条同样规则。
3. **ChatPage 事件处理下沉** — 新增 `web/src/lib/stream-tool-frames.js`（196 行，`applyToolFrame`：`talk_to` 子会话流、tool 归属找回、收尾、插入位置）+ `web/src/lib/stream-tool-messages.js`（44 行，tool 消息规范化与 `getMessageAgentId`）；插入位置规则沿用 R2 已有的 `lib/stream-tool-placement.js`。`onStreamMsg` 从 361 行（改前约 :1745-2105）降到 **228 行**（现 :1718-1945），其中 `msg.role === 'tool'` 整段改为 `applyToolFrame(msg, {...})`。**未做**：`onStreamMsg` 剩余的文字 / 思考 / usage 分支仍在组件内（它们与 `keyRef`、`pendingFirstUserMsg`、`aIdxRef` 的闭包耦合最深，再切要先把这几个 ref 变成显式状态对象）。
4. **FE-14 en 字典动态 import** — `lib/i18n.svelte.js` 1,760 行拆成：`i18n.svelte.js`（118 行：状态 + `t()` + `setLang()` + `preloadLocale()` + `loadedLocales()`）、`i18n-zh.js`（867 行，基础语言，静态打包）、`i18n-en.js`（870 行，`import()` 按需 → 独立 chunk）。契约逐条守住：`t()` 仍同步、缺键仍返回键名（当前语言字典 → 回落基础语言 zh → 回落键名，与拆分前一致）；**不闪烁** = 字典到位前 `t()` 继续出旧语言文案（不是键名、不是半截状态），到位后 `applyLang()` 在同一微任务里原子写 `i18n.lang` + `localStorage`；**缓存** = `dictionaries[locale]` 只装一次（`inflight` map 去重并发请求），第二次切语言同步生效；**失败保留旧语言** = `preloadLocale` 抛出 → `setLang` 返回 `false`，`lang` / `localStorage` / 文案都不动。启动时若偏好是非基础语言，后台预拉、失败回落 `zh`。全仓唯一非 `t` 的消费点是 `AuthDialog.svelte:22`（语言按钮 `onclick={() => setLang(lang.code)}`），不需要 await。
5. **ESLint `{@html}`** — `eslint.config.js:57` 现在是 `'svelte/no-at-html-tags': 'error'`（此前是全局 off + 一段「都走 sanitize」的理由）。规则打开后逐点核对：`src` 里 15 处 `{@html` 字面量，其中 3 处是注释里提到这个词，**真实注入点 12 处** ↔ **12 条局部豁免**（11 条 `eslint-disable-next-line` + `JsonEditor` 一处成对 `disable/enable`，因为 `{@html}` 在 `<pre>` 里换行会多出可见空行）。每条豁免后面写的是该调用点的消毒证据：`MarkdownRenderer`(1) / `PlaceholderInputs`(1) / `WorkspaceFileManager`(1，markdown 预览) 走 `renderMarkdown` → `sanitizeHtml`（DOMPurify 白名单，`lib/sanitize.test.js` 覆盖）；`MessageBubble`(3) / `ToolCallCard`(3) / `JsonEditor`(1) / `ToolCallTestPage`(1) / `ToolDetail`(1) 走 `highlight(...)` / `highlightArgs(...)`——`lib/highlight.js` 先 `escapeHtml` 再包 `<span>`，不产出原始 HTML。**没有**任何一处是「凭说明放行」。
6. **CSS / D1 状态写准（不是「顺手没做」）** — D2（`.page-content` 滚动条五条）确已在 `app.css`；D1 的四个按钮类经规范化分组核对：`.btn-danger`、`.btn-danger:hover`、`.btn-sm:hover` 在 5 个管理页逐字节相同，`.error-msg` 在 4 页相同，`.btn-secondary` 在 Agents/Prompts/Models 相同；但 `EnvPage` / `AuthSettingsPage` / `ChatPage` 写的是**局部子集或不同值**（`AuthSettingsPage` 的 `.btn-sm` 只有 `padding/font-size`、`.error-msg` 只有 `background/color`；`EnvPage` 的 `.btn-secondary` 多一条 `border-radius`）。四个类名的「定义者集合 == 使用者集合」成立（没有一个页面只用不定义），所以上收不会漏到别的组件；但按钮上常同时挂 `btn-sm btn-danger`，上收成单层全局规则后页面作用域规则（0,2,0）与全局规则（0,1,0）的特异度关系改变，「页面没声明的那一条」会从「无」变成「全局值」，`border` / 字号都可能变——因此 §10-D1 当初「同名类全局化后仍生效、无需改模板」这句在实测下不成立，已按实测改写，并新增 `web/src/stylesManagementButtonsCss.test.js`（10 例）钉住取值分组与闭环事实，作为将来做逐页视觉核对时的基线。结论：**D1 不做单层上收**（不同值保留 + 同值部分需要视觉核对才能合），不是漏做。
7. **D8 / D9 状态写准** — D8（选择器弹层骨架）：对 `AgentSelector` / `ToolSelector` / `ModelSelector` 的弹层（首个 `class=*-dropdown` 起 14 行）两两逐行 diff，**相同行数 0 / 0 / 0**；差异在数据源、分组渲染与文案，合并 `SelectorPopover` 属重写而非去重，本轮不做，也不写「已提取」。D9（树 / 目录加载）：`awaitTreeOp(gen, wsApi.children(path))` 这层**共用的是 HEAD 既有**守卫函数（1 处定义 + 11 处调用，分布在 `initTree` / `navigateTreeToPath` / `expandTreeToPath` / `toggleTreeNode`），本轮没有新增共享；11 处调用在 `GEN_CHANGED` 处理（`return` vs `if (... !== GEN_CHANGED)`）、`insertChildren` 锚点（`-` / `0` / `idx` / `nodeIdx` / `parentIdx` / `rootIdx` / `wsRootIdx`）、是否用 `[...treeNodes]` 触发刷新、是否 `try/catch` 四个维度上真实不同（其中 `toggleTreeNode` 无 `try/catch`），所以 `ensureChildrenLoaded` 式收敛保留原状，理由是实测差异而不是「没来得及」。

### 16.2 行数对照（`wc -l`，本轮实测）

| 文件 | 审计时（§8） | 本轮改后 | 本轮 / R3 的承接模块 |
|---|---|---|---|
| `components/chat/WorkspaceFileManager.svelte` | 4,159 | **3,601** | `lib/workspace-upload-queue.svelte.js` 401、`lib/workspace-preview.svelte.js` 252 |
| `components/Sidebar.svelte` | 3,955 | **3,876** | `components/NodeContextMenu.svelte` 76、`components/SidebarDialog.svelte` 81 |
| `components/chat/ChatPage.svelte` | 4,165 | **3,535** | `lib/stream-tool-frames.js` 196、`lib/stream-tool-messages.js` 44、`lib/stream-messages.js` 80、`lib/stream-batcher.js` 122、`lib/stream-tool-placement.js` 51 |
| `lib/i18n.svelte.js` | 1,760 | **118** | `lib/i18n-zh.js` 867、`lib/i18n-en.js` 870（en 为动态 chunk） |

三个 3,000+ 行组件仍然大：本轮搬走的是「能明确归属的职责」，剩下的是模板与状态本体，继续切需要先把组件状态对象化（见 16.6）。

### 16.3 测试基线对账（996 → 953 → 1,041 → 本轮）

| 口径 | 文件 | 用例 | 来源 |
|---|---|---|---|
| 批 2 收尾（R2 final） | 81 | 996 | `fe-batch2/vitest-final.log` |
| 批 3 开工前 | 76 | 953 | `fe-batch3/vitest-before.log` |
| 批 3 收尾 | 87 | 1,041 | `fe-batch3/vitest-final.log` |
| **本轮（R3 final）** | **94** | ****94 个测试文件 / 1,122 例全部通过**（exit 0，无 skip/flaky 标记），耗时 979 s（`--maxWorkers=2`）。
  其中本轮新增 7 个文件贡献 **+81 例**（18 / 10 / 11 / 16 / 8 / 8 / 10），批 3 收尾的 1,041 例 + 81 = 1,122 **逐一对上**，
  说明既有测试文件的用例数没有一个变少。** | `fe-batch4/npmci-test5.log`（独立 `npm ci` 目录里跑） |

**996 → 953 的 -43 不是「用例被删」**：按文件做集合差，缺席的正是 5 个文件、合计 43 例——`lib/api.frameCursor.test.js`(8)、`lib/api.pageVisibility.test.js`(7)、`lib/imageZoom.test.js`(6)、`lib/stream-tool-placement.test.js`(8)、`lib/voice-insert.test.js`(14)。并且两边**共同存在**的文件里，逐文件用例数**完全一致**（无任何文件被改小）——这是「没丢覆盖」的直接证据，而不是推断。至于这 5 个文件当时为什么不在树里：本轮开工时 `git status` 有 134 条改动 / 未跟踪条目、`web` 树 207 个文件 md5，本任务全程没有 commit / stash / reset，所以只记录事实（批 3 期间若干次跑里它们缺席），不做归因猜测；文件本身在批 3 之后的树里回来了（`missing vs batch3-before/final = []`）。

**覆盖核对（当前 94 个文件 vs 历史集合）**：相对批 2 final 的 81 个文件 → **缺失 0**、新增 13；相对批 3 final 的 87 个 → **缺失 0**、新增 7（本轮新增：`lib/workspace-upload-queue.test.js` 18、`components/NodeContextMenu.test.js` 10、`components/SidebarDialog.test.js` 11、`lib/stream-tool-frames.test.js` 16、`lib/stream-tool-messages.test.js` 8、`lib/i18n-lazy.test.js` 8、`stylesManagementButtonsCss.test.js` 10 = +73 例）。

**本轮改写（不是删除）了 3 个既有契约测试的读取路径**，因为它们按文件名读源码、被本轮搬家打中，断言条数未减少：`lib/i18n-keys.test.js` 改读 `i18n-zh.js` / `i18n-en.js`（4 例）；`lib/label-session-contract.test.js`（10 例）把菜单文案断言从 `{t('labelSummarize')}` 的 markup 形状改成清单里的 `label: t('labelSummarize')`、图标断言从 `class="menu-emoji">🧩<` 改成清单里的 `emoji: '🧩'` 并另加一条「外壳里仍有 `<span class="menu-emoji">{item.emoji}</span>`」的正向断言；`chat/ChatPage.streamResync.test.js` 的 `streamViewResync` 文案断言改读字典文件。

### 16.4 独立验证（真实 `npm ci` 目录，不是旧 `node_modules`）

目录 `/cc/tmp/fe-batch4/verify/`，布局刻意仿仓库根：`verify/web/{src,public,package.json,package-lock.json,eslint.config.js,index.html,vite.config.js,node_modules}` + `verify/runtime/session_manager.py`（只读副本）。第二项是必需的：`src/lib/session-flags.test.js:17` 会按 `<repo>/runtime/session_manager.py` 读后端 `SESSION_FLAGS` 做前后端逐项对照，只放 `web/` 会让它 ENOENT。当前 `web/src` 与 `verify/web/src` 用 `diff -rq` 核对为**完全一致**（94 个测试文件都在）。

- `npm ci`：added **205** packages；`npm ls` 无 `invalid` / `missing`；**没有新增第三方运行期依赖**（`dompurify` / `marked` / `@xterm/*` / `svelte` / `vite` / `vitest` / `eslint` / `eslint-plugin-svelte` / `jsdom` / `typescript` 全在既有 `package-lock.json` 里）。已有 `node_modules` 未被删改（验证目录是独立安装，不共享）。
- `npm run lint`（`eslint . --max-warnings=36`）：exit **0**，**0 error / 36 warning**；36 条全是 `svelte/require-each-key`，按要求作为基线登记、不机械修。
- `npm test`（`vitest run`）：**94 个测试文件 / 1,122 例全部通过**（exit 0，无 skip/flaky 标记），耗时 979 s（`--maxWorkers=2`）。
  其中本轮新增 7 个文件贡献 **+81 例**（18 / 10 / 11 / 16 / 8 / 8 / 10），批 3 收尾的 1,041 例 + 81 = 1,122 **逐一对上**，
  说明既有测试文件的用例数没有一个变少。
- `npx vite build --outDir /cc/tmp/fe-batch4/dist-final --emptyOutDir`：**exit 0**，`✓ 276 modules transformed`，`built in 12.04 s`；仍带既有的 `(!) Some chunks are larger than 500 kB`（主 chunk 557 kB，见 16.5），
  这一条属 FE-14 的进度而非本轮引入。第一次跑挂在 `buildVersionPlugin` 的 `writeFileSync(__dirname/dist/build_version)`（验证目录里没有 `dist/`，
  `ENOENT`，276 modules 已转换完成才失败），`mkdir -p dist` 后 exit 0 —— 属验证目录缺目录，不是源码问题。

跑法说明：这台机器当时负载高，vitest 默认并发下出现过 `Failed to start forks worker … Timeout waiting for worker to respond`（是 worker 起不来，不是用例失败），最终用 `--maxWorkers=2` 复跑取干净结果；中途的三份部分日志（`npmci-test.log` / `-test2.log` / `-test3.log`）当时都留作对账，报告已把结论汇总进来，目录按用户指示删除后不再作为交付证据。构建插件 `buildVersionPlugin` 写的是 `vite.config.js` 所在目录的 `dist/build_version`，所以那一次写发生在 `verify/web/dist/`，仓库里的 `web/dist` 未被写入。

### 16.5 产物 raw / gzip 对照

> ⚠ **该拆包形态已在 R5（§18）撤销**。下表只作为**尺寸记录**保留（尺寸是尺寸指标）：
> 「主包显著缩小」不等于「加载更快」，本任务从未拿到浏览器侧网络/耗时证据，因此不构成采用理由。

| 口径 | 主 index JS raw / gzip | `xterm` chunk | en 字典 | 主 index CSS raw / gzip | 全部 JS raw / gzip |
|---|---|---|---|---|---|
| 审计原始（§11，未拆分） | 678.87 kB / 217.78 kB（vite 口径） | 334,436 / 83,988 | 打进主包 | — | — |
| R2 后（§15.6） | 713,318 / 229,796 | 334,436 / 83,988 | 打进主包 | 162,469 / 25,000（整站 CSS） | 1,047,754 / 313,784 |
| 批 3 后（管理页懒加载） | 595,915 / 197,955 | 334,436 / 83,988 | 打进主包 | 107,878 / 18,257 | 1,052,873 / 319,900 |
| **本轮（R3 final）** | **557,351 / 186,244** | 334,436 / 83,988 | **独立 chunk 39,486 / 13,521（按需）** | **108,354 / 18,348** | **1,053,785 / 321,713** |
| 本轮 vs 批 3 | **−38,564 / −11,711** | 逐字节不变（文件名 hash 同为 `xterm-DK_G_1gt.js`） | 从主包移出 | +476 / +91 | +912 / +1,813 |

可直接核对的三点：**(a)** 主 chunk 的减少量（38,564 raw）与 en 字典独立 chunk 的大小（39,486 raw）同量级，差额是本轮新增 lib 模块（`stream-tool-frames` / `stream-tool-messages` / `workspace-upload-queue`）留在主包里的部分；**(b)** `xterm` chunk 文件名与字节数与批 3 完全相同，说明终端链路没被这轮改动波及；**(c)** CSS 只 +476 raw（`.menu-emoji` 因组件化在两个宿主各留一条 + 组件样式搬家），没有大面积样式漂移。
懒加载页面 chunk（本轮不变，仍来自批 3）：`SetupPage` 93,913 / 27,268、`ToolsPage` 11,034 / 3,796、`EnvPage` 6,299 / 2,275、`AgentsPage` 3,997 / 1,648、`ModelsPage` 3,872 / 1,582、`PromptsPage` 3,397 / 1,391（JS 合计 122,512 / 37,960）。主 chunk 仍 >500 kB，FE-14 只算「主包显著缩小」，不算关项。

口径衔接：§11 的「主 chunk 678.87 kB / gzip 217.78 kB」是**未做任何拆分前**；R2（§15.6）后是 `index-*.js` 713,318 raw / 229,796 gzip；批 3（管理页懒加载 + `LazyRoute`）后实测 `index-BUD-f3SM.js` 595,915 / 197,955、`xterm` 334,436 / 83,988、`index-CoDFpTDy.css` 107,878 / 18,257、全部 JS 合计 1,052,873 / 319,900；本轮再叠加组件拆分与 en 字典动态化，见上表。

### 16.6 未浏览器验证 / 有意保留（不把未测写成已验）

- 本轮验证层级 = jsdom（DOM 结构 + 事件）+ 编译产物 + 源码契约：菜单 / 对话框组件与 Sidebar 相关共 102（13 个文件：`NodeContextMenu` 10 + `SidebarDialog` 11 + `Sidebar.*` 11 个文件 81） 例、上传队列状态机 18 例、tool 帧处理 16 例、字典加载 8 例、CSS 取值分组 10 例。**没有**真实浏览器渲染 / 计算样式核对，所以「scoped CSS 迁移后外观不变」是逐 selector 逐字节比对得出的结论，不是渲染比对得出的。
- `onStreamMsg` 剩余分支未下沉（见 16.1-3）；D1 按钮类未上收（见 16.1-6）；D8 未合并、D9 未进一步收敛（见 16.1-7）；`ChatPage` / `Sidebar` / `WFM` 仍在 3,500–3,900 行量级。
- 36 条 `svelte/require-each-key` warning 保留为基线。
- en 字典改为动态加载后，**首次切到英文**会多一次静态资源请求（同域静态文件，不经后端）；加载失败时界面保持原语言——这是设计结果，不是未处理路径。

### 16.7 本任务临时目录处理

本报告已把交付证据汇总进来（命令、退出码、计数、产物尺寸、CSS/取值分组、测试集合差），因此 `/cc/tmp/frontend-audit/`、`/cc/tmp/fe-batch1/`、`/cc/tmp/fe-batch2/`、`/cc/tmp/fe-batch3/`、`/cc/tmp/fe-batch4/` 已按用户指示在验证完成后删除；其它任务的 `/cc/tmp` 目录与用户备份未触碰。仓库内 `web/dist` 未被写入。


## 17. 验收补轮 R4：独立安装构建 + 全部 JS 产物尺寸（2026-12-07 · 工作树 `b277292` + 用户未提交改动之上）

范围只有两件事：把「独立 `npm ci` 构建曾要手动 `mkdir dist`」这条查清并修掉（含独立 outDir 不写仓库 `web/dist`），以及给出**全部 JS chunk** 的 raw/gzip 求和与最大 chunk（消毒库单独量）。附带核对语言切换竞态、上传队列卸载、5 个历史缺席测试文件。不再扩功能。

### 17.1 `web/dist` 是否被跟踪、buildVersionPlugin 的写入逻辑

核查（都是命令输出，不是推断）：

- `.gitignore:40` = `web/dist/`；`git ls-files web/dist | wc -l` = **0**；`git ls-tree HEAD web/` 只有 `index.html`、`package.json`、`package-lock.json`、`public/`、`src/`、`vite.config.js`。
  → 干净 checkout / CI 里**根本没有 `web/dist`**，也没有任何被跟踪的 dist 目录或占位文件可依赖（git 本身不跟踪空目录）。
- 插件此前把戳写死成 `resolve(__dirname, 'dist/build_version')`，即「vite.config.js 所在目录下的 dist」，与本次构建的 outDir 无关。

实测矩阵（独立安装目录 `/cc/tmp/fe-final/verify/web`：`web/` 全量 + `runtime/`，**无 `dist`、无 `node_modules` 起步**，`npm ci` 全新装的 205 个包）：

| 插件版本 | 命令 | 结果 |
|---|---|---|
| 修复前 | `npm run build`（= CI / release 用的那一条，默认 outDir） | **exit 0**，`✓ 276 modules transformed`，dist 由 vite 自己创建 |
| 修复前 | `npx vite build --outDir <仓库外>` | **exit 1**：`[build-version] ENOENT: no such file or directory, open '<verify>/web/dist/build_version'`，且是 276 modules 全部转换完、产物已写出之后才失败 |
| 修复后 | `npx vite build --outDir <仓库外>` | **exit 0**；戳落在那个 outDir 里（`dist-fixed-outside/build_version`）；`verify/web/dist` **没有被创建** |
| 修复后 | `npm run build`（先 `rm -rf dist` 回到干净态） | **exit 0**，`dist/build_version` = `261207_000232` |

结论与归因（写清，不含糊）：**CI 的默认脚本路径本来就能过**（vite 会创建默认 outDir），上一轮 `/cc/tmp/fe-batch4/` 里那次需要 `mkdir dist` 的是**独立 outDir** 那次调用；但这条缺陷是真的 —— 任何把产物指到别处的构建（打包、临时校验目录、`--outDir`）都会在构建已完成时被戳文件写挂，并且顺手在仓库 `web/dist` 里创建/刷新一个 runtime 会 advertise 成 `frontend_build` 的目录（`runtime/env_manager.py:frontend_build_version` 取的就是 `web/dist` 最新 mtime）。§16.4 当时写的「属验证目录缺目录，不是源码问题」结论不完整，本节为准。

改动：

- 新增 `web/build-version-plugin.mjs`：戳写 `resolve(config.root, config.build.outDir)`（`configResolved` 里取，CLI `--outDir` 已进 resolved config），并在写之前 `mkdirSync(outDir, { recursive: true })` —— 目标父目录由插件自己创建，构建不再依赖「先 mkdir dist」。仍只挂 `writeBundle`，不挂 `closeBundle`（构建失败不写戳，语义不变）。
- `web/vite.config.js` 只剩 `import { buildVersionPlugin } from './build-version-plugin.mjs'`（拆出来是为了能被单测 import：留在 config 里，测试要把整份 Vite 配置 + `@sveltejs/vite-plugin-svelte` 载进来，实测多 27 s 且依赖 config 加载器注入的 `__dirname`）。
- 新增守卫 `web/src/buildVersionPlugin.test.js`（4 例，全过）：outDir 不存在时建行、`--outDir` 指到项目外时不碰项目里的 dist、相对 outDir 按 root 解析、失败构建不写戳（无 `closeBundle`）。
- 仓库 `web/dist` 未被本轮任何构建写入：`md5 = 476c1bede5a2677171d1e1240f8ab0d2`、mtime `2026-12-05 19:35:33`，与开工前一致。
- 干净 checkout 需要的输入都在版本控制里：`web/index.html`、`web/public/logo.svg`（`git ls-files` 命中），构建后 `dist/` = `index.html` + `assets/*` + `logo.svg` + `build_version`。拿 runtime 自己的闸门复核（把这份 dist 拷到一个假的 project_root 下调用 `runtime.env_manager.frontend_build_version`）→ 返回 `'261207_002911'`，非空即「完整前端构建」，说明戳跟着 outDir 走之后，在线更新那条判定仍然认这份产物。

### 17.2 语言切换：快速连续请求 / 加载失败（本轮修了 1 处行为）

> ⚠ **R5（§18）撤销按需加载后，这一节描述的问题与补丁一起消失**：竞态是「en 字典要等一次
> 网络往返」才存在的窗口，`requestedLang` 守卫随 `preloadLocale()/loadedLocales()` 一并删除，
> `setLang` 回到 HEAD 的同步语义。原有的 3 条竞态用例改写成同步契约下的对应用例
> （`lib/i18n-switch.test.js`，见 18.6），不是静默丢弃覆盖。

- 竞态（真缺陷，R3 把 en 字典改成动态 import 才出现）：`setLang('en')` 的字典在途时用户又点「中文」，zh 同步生效后，先点的 en 到货会把界面和 `localStorage` **拉回 en** —— 后到的旧请求覆盖新选择。调用点 `AuthDialog.svelte:22`、`SetupPage.svelte:333` 都是 `onclick={() => setLang(...)}`，不 await，连点现实可触发。
- 修法：模块级 `requestedLang`，只有**最后一次**请求的字典到货才 `applyLang`；期间到货的字典照样缓存（下次切过去仍是同步）。HEAD 的 `setLang` 全同步，无此问题 → 这是本轮修补自己 R3 引入的洞，不是新增功能。
- 加载失败路径核对：`setLang` 自带 `.catch`（`console.warn` + 返回 `false`，语言与 `localStorage` 都不动），所以不 await 的调用点不会产生未处理拒绝；`preloadLocale` 的 rejection 只由 `setLang` 或启动预拉（`.catch`）消费。
- 新增 3 例（`lib/i18n-lazy.test.js` 8 → **11 例**，全过）：en 在途再点 zh（en 到货后界面仍 zh、`loadedLocales` 仍缓存 en）、连点 en→zh→en（最后一次生效）、把 `i18n-en.js` mock 成加载抛错 + `process.on('unhandledRejection')` 监听 → **0 次未处理拒绝**、语言/偏好不变、`console.warn` 命中。

### 17.3 上传队列卸载清理（核对，未改）

- `createUploadQueue`（`lib/workspace-upload-queue.svelte.js`）没有 `destroy`；`WorkspaceFileManager.onDestroy`（:1044）收的是 `preview.destroy()` + 5 个兜底定时器，**不含队列**。
- HEAD 对照：`git show HEAD:...WorkspaceFileManager.svelte | grep -c onDestroy` = **0** —— 拆分前队列就在组件里、卸载同样不停。R3 的拆分没有新增泄漏，也没有把「卸载即中止」改成别的语义；在途上传会跑完并落地，是既有行为。要改成「关面板即 abort」属于产品决定（会中断用户正在传的文件），本轮按「不扩功能」不动。
- 未处理异常核对（逐条读实现）：`startTask` / `uploadPendingChunks` / `healMissingChunks` / `recoverCompletedUpload` / `resume` / `cancel` 里每条 await 链都在 `try/catch` 内，`onLanded`（会调组件的 `loadFiles` / `refreshTreeNodeChildren`）也被 await 在 try 里；fire-and-forget 的 `runQueue()` / `resume()` 唯一落在 try 外的表达式是 `getApi()`（组件里就是 `() => wsApi`）和纯字符串谓词 `isAllowedArea` / `currentDirPath` / `hasWorkspaceRoot` → 没有 rejection 出口。`lib/workspace-upload-queue.test.js` 18 例本来就是**脱离组件**跑队列（证明其状态更新不依赖组件生命周期，也不抛）。

### 17.4 历史缺席的 5 个测试文件：当前都在、都执行

`api.frameCursor.test.js`(8) + `api.pageVisibility.test.js`(7) + `imageZoom.test.js`(6) + `stream-tool-placement.test.js`(8) + `voice-insert.test.js`(14)，在独立安装环境里单独跑：**5 files / 43 例全部通过（exit 0）**，43 正好等于 §16.3 里 996 → 953 的缺口。历史缺席的原因仍不作归因：本轮开工时工作树有 134+ 条改动/未跟踪条目，任务全程未 commit / stash / reset，无法证明是谁在何时移动了它们（不写成「用户操作」）。

### 17.5 最终全部 JS 产物尺寸（三口径分开标记）

> ⚠ **口径提醒**：这里的「9 个 chunk」形态（管理页 + en 字典懒加载）已在 R5（§18）撤销，
> 现在正式 `web/dist/assets` 只有 3 个 JS/CSS 资产。跨轮比较**只认 raw**：同一个
> `xterm-DK_G_1gt.js`（内容不变）本轮 `gzip -9 -c` 量到 83,949，而本节记 83,988 —— 差 39 字节
> 属 gzip 工具/参数口径差，说明 gzip 列不可跨轮逐字节对齐。尺寸不是耗时，本节不构成「更快」结论。

**口径**：raw = 文件字节数；gzip = **gzip level 9**。与 §16.5 表可对齐（`xterm` 83,988 逐字节相同）。vite 控制台打印的是 level 6，主 chunk 会多约 1 kB（如本轮 index：vite 打 `557.39 kB │ gzip: 187.47 kB`）。

**A. P0 前总体参考 —— 本轮实测 HEAD `b277292` 干净 checkout**（`git archive HEAD -- web` → 独立 `npm ci`（113 packages）→ `npm run build`，无 `dist` 起步）：

| chunk | raw | gzip9 |
|---|---|---|
| `index-T8dcYe-x.js` | 678,065 | 216,260 |
| `xterm-DK_G_1gt.js` | 334,436 | 83,988 |
| **合计（2 个 JS chunk）** | **1,012,501** | **300,248** |

CSS：`index-D5GG2LvE.css` 161,578 / 24,798。**HEAD 里没有 dompurify**（消毒库是 R1 才加的），所以这条基线不含消毒库。§11 当时记的「678.87 kB / 217.78 kB」是带用户未提交改动的树，与本次 HEAD 实测差 813 字节 —— 两个数都保留，不合并、不改写历史。

**B. P2 前（批 3 收尾，管理页懒加载后）同口径基线 = §16.5 记录值**：全部 JS 1,052,873 raw / 319,900 gzip，index 595,915 / 197,955，xterm 334,436 / 83,988，CSS 107,878 / 18,257。该状态未提交、源码已被后续轮次覆盖，**无法重测**，只作记录值引用。

**C. 本轮 R4 final**（同一 verify 目录，`npm run build`，无 sourcemap；9 个 JS chunk 全列）：

| chunk | raw | gzip9 |
|---|---|---|
| `index-ClCtD3A_.js` | **557,392** | **186,287** ← 最大 chunk（raw 与 gzip 都是它） |
| `xterm-DK_G_1gt.js` | 334,436 | 83,988 |
| `SetupPage-BZuEQ1Xu.js` | 93,913 | 27,270 |
| `i18n-en-CvxKQKat.js` | 39,486 | 13,521 |
| `ToolsPage-D2ZqTbTg.js` | 11,034 | 3,796 |
| `EnvPage-DiSHz27F.js` | 6,299 | 2,276 |
| `AgentsPage-D3rRTrBu.js` | 3,997 | 1,648 |
| `ModelsPage-C5Dp7A0y.js` | 3,872 | 1,583 |
| `PromptsPage-BbIxx5gT.js` | 3,397 | 1,391 |
| **全部 JS 求和（9 chunks）** | **1,053,826** | **321,760**（level 6 求和 = 322,489） |

CSS 求和 160,990 / 28,056，其中 `index-Cec5EFtv.css` 108,354 / 18,348（与 §16.5 R3 记录**逐字节相同** → 本轮没碰样式）。

对照（都标口径，不混用）：

- vs R3 记录（1,053,785 / 321,713）：**+41 raw / +47 gzip9** —— 就是本轮 `setLang` 守卫那 41 字节，其余 chunk 逐字节未变（`xterm` / `SetupPage` / `i18n-en` 这三个连文件内 hash 都一致）。
- vs B（P2 前记录值）：**+953 raw / +1,860 gzip9**。
- vs A（P0 前实测）：**+41,325 raw / +21,512 gzip9**，其中消毒库占 32.9 kB raw（见 D），其余是 6 个懒加载 chunk 的加载样板 + 新 lib 模块 + `NodeContextMenu` / `SidebarDialog` / en 字典 chunk 边界。
- 主 chunk 从 A 的 678,065 → C 的 557,392（−120,673 raw / −29,973 gzip9），但**全部 JS 求和反而涨**：拆分把体积挪出首屏，没减少总量 —— FE-14 只算「首屏显著变小」，不算「总量变小」。

**D. 消毒库（DOMPurify）体积**（用户特别要求，三种量法都给）：

- 交付形态（不拆库）内：主 index chunk 里归属 `node_modules/dompurify` 的 minified 代码 = **32,871 字节**（按 `index-*.js.map` 的生成码列跨度逐段归属；同法：`marked` 39,513、svelte 运行时 51,209、`@xterm/xterm` 332,145、`src/` 566,060）。即消毒库 = 主 chunk 的 5.9%、全部 JS 的 3.1%。
- 单独切出来量（临时 config 把 dompurify / marked 各钉成 chunk，只在验证目录里跑，仓库配置未动）：`sanitize-*.js` **32,015 raw / 12,352 gzip9**；对照 `markdown-*.js` 39,673 / 12,085；该切法总产物 1,053,058 / 321,982，与交付形态（1,053,826 / 321,760）持平 → 切库本身不增体积。
- 库自身文件：`purify.es.mjs` 89,068 raw / 23,360 gzip9（打包真正消费的 ESM 入口，未压缩形态）、`purify.min.js` 31,296 / 12,404（官方压缩版，与我方 32,015 同量级）。
- 一个诚实的限制：整包 gzip **不能**按包线性拆分（同一 gzip 流共享字典），所以「消毒库给整包 gzip 加了 12,352」只能按「单独切出去」这一口径给，不能声称是整包的精确增量。

### 17.6 构建 / 安装告警（本轮实测）

- `npm run build`（修复后，干净目录）：exit 0，仍带 `(!) Some chunks are larger than 500 kB after minification` —— 最大 chunk 557,392 > 500,000，即 FE-14 未关项；另有一条 `(!) outDir … is not inside project root and will not be emptied`（只在独立 outDir 那次出现，vite 自身行为）。
- `npm run lint`（`eslint . --max-warnings=36`）：exit **0**，0 error / **36 warning**，全部 `svelte/require-each-key`（棘轮不许上升）。
- `npm ci`（本轮独立安装，205 packages）：exit 0；`npm audit` **6 条**（3 moderate / 3 high）：`@vitest/mocker`、`devalue`、`svelte`、`undici`、`vite` —— 都在测试/构建链与 svelte 自身，**`dompurify` / `marked` / `@xterm/*` 无公告**。HEAD 基线的 `npm ci` 是 10 条（3 moderate / 7 high），R2 删掉 `pnpm` 与 `github:sveltejs/vite-plugin-svelte` 后降到 6 条。未跑 `npm audit fix`（会改锁文件、不在本轮范围）。
- `npm ci` 另有 `npm warn install-scripts`：`esbuild@0.25.12` 的 postinstall 未被放行（本机 npm 11.19 的策略），构建仍 exit 0（平台二进制由可选依赖 `@esbuild/linux-x64` 提供）。**版本口径**：本机 node 24.13.0 / npm 11.19.0；CI 用 node 20（npm 10）—— 本轮未在 node 20 上重跑。

### 17.7 测试（独立安装环境）

- `npm test`（与 CI 完全同一条脚本，默认 workers=28）：exit **1**，但**不是用例失败**：`Tests 906 passed (906)`，另有 **22 条** `Error: [vitest-pool]: Failed to start forks worker … Caused by: Timeout waiting for worker to respond` —— 22 个测试文件的 worker 没起来（28 核容器上 fork 起不来），这些文件根本没执行到。
- 干净复跑：`npx vitest run --maxWorkers=2`（同一目录、同一 `node_modules`）：exit **0**，**95 个测试文件 / 1,129 例全部通过**，无 failed / skipped / 无 `Unhandled Errors` 段，耗时 892.87 s。逐条对上账：R3 收尾是 94 文件 / 1,122 例，本轮 +1 文件（`src/buildVersionPlugin.test.js` 4 例）、`src/lib/i18n-lazy.test.js` 8 → 11 例 → 1,122 + 4 + 3 = **1,129**。日志里能看到本轮新增/相关的文件都在跑：`buildVersionPlugin`(4) / `i18n-lazy`(11) / `workspace-upload-queue`(18) / 历史缺席的 5 个文件（43 例）。
- 因此「默认 workers 那次 exit 1」是这台 28 核容器起不来 fork（22 个文件的 worker 超时，用例一条都没跑），不是代码问题；同一份产物在 `--maxWorkers=2` 下 95/95 全过。CI（GitHub ubuntu-latest，4 核）按默认 workers 跑，本轮未在 node 20 镜像上重跑。

### 17.8 本轮改动清单（不含前面 R1–R3）

- 改：`web/vite.config.js`（插件外移 + 不再用 `__dirname` 定位产物）、`web/src/lib/i18n.svelte.js`（`requestedLang` 守卫，+9 行含注释）、`web/src/lib/i18n-lazy.test.js`（+3 例）。
- 新增：`web/build-version-plugin.mjs`、`web/src/buildVersionPlugin.test.js`（4 例）。
- `git diff --check`：exit 0、0 行输出（本轮无需修空白）；`git diff --cached --check` 同样 0（本轮无暂存）。新增/改动文件逐个 `git diff --check --no-index /dev/null <file>` 也无 whitespace 错误。

### 17.9 真实未验证 / 有意保留

- 没有真实浏览器验证：语言竞态、上传队列、scoped CSS 迁移都停在 jsdom / 源码 / 产物层面。
- 上传队列卸载不中止 = 既有语义（与 HEAD 一致），本轮未改、也没有浏览器端实测「卸载后继续传完」。
- 36 条 `svelte/require-each-key` warning、`>500 kB` chunk 警告保留为基线。
- B 口径（批 3 收尾）无法重测，引用 §16.5 记录值；node 20 镜像未重跑。
- 默认 workers 的 `npm test` 在这台容器上会 worker 超时（环境问题，非代码），已在 17.7 记录两种跑法的结果。

### 17.10 临时目录处理

- 本轮新建的 `/cc/tmp/fe-final/`（`verify/`、`baseline-head/`、`dist-*`、各日志）在验收完成后删除。
- `/cc/tmp/b1`、`/cc/tmp/p1`、`/cc/tmp/p1-final` 是**其它任务**（后端 context_manager / server / pytest 那条线：`cm_before_introspect.py`、`P1_STATUS.md`、`full_regression.log` 等）的目录，不属于本前端审计任务（本任务早前的是 `frontend-audit/`、`fe-batch1..4/`，已在 R3 按指示删除）→ **保留、未触碰**。
- `/tmp` 下的用户备份（`App.svelte.bak`、`ChatPage.bak`、`Sidebar.svelte.bak`、`api.js.bak`、`api.js.bak2` 等）未触碰。
- 仓库 `web/dist`、`web/node_modules` 未被本轮验证写入（`web/dist` md5/mtime 见 17.1）。

---

## 18. 撤销轮 R5：路由/词典懒加载退回静态 import（2026-12-07 · 工作树 `b277292` + 用户未提交改动之上）

用户要求原样：以前只有 `index` JS + `index` CSS + `xterm` JS 三个前端资产，现在碎成 16 个；**必须有实际性能证据才可采用，否则退回**。本任务在整轮里能拿到的只有产物尺寸（raw / gzip），从未拿到浏览器侧的网络请求数、传输耗时或渲染耗时 A/B；尺寸只是尺寸指标。因此这一轮**不做新的性能实验**，按用户已授权的选项退回新增的懒加载形态，并把此前对 FE-14 的「首屏优化」采用结论明确撤销。

约束照旧：只动 `web/`；不 commit / stash / reset / 整文件 checkout；不部署、不重启服务；后端 `runtime/`、`tests/`、`tui/` 的改动是用户既有的未提交内容，本轮未读未写（只在验证目录里**只读复制**了 `runtime/session_manager.py`，供 `lib/session-flags.test.js` 的前后端对照用）。开工前核对过并发：`find web/src -newermt '-60 minutes'` 只有本轮自己写的 6 个文件，无其它会话写入痕迹。

### 18.1 撤销的判定依据（写清楚，不模糊）

- **撤销什么**：本任务在批 3 / R3 引入的两处懒加载 —— ① 6 个管理页（Models/Tools/Prompts/Agents/Env/Setup）从 `App.svelte` 的静态 import 改成路由级 `import()` + `LazyRoute.svelte` + `lib/route-loader.js`；② `en` 字典从打进主包改成 `i18n.svelte.js` 里的 `LOCALE_LOADERS` 动态 import（含 `preloadLocale()` / `loadedLocales()` / `requestedLang` 竞态守卫 / 启动预拉）。
- **为什么撤**：采用它需要的证据是「加载更快」（浏览器侧网络/耗时），实际只有产物尺寸。拆包把体积挪出首屏，同时增加请求数与往返、给每个页面 chunk 加一层加载样板 —— 净收益/净损失**必须实测**才知道，而这台机器没有浏览器。既然没有证据，就按用户的默认选择退回，而不是用 gzip 字节数推断快慢。
- **明确撤回的旧结论**：§16.5 与 §17.5 里「主 chunk 678.07 kB → 557.39 kB」「首屏显著变小」这类说法**只保留为尺寸记录**，不再作为「首屏优化已采用」的依据（已在两处标题下加 ⚠ 标注）。FE-14 在 §10 P2 的状态改为「已撤销、未结案」，重做前提是先给出实测加载证据。
- **不撤销的**：消毒管道（`lib/sanitize.js`、`{@html}` 逐点豁免 + ESLint 规则）、生命周期/销毁修复、结构与职责提取（`workspace-upload-queue` / `workspace-preview` / `stream-tool-frames` / `stream-tool-messages` / `NodeContextMenu` / `SidebarDialog`）、i18n 补键（`send` / `splitView` / `unifiedView` 与 zh≡en 键集守卫）、CI 前端 job、ESLint 接入、`buildVersionPlugin` 的 outDir 修复（`build-version-plugin.mjs` + 4 例守卫）。xterm 的 `manualChunks` 与在线 CDN 加载（`lib/cdn-loader.js`）也**未动** —— 没有为了「少几个 chunk」把 xterm 全量 inline 进主包。

### 18.2 撤销清单（精确到文件与动作）

| 文件 | 动作 | 说明 |
|---|---|---|
| `web/src/App.svelte` | 改回 | 6 个管理页恢复**静态 import** + 原 `{#if currentPath === …}` 链（与 HEAD `b277292` 同构）。保留的差别只有：不再 import 未使用的 `router`（HEAD 里就是死 import，ESLint `no-unused-vars` 会报 error），加了一段「为什么这里是静态 import」的注释。**ChatPage 常驻挂载 + `display: contents/none` 显隐未动**（审计 Q7 的不变量）。 |
| `web/src/lib/i18n.svelte.js` | 改回 | 恢复同步契约：`import zh / import en` 都是静态、`t()` 语义不变（当前语言 → 回落 zh → 回落键名）、`setLang()` 同步赋值 + 写 localStorage。删除 `LOCALE_LOADERS` / `preloadLocale()` / `loadedLocales()` / `requestedLang` 守卫 / 启动预拉。未知 code 的语义也回到 HEAD：允许设进去，`t()` 回落基础字典（不是新增校验）。134 行 → **59 行**。 |
| `web/src/lib/i18n-zh.js` / `i18n-en.js` | 保留拆分、改注释 | 按用户允许**保留已拆的两份字典文件**（可读性 + `i18n-keys.test.js` 按文件比较键集），但语义改回「静态 import」。删掉只服务 `LazyRoute` 的 3 个键：`pageLoadFailed` / `pageLoadFailedHint` / `pageLoadRetry`（zh、en 同步删，键集仍完全一致：各 **747** 键，删前各 750）。 |
| `web/src/components/LazyRoute.svelte` | 删 | 懒加载 UI 专用组件（loading / 失败重试 / 回访命中缓存 / 丢弃晚到模块），撤销后零消费者。 |
| `web/src/components/LazyRoute.test.js` | 删 | 5 例，全部断言上述已不存在的机制。 |
| `web/src/lib/route-loader.js` / `route-loader.test.js` | 删 | 加载器（缓存 / 并发去重 / 失败可重试）+ 5 例，随机制一起消失。 |
| `web/src/__test_harness__/LazyRouteHarness.svelte`、`LazyPageA.svelte`、`LazyPageB.svelte` | 删 | 只被 `LazyRoute.test.js` 引用的 fixture。**`AppLogoStoreHarness.svelte` 保留**（`MessageList.appLogoStore.test.js` 在用）。 |
| `web/src/lib/i18n-lazy.test.js` | 删 → 改写 | 11 例，主体是「字典在途 / 缓存 / 加载失败 / 连点竞态」，同步契约下这些窗口不存在。改写为 `lib/i18n-switch.test.js`（10 例），逐条对应见 18.6。 |
| `web/src/lib/i18n-switch.test.js` | 新增 | 10 例：恢复后的**同步**语言切换契约 + 缺键/插值 + LANGS 每个语言都有字典 + 首帧即偏好语言 + `setLang` 不返回 promise。 |
| `web/src/lib/i18n-keys.test.js` | 改（**仅注释**） | 原注释写「zh 基础 + en 按需动态 import」，撤销后不成立；用例不增删（当前 4 例） |
| `web/src/appRouteContract.test.js` | 新增 | 6 例：恢复形态守卫（静态 import、无 `import()`、ChatPage 在 `{#if}` 之外、6 条路由都有静态分支、被撤销件不存在且 src 零引用）。 |

**零消费者核对（删前逐条 grep，删后再扫一遍）**：
`LazyRoute|route-loader|createRouteLoader` → 只命中 `App.svelte`（本轮改回）+ 这些文件自身 + 专用 fixture；
`preloadLocale|loadedLocales` → 只命中 `i18n.svelte.js` 与 `i18n-lazy.test.js`；
`pageLoadFailed|pageLoadFailedHint|pageLoadRetry` → 只命中 `LazyRoute.svelte` + 两份字典；
fixture → 只被 `LazyRoute.test.js` 引用。删完后按标识符再扫 `web/src` 全量（剥注释后）= **0 命中**，并由 `appRouteContract.test.js` 钉住。
**没有机械删除任何原有测试**：`i18n-keys.test.js`(4)、`label-session-contract.test.js`(10)、`ChatPage.streamResync.test.js`(5) 仍按字典文件读取，本轮未改其语义，实测全过（见 18.6）。

### 18.3 正式产物：`web/dist` 恢复成「3 个 JS/CSS 资产」

`npm run build`（仓库 `web/`，2026-12-07 07:28，**vite 6.4.1 / 273 modules transformed / built in 12.03 s**，无 sourcemap）：

| 资产（`web/dist/assets/`） | raw | `gzip -9 -c` |
|---|---|---|
| `index-D7c0aeC4.js` | **714,608** | 231,023 |
| `xterm-DK_G_1gt.js` | 334,436 | 83,949 |
| `index-KkoiwMnF.css` | **160,325** | 24,895 |
| **assets 合计：3 个文件**（2 JS + 1 CSS） | 1,209,369 | — |

`web/dist` 其余（不算资产）：`index.html` 370 B、`logo.svg` 2,413 B、**`build_version` = `261207_072843`**（新戳，runtime 的 `frontend_build_version` 取的就是这个目录里最新 mtime，已核对能读到非空戳）。vite 控制台另给 level-6 gzip：index JS 232.39 kB、CSS 25.05 kB、xterm 84.81 kB。

撤销前那一次 dist（`build_version` `261207_070503`）`assets/` 恰好 **16** 个：`index-ClCtD3A_.js` 557,392 / `xterm-DK_G_1gt.js` 334,436 / `SetupPage-BZuEQ1Xu.js` 93,913 / `i18n-en-CvxKQKat.js` 39,486 / `ToolsPage-D2ZqTbTg.js` 11,034 / `EnvPage-DiSHz27F.js` 6,299 / `AgentsPage-D3rRTrBu.js` 3,997 / `ModelsPage-C5Dp7A0y.js` 3,872 / `PromptsPage-BbIxx5gT.js` 3,397 + 7 份 CSS（`index-Cec5EFtv.css` 108,354、`SetupPage-D2jBBfOW.css` 37,898、`ToolsPage-C2u6Xc5D.css` 5,426、`EnvPage-D87MjQ_a.css` 3,059、`AgentsPage-D1LHYfP-.css` 2,387、`PromptsPage-CY8me6N1.css` 2,346、`ModelsPage-CbeY7iGn.css` 1,520）。

引用完整性核对（都是命令输出）：
- `index.html` 只引用 `/assets/index-D7c0aeC4.js` 与 `/assets/index-KkoiwMnF.css`，两个文件都在；
- 主 bundle 里出现的**唯一** chunk URL 字面量是 `xterm-DK_G_1gt.js`（在 `Terminal.svelte` 的 `onMount` 动态 import，原有行为，存在）；没有其它 `*.js` / `*.css` chunk 引用残留（KaTeX / mermaid / pdfjs / docx-preview 仍走原有 CDN，本轮未动）；
- 16 → 3：6 个页面的 JS/CSS 与 en 字典 chunk 重新并入 `index` JS/CSS。

算术（**只比 raw**）：全部 JS `1,053,826 → 1,049,044`（−4,782）；`index` JS `557,392 → 714,608`（**+157,216**）；CSS 求和 `160,990 → 160,325`（−665，被撤销的 `LazyRoute.svelte` scoped 样式块源码 955 字节，同一量级但不是逐字节等式）。这三个方向相反的数都是**尺寸**，本轮不把它们解释成「变快」或「变慢」。

### 18.4 构建告警（保留，不掩盖）

- `(!) Some chunks are larger than 500 kB after minification` 仍在：最大 chunk 714,608 > 500,000。这条以前被记作「FE-14 未结案」，现在的口径是：**FE-14 已按用户决定撤销拆包形态，主包体积只作为尺寸事实保留**，不以拆包方式处理。
- `npm run lint`（`eslint . --max-warnings=36`）：exit **0**，**0 error / 35 warning**（全部 `svelte/require-each-key`）。以前是 36 条，唯一减少的一条来自被撤销的 fixture `src/__test_harness__/LazyRouteHarness.svelte` 里那个缺 key 的 `{#each}` —— 不是代码质量变化；`--max-warnings` 与 `eslint.config.js` 都未放宽也未收紧。
- `vite build` 模块数 273（拆包形态那一次是 276）。

### 18.5 验证（独立 `npm ci` 目录 + 仓库本地）

验证目录 `/cc/tmp/fe-revert/verify/`，布局仿仓库根：`verify/web/{src,public,index.html,package.json,package-lock.json,vite.config.js,eslint.config.js,build-version-plugin.mjs}` + `verify/runtime/session_manager.py`（只读副本，`lib/session-flags.test.js` 需要）。复制后 `diff -rq`（排除 `node_modules`/`dist`）与仓库**完全一致**，测试跑完后再次 `diff -rq` 仍一致。

| 命令 | 结果 |
|---|---|
| `npm ci --prefer-offline` | added **205** packages，exit 0；`npm warn install-scripts`（`esbuild@0.25.12` postinstall 未放行，本机 npm 11.19 策略）不影响构建/测试；**未新增任何第三方运行期依赖**，`package.json` / `package-lock.json` 本轮未改 |
| `npx vitest run --maxWorkers=2`（全套） | exit 0：**94 个测试文件 / 1,124 例全部通过**，912.78 s；日志里 `FAIL` / `failed` / `Unhandled Errors` 计数 **0**，无 skipped |
| `npm run lint` | exit 0，0 error / 35 warning（见 18.4） |
| `npm run build`（仓库 `web/`） | exit 0，273 modules，dist 见 18.3（**本轮按用户要求正式写入 `web/dist`**，与 §17.1「未写入」的记录不同，那是上一轮的口径） |

仓库本地（`web/node_modules` 缺 ESLint 系依赖，但有 vite/vitest）跑的**定向**批次，先于全套：
- `appRouteContract`(6) + `i18n-keys`(4) + `i18n-switch`(10) = **20 例全过**；
- i18n 消费方 8 个文件 **70 例全过**：`AskUserDialog`(11)、`MessageList.historyFold`(16)、`CompressionMarker`(10)、`VoiceInput`(12)、`ToolCallTestPage`(3)、`ChatInput`(3)、`ChatPage.streamResync`(5)、`label-session-contract`(10)；
- 生命周期 / 终端侧本轮没有改动，但撤销后又单独定向跑过一批：`ChatPage.terminalDestroy` /
  `terminalOpen` / `terminalRestore`、`Sidebar.localTerminal`、`session-terminal`、`terminalChain`、
  `terminals-mux` → **7 files / 48 例全过**（73.61 s，仓库本地 `node_modules`）。
- 生命周期侧未改，但随全套一起跑过：`ChatPage.terminalDestroy`、`workspace-upload-queue`、`workspace-preview`、`paused-reactivity` 等。

### 18.6 测试用例减少的原因（1,129 → 1,124，−5）

删除 21 例（三件懒加载专用件）+ 新增 16 例（两份恢复形态守卫）= **−5**，与实跑的 1,124 对上（R4 收尾是 95 文件 / 1,129 例；本轮 94 文件：−3 文件 +2 文件）。

| 被撤销的断言（懒加载形态） | 恢复后的对应 |
|---|---|
| `route-loader.test.js`：加载一次并缓存 / 并发去重 / 失败不缓存可重试 / 路由互不污染 / 未知路径（5） | 机制本身不存在了（静态 import 无加载器）。**不虚构替代**；由 `appRouteContract` 的「静态 import、无 `import()`、被撤销件零引用」两条守住形态不回潮。 |
| `LazyRoute.test.js`：先转圈再出页面 / 回访不再请求 / 失败可重试 / 晚到模块被丢弃 / 卸载中途无害（5） | 无「转圈」阶段。页面渲染条件由 `appRouteContract` 的「每条路由都有静态分支」「ChatPage 在 `{#if}` 之外」两条源码契约钉住；聊天页生命周期仍由 `ChatPage.*.test.js` 覆盖。 |
| `i18n-lazy.test.js`：字典在途时 `t()` 仍是旧语言 / 到位后原子切换 / 缓存后第二次同步 / 连点 en→zh→en 最后一次生效 / 未知 locale 保持旧语言 / chunk 加载失败不产生 unhandledRejection / 拆文件后键集一致（11） | `i18n-switch.test.js` 10 例逐条改写：默认 zh 同步可用、`setLang('en')` 不等 promise 立刻英文、来回切同步、偏好写 localStorage、缺键返回键名 + 插值、LANGS 每个语言都有字典且文案互不相同、未知 code 回落基础字典（HEAD 语义）、首帧即偏好语言（替代「后台预拉 + 不闪烁」）、`setLang` 返回值不是 thenable（替代「不 await 也不会 unhandledRejection」）、两份字典键集一致（底线兜底）。 |

### 18.7 本轮真实未验证 / 剩余限制

- **没有任何浏览器实测**：撤销后加载是快是慢**未知**；16 → 3 只是恢复资产布局。本轮明确不声称加载更快，也不声称更慢。
- `ChatPage` 常驻的运行时行为未做整壳挂载验证（`App.svelte` 挂 3,500 行 ChatPage + 终端/SSE 替身代价太高）；本轮以源码契约 + `ChatPage.*.test.js` 覆盖，与撤销前同一口径。
- 字典仍拆两个文件但静态 import；`setLang('未知 code')` 沿用 HEAD 语义（可设进去、`t()` 回落 zh），本轮只恢复、不加新校验。
- 未 commit、未部署、未重启服务；`web/dist` 已按用户要求更新为 `261207_072843`，**线上生效仍要走用户自己的更新路径**。
- 全套只在这台 28 核容器以 `--maxWorkers=2` 跑过（默认 workers 会 fork 超时，见 §17.7，环境问题非代码）；node 20 镜像（CI 用的那个）未重跑。
- 36→35 的 lint warning 变化只来自被撤销的 fixture，`--max-warnings=36` 未调整。

### 18.8 临时目录处理

本轮自建 `/cc/tmp/fe-revert/`（`verify/`、`removed/` 里保存被撤销文件的副本直到核对完、`vitest-full.log`、`lint.log`）在报告写完后删除。其它任务的 `/cc/tmp` 目录（`b1`、`p1`、`p1-final` 等后端线）与 `/tmp` 下的用户备份（`App.svelte.bak` 等）**未触碰**。
