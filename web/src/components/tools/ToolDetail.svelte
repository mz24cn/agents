<script>
  import { t } from '../../lib/i18n.svelte.js'
  import { highlight } from '../../lib/highlight.js'
  let { tool, onClose, onTestCall = null } = $props()

  let parametersJson = $derived(JSON.stringify(tool.parameters, null, 2))
  let parametersHighlighted = $derived(highlight(parametersJson, 'json'))
  // 调用测试入口放在详情面板头部（关闭按钮之前）：必须先看过工具详情才能发起调用。
  // skill 工具只是把 SKILL.md 读入上下文、没有真实调用，不显示入口。
  let canTestCall = $derived(tool.tool_type === 'function' || tool.tool_type === 'mcp')
</script>

<div class="tool-detail">
  <div class="detail-header">
    <h3>{t('toolDetail')}</h3>
    <div class="header-actions">
      {#if canTestCall && onTestCall}
        <button class="btn btn-test" onclick={() => onTestCall(tool)}>{t('toolTestButton')}</button>
      {/if}
      <button class="btn btn-close" onclick={onClose}>{t('close')}</button>
    </div>
  </div>

  <div class="detail-body">
    <div class="detail-row">
      <span class="detail-label">{t('toolId')}</span>
      <span class="detail-value">{tool.tool_id}</span>
    </div>
    <div class="detail-row">
      <span class="detail-label">{t('toolName')}</span>
      <span class="detail-value">{tool.name}</span>
    </div>
    <div class="detail-row">
      <span class="detail-label">{t('toolType')}</span>
      <span class="detail-value">
        {tool.tool_type}
        {#if tool.tool_type === 'client_side'}<span class="badge-client">CLIENT</span>{/if}
        {#if tool.builtin}<span class="badge-builtin">{t('builtin')}</span>{/if}
      </span>
    </div>
    {#if tool.tool_type === 'client_side'}
      <div class="detail-row">
        <span class="detail-label">{t('clientSideTools')}</span>
        <span class="detail-value">{t('clientSideHint')}</span>
      </div>
    {/if}
    <div class="detail-row">
      <span class="detail-label">{t('toolDescription')}</span>
      <span class="detail-value">{tool.description}</span>
    </div>
    <div class="detail-row">
      <span class="detail-label">Parameters (JSON Schema)</span>
      <!-- eslint-disable-next-line svelte/no-at-html-tags --><!-- 已核实消毒/构造：parametersHighlighted = highlight(parametersJson, 'json')：先 escapeHtml -->
      <pre class="detail-json"><code>{@html parametersHighlighted}</code></pre>
    </div>
    {#if tool.tool_type === 'function' && tool.function_file_path}
      <div class="detail-row">
        <span class="detail-label">{t('functionFilePath')}</span>
        <span class="detail-value">{tool.function_file_path}</span>
      </div>
    {/if}
    {#if tool.tool_type === 'function' && tool.function_name}
      <div class="detail-row">
        <span class="detail-label">{t('functionName')}</span>
        <span class="detail-value">{tool.function_name}</span>
      </div>
    {/if}
  </div>
</div>

<style>
  .tool-detail { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 24px; margin-bottom: 20px; }
  .detail-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; }
  h3 { margin: 0; color: var(--text); }
  .header-actions { display: flex; align-items: center; gap: 8px; }
  .btn-test { padding: 6px 16px; border-radius: 6px; border: none; background: var(--primary, #4a9eff); color: #fff; cursor: pointer; font-size: 0.85rem; }
  .btn-test:hover { opacity: 0.85; }
  .btn-close { padding: 6px 16px; border-radius: 6px; border: 1px solid var(--border); background: var(--bg-secondary); color: var(--text); cursor: pointer; font-size: 0.85rem; }
  .btn-close:hover { opacity: 0.8; }
  .badge-client { display: inline-block; font-size: 0.7rem; padding: 1px 6px; border-radius: 4px; font-weight: 700; background: #7c3aed22; color: #7c3aed; margin-left: 6px; }
  .badge-builtin { display: inline-block; font-size: 0.7rem; padding: 1px 6px; border-radius: 4px; font-weight: 700; background: #16a34a22; color: #16a34a; margin-left: 6px; }
  .detail-body { display: flex; flex-direction: column; gap: 12px; }
  .detail-row { display: flex; flex-direction: column; gap: 4px; }
  .detail-label { font-size: 0.85rem; color: var(--text-secondary); font-weight: 600; }
  .detail-value { font-size: 0.9rem; color: var(--text); }
  .detail-json { background: var(--bg-secondary); border: 1px solid var(--border); border-radius: 6px; padding: 12px; font-family: 'Fira Code', 'Consolas', monospace; font-size: 0.85rem; color: var(--text); overflow-x: auto; margin: 0; white-space: pre-wrap; word-break: break-word; }
  .detail-json code { font-family: inherit; font-size: inherit; background: none; padding: 0; }
  /* Syntax colors - dark theme */
  .detail-json :global(.hl-key)     { color: #82aaff; }
  .detail-json :global(.hl-string)  { color: #c3e88d; }
  .detail-json :global(.hl-number)  { color: #f78c6c; }
  .detail-json :global(.hl-boolean) { color: #ff5874; }
  .detail-json :global(.hl-null)    { color: #ff5874; }
  /* Syntax colors - light theme */
  :root[data-theme="light"] .detail-json :global(.hl-key)     { color: #1d4ed8; }
  :root[data-theme="light"] .detail-json :global(.hl-string)  { color: #16a34a; }
  :root[data-theme="light"] .detail-json :global(.hl-number)  { color: #c2410c; }
  :root[data-theme="light"] .detail-json :global(.hl-boolean) { color: #dc2626; }
  :root[data-theme="light"] .detail-json :global(.hl-null)    { color: #dc2626; }
</style>
