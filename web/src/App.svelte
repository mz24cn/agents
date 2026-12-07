<script>
  import { parseRoute } from './lib/router.svelte.js'
  import Layout from './components/Layout.svelte'
  import ChatPage from './components/chat/ChatPage.svelte'
  import ModelsPage from './components/models/ModelsPage.svelte'
  import ToolsPage from './components/tools/ToolsPage.svelte'
  import PromptsPage from './components/prompts/PromptsPage.svelte'
  import AgentsPage from './components/agents/AgentsPage.svelte'
  import EnvPage from './components/env/EnvPage.svelte'
  import SetupPage from './components/setup/SetupPage.svelte'
  import AuthDialog from './components/AuthDialog.svelte'

  // 这里**故意不用** `import()`：曾经把 6 个管理页改成路由级动态 import（拆出各自的
  // JS/CSS chunk），但没有浏览器侧的网络/耗时 A/B 证据能证明首屏变快 —— 产物尺寸只是
  // 尺寸指标，不等于性能。用户据此要求退回，见 docs/frontend-codebase-audit-2026-12.md §18。
  // 若将来要重新做，前提是给出实测加载证据，而不是 gzip 字节数。
  // 边界不变（审计 Q7 的常量）：ChatPage 始终挂载、只用 CSS 显隐，切页不卸载它，
  // 所以流式推理、会话与终端状态不受切页影响。
  let currentPath = $derived(parseRoute().path)
  let isChatActive = $derived(currentPath === '#/chat' || !['#/models', '#/tools', '#/prompts', '#/agents', '#/env', '#/setup'].includes(currentPath))
</script>

<Layout>
  <!-- ChatPage 始终挂载，通过 CSS 显隐，确保页面切换不影响流式推理 -->
  <div style="display: {isChatActive ? 'contents' : 'none'}">
    <ChatPage />
  </div>
  {#if !isChatActive}
    {#if currentPath === '#/models'}
      <ModelsPage />
    {:else if currentPath === '#/tools'}
      <ToolsPage />
    {:else if currentPath === '#/prompts'}
      <PromptsPage />
    {:else if currentPath === '#/agents'}
      <AgentsPage />
    {:else if currentPath === '#/env'}
      <EnvPage />
    {:else if currentPath === '#/setup'}
      <SetupPage />
    {/if}
  {/if}
</Layout>
<AuthDialog />
