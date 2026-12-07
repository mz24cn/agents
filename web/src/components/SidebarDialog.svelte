<!--
  侧栏节点对话框外壳（审计 §8「组件化」条：ModalDialog 部分 / R2 §15.4）。

  「标签重命名」和「新建/编辑子终端」两个对话框在拆分前是两段几乎逐字重复的 markup：
  遮罩 + 真 dialog（role/aria-modal/tabindex/防冒泡 click）+ 标题 + 错误行 +
  「取消 / 确定」按钮。共用部分抽到这里，字段（一个还是两个输入框、占位符、
  Enter/Escape 走哪个提交函数）留在调用方，用 snippet 传入。

  类名与结构保持拆分前一致：`.terminal-layer-backdrop` / `-dialog` / `-title` /
  `-error` / `-actions` / `-btn`（`.primary` 变体）。这些 scoped 规则随之搬到本文件；
  `.terminal-layer-field` / `-field input` / `-hint` 留在 Sidebar —— 那两段 markup
  是在 Sidebar 里写的 snippet，scoped CSS 按「markup 写在哪个文件」生效，搬走就丢样式。
-->
<script>
  import { t } from '../lib/i18n.svelte.js'

  let {
    title = '',
    busy = false,
    error = '',
    confirmDisabled = false,
    onClose,
    onSubmit,
    children,
  } = $props()
</script>

<!-- 遮罩只承担「点外面关掉」；面板是真 dialog，补 tabindex 让它可被程序聚焦，
     面板上的 click 同样只是防冒泡守卫（键盘走输入框里的 Escape）。 -->
<div class="terminal-layer-backdrop" role="presentation" onclick={onClose}>
  <!-- svelte-ignore a11y_click_events_have_key_events -->
  <div class="terminal-layer-dialog" role="dialog" aria-modal="true" tabindex="-1" onclick={(e) => e.stopPropagation()}>
    <div class="terminal-layer-title">{title}</div>
    {@render children?.()}
    {#if error}
      <div class="terminal-layer-error">{error}</div>
    {/if}
    <div class="terminal-layer-actions">
      <button class="terminal-layer-btn" onclick={onClose} disabled={busy}>{t('cancel')}</button>
      <button class="terminal-layer-btn primary" onclick={onSubmit} disabled={busy || confirmDisabled}>{t('confirm')}</button>
    </div>
  </div>
</div>

<style>
  /* 以下规则与拆分前 Sidebar.svelte 里对应的那几条逐字相同（只是换了宿主文件） */
  .terminal-layer-backdrop {
    position: fixed;
    inset: 0;
    z-index: 1300;
    background: rgba(0, 0, 0, 0.4);
    display: flex;
    align-items: center;
    justify-content: center;
  }
  .terminal-layer-dialog {
    width: min(460px, calc(100vw - 40px));
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
    box-shadow: 0 12px 40px rgba(0, 0, 0, 0.35);
  }
  .terminal-layer-title { font-weight: 600; color: var(--text); font-size: 0.95rem; }
  .terminal-layer-error { color: #c0392b; font-size: 0.8rem; }
  .terminal-layer-actions { display: flex; justify-content: flex-end; gap: 8px; }
  .terminal-layer-btn {
    padding: 7px 14px;
    border: 1px solid var(--border);
    border-radius: 6px;
    background: transparent;
    color: var(--text-secondary);
    font-size: 0.82rem;
    cursor: pointer;
  }
  .terminal-layer-btn.primary { background: var(--primary); border-color: var(--primary); color: #fff; }
  .terminal-layer-btn:disabled { opacity: 0.6; cursor: default; }
</style>
