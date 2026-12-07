<!--
  侧栏节点右键菜单（审计 §8「组件化」条 / R2 §15.4）。

  原先 Sidebar 里有三段逐字相同的菜单外壳：终端节点、标签节点、工作区目录节点，
  只是条目不同。外壳（fixed 定位容器 + role=menu/tabindex + 防冒泡 click + 条目按钮
  + menu-emoji 图标 + danger 变体）抽到这里，三段各留一份「条目清单」。

  类名与 DOM 结构保持拆分前一致：`.terminal-node-menu` / `.terminal-node-menu-item`
  / `.menu-emoji` / `role="menu"` / `role="menuitem"` / `tabindex="-1"`。因此原本贴在
  Sidebar 里的那几条 scoped 样式也随 markup 一起搬到这里（scoped CSS 只作用于本文件
  写的 markup，不搬就会静默丢样式）。`.menu-emoji` 在 Sidebar 自己的会话菜单里还在用，
  所以两边各留一条同样的规则 —— 这是组件化的代价，已在报告里记明。
-->
<script>
  let { x = 0, y = 0, items = [] } = $props()
</script>

<!-- svelte-ignore a11y_click_events_have_key_events --><!-- 容器 click 只是防冒泡守卫，菜单项都是 <button role=menuitem> -->
<div
  class="terminal-node-menu"
  role="menu"
  tabindex="-1"
  style="left:{x}px; top:{y}px;"
  onclick={(e) => e.stopPropagation()}
>
  {#each items as item (item.key)}
    <button
      class="terminal-node-menu-item"
      class:danger={item.danger}
      role="menuitem"
      onclick={item.onrun}
    >
      <span class="menu-emoji">{item.emoji}</span>{item.label}
    </button>
  {/each}
</div>

<style>
  /* 以下四条与拆分前 Sidebar.svelte 里的规则逐字相同（只是换了宿主文件） */
  .menu-emoji {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 14px;
    color: #fff;
  }
  .terminal-node-menu {
    position: fixed;
    z-index: 1200;
    min-width: 160px;
    background: var(--bg);
    border: 1px solid var(--border);
    border-radius: 8px;
    box-shadow: 0 6px 24px rgba(0, 0, 0, 0.25);
    padding: 4px;
    display: flex;
    flex-direction: column;
    gap: 2px;
  }
  .terminal-node-menu-item {
    display: flex;
    align-items: center;
    gap: 8px;
    padding: 7px 10px;
    border: none;
    background: transparent;
    color: var(--text-secondary);
    border-radius: 6px;
    font-size: 0.82rem;
    text-align: left;
    cursor: pointer;
  }
  .terminal-node-menu-item:hover { background: var(--border); color: var(--text); }
  .terminal-node-menu-item.danger { color: #c0392b; }
  .terminal-node-menu-item.danger:hover { background: rgba(192, 57, 43, 0.12); }
</style>
