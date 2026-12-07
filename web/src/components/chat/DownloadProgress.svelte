<script>
  let {
    visible = false,
    loading = false,
    received = 0,
    total = 0,
    ariaLabel = 'Loading',
    // 收尾阶段：进度已经拿完，条子先满格再淡出（不传时行为与原来完全一致）。
    // 时长配对见 lib/preview-progress.js 的 PREVIEW_PROGRESS_DONE_MS。
    done = false,
  } = $props()

  let shown = $derived(visible && (loading || done))
  let determinate = $derived(total > 0)
  let percent = $derived(determinate ? Math.min(100, Math.max(0, received / total * 100)) : 0)
</script>

{#if shown}
  <div
    class="download-progress"
    class:indeterminate={!determinate}
    class:done
    role="progressbar"
    aria-label={ariaLabel}
    aria-valuemin={determinate ? 0 : undefined}
    aria-valuemax={determinate ? 100 : undefined}
    aria-valuenow={determinate ? Math.round(percent) : undefined}
  >
    <div class="download-progress-fill" style:width={determinate ? `${percent}%` : '35%'}></div>
  </div>
{/if}

<style>
  .download-progress {
    position: absolute;
    top: 0;
    left: 0;
    right: 0;
    z-index: 30;
    width: 100%;
    height: 4px;
    overflow: hidden;
    background: color-mix(in srgb, var(--primary) 15%, transparent);
    pointer-events: none;
  }

  .download-progress-fill {
    height: 100%;
    background: linear-gradient(90deg, #22c55e 0%, #06b6d4 45%, #6366f1 100%);
    box-shadow: 0 0 8px color-mix(in srgb, var(--primary) 65%, transparent);
    transition: width 80ms linear;
  }

  .download-progress.indeterminate .download-progress-fill {
    position: absolute;
    animation: download-progress-indeterminate 1.15s ease-in-out infinite;
  }

  @keyframes download-progress-indeterminate {
    from { transform: translateX(-110%); }
    to { transform: translateX(310%); }
  }

  /* 收尾：满格后停半拍再淡出，避免下载完成那一刻进度条突然被抽走。
     时长与 lib/preview-progress.js 的 PREVIEW_PROGRESS_DONE_MS 是一对，
     调用方在动画结束时才卸载，所以两者要一起改。 */
  .download-progress.done {
    animation: download-progress-done 650ms ease-out forwards;
  }

  @keyframes download-progress-done {
    0%, 55% { opacity: 1; }
    100% { opacity: 0; }
  }

  @media (prefers-reduced-motion: reduce) {
    .download-progress.done {
      animation-duration: 1ms;
    }
  }
</style>
