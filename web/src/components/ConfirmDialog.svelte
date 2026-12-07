<script>
  import { t } from '../lib/i18n.svelte.js'
  let {
    open,
    title,
    message = '',
    confirmText = t('confirm'),
    cancelText = t('cancel'),
    closeText = '',
    customText = '',
    onCustom = null,
    onConfirm,
    onCancel,
    hideCancel = false,
    // Body content for dialogs that need more than a title + message (e.g. the
    // AskUser question with its option list); rendered above the action row.
    children = undefined,
    // Some dialogs own their own actions (AskUser's options *are* the buttons).
    hideActions = false,
    // Escape is the cancel gesture; dialogs whose cancel path is not a plain
    // "dismiss" can point it at their own handler.
    onEscape = undefined,
  } = $props()

  $effect(() => {
    if (!open) return
    const handler = (e) => {
      if (e.key === 'Escape') (onEscape ? onEscape() : onCancel())
    }
    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  })
</script>

{#if open}
  <!-- 遮罩本身只是「点外面 = 取消」的命中区，语义上无内容 → 明确标注 presentation。
       面板自身是真 dialog：补 role/aria-modal/aria-label 与可编程聚焦（tabindex=-1），
       这样 Esc/按钮焦点循环有落点，读屏也能报出标题。 -->
  <div class="overlay" role="presentation" onclick={onCancel}>
    <!-- Clicking inside the panel must not close it; Escape and the buttons do. -->
    <!-- 这里的 click 只是「面板内的点击不要冒泡到遮罩」的守卫，不是可操作控件，
         没有对应的键盘动作（键盘走 window 上的 Esc 处理），所以只豁免这一条。 -->
    <!-- svelte-ignore a11y_click_events_have_key_events -->
    <div class="dialog" role="dialog" aria-modal="true" tabindex="-1" aria-label={title}
         onclick={(e) => e.stopPropagation()}>
      <h3 class="dialog-title">{title}</h3>
      {#if message}
        <p class="dialog-message">{message}</p>
      {/if}
      {@render children?.()}
      {#if !hideActions}
      <div class="dialog-actions">
        {#if !hideCancel}
        <button class="btn btn-cancel" onclick={onCancel}>{cancelText}</button>
        {/if}
        {#if customText && onCustom}
          <button class="btn btn-custom" onclick={onCustom}>{customText}</button>
        {/if}
        {#if closeText}
          <button class="btn btn-close" onclick={onConfirm}>{closeText}</button>
        {:else}
          <button class="btn btn-confirm" onclick={onConfirm}>{confirmText}</button>
        {/if}
      </div>
      {/if}
    </div>
  </div>
{/if}

<style>
  .overlay {
    position: fixed;
    top: 0;
    left: 0;
    right: 0;
    bottom: 0;
    background: rgba(0, 0, 0, 0.5);
    display: flex;
    align-items: center;
    justify-content: center;
    z-index: 1000;
  }
  .dialog {
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 24px;
    min-width: 320px;
    max-width: 90vw;
  }
  .dialog-title {
    margin: 0 0 20px 0;
    font-size: 1.1rem;
    color: var(--text);
  }
  .dialog-message {
    margin: -8px 0 20px 0;
    color: var(--text-secondary);
    line-height: 1.5;
    white-space: pre-wrap;
  }
  .dialog-actions {
    display: flex;
    justify-content: flex-end;
    gap: 12px;
  }
  .btn {
    padding: 8px 20px;
    border-radius: 6px;
    border: none;
    cursor: pointer;
    font-size: 0.9rem;
  }
  .btn-cancel {
    background: var(--bg-secondary);
    color: var(--text);
    border: 1px solid var(--border);
  }
  .btn-cancel:hover {
    opacity: 0.8;
  }
  .btn-custom {
    background: var(--bg-secondary);
    color: var(--text);
    border: 1px solid var(--border);
  }
  .btn-custom:hover {
    opacity: 0.8;
  }
  .btn-close {
    background: var(--bg-secondary);
    color: var(--text);
    border: 1px solid var(--border);
  }
  .btn-close:hover {
    opacity: 0.8;
  }
  .btn-confirm {
    background: var(--danger);
    color: #fff;
  }
  .btn-confirm:hover {
    background: var(--danger-hover);
  }
</style>
