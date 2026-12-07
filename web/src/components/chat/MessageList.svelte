<script>
  import MessageBubble from './MessageBubble.svelte'
  import { t } from '../../lib/i18n.svelte.js'
  import { slide } from 'svelte/transition'
  import { getContext, onDestroy } from 'svelte'
  import AppLogo from '../../lib/components/AppLogo.svelte'
  import IconDisplay from '../../lib/components/IconDisplay.svelte'
  import CopyButton from './CopyButton.svelte'

  import { resolveFileJournalTurnKey } from '../../lib/file-journals.js'
  import { isToolErrorContent } from '../../lib/tool-result.js'
  import { buildTurnAgentGrouping } from '../../lib/message-groups.js'
  import { computeHistoryFold, HISTORY_FOLD_REVEAL_TURNS, scanTurns, snapshotBoundaryStart, turnContaining, turnsInSnapshot } from '../../lib/message-history-fold.js'
  import { formatOutputSpeed } from '../../lib/message-metrics.js'
  import { canForkMessage, lastForkableIndex } from '../../lib/session-fork.js'
  import { currentSession, messageScrollRequest } from '../../lib/session-state.svelte.js'

  let { messages = [], agentList = [], displayMessageDetails = false, onRevoke, onScrollAtBottom, shouldScrollToBottom = false, collapsedGroups = new Set(), onToggleCollapse, fileJournalTurnKeyMap = {}, fileDiffVisible = new Set(), fileDiffCache = {}, onToggleFileDiff, retryAssistantIndex = -1, onRetryLastInference, retryDisabled = false, onFork, forkDisabled = false, forkBusyIndex = -1 } = $props()
  let listEl = $state(null)
  let isAtBottom = $state(true)
  // Ephemeral per-turn overrides. This state lives only in this keyed
  // MessageList instance and is discarded when the session changes.
  // 长会话默认只渲染第一轮 + 最后两轮（见 lib/message-history-fold.js）。这条会话里用户
  // 点过横幅之后置位；MessageList 按 sessionId 重建，所以换会话又回到默认折叠。
  let historyExpanded = $state(false)
  // 点过几次「显示最后两轮会话」：每点一次，从隐藏段的末端放开 2 轮（离已显示的尾窗最近的
  // 那两轮），横幅留在原处只把省掉的轮数改小。这样既能逐次往回看，也不用一次把几十轮全拉
  // 进 DOM。
  let historyRevealed = $state(0)

  let replyModeOverrides = $state(new Set())
  
  // 获取 appLogoStore
  const appLogoStore = getContext('appLogoStore')
  let logoConfig = $state('')
  // 订阅必须成对清理：MessageList 按 sessionId 重建（换会话就是一个新实例），以前
  // 这里 subscribe 完没人 unsubscribe，每切一次会话就往应用级 store 上多挂一个
  // 订阅者（审计 FE-02），切得越多、logo 变更时要跑的回调越多，且旧实例的
  // logoConfig 永远收不到释放。
  let unsubscribeAppLogo = null
  
  if (appLogoStore) {
    unsubscribeAppLogo = appLogoStore.subscribe(value => {
      logoConfig = value
    })
  }

  // 展开/收起动画时长（ms），setTimeout 需要与此保持一致
  const SLIDE_DURATION = 600

  function onScroll() {
    if (!listEl) return
    const threshold = 100
    isAtBottom = listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight < threshold
    if (onScrollAtBottom) onScrollAtBottom(isAtBottom)
  }

  function scrollToBottom() {
    if (listEl) {
      listEl.scrollTop = listEl.scrollHeight
    }
  }

  /**
   * 「衍生新会话」按钮的三条 prop，详细模式（逐条消息）与折叠模式（末条回复）共用。
   * 判定规则见 lib/session-fork.js：只有没有 tool_calls 的 assistant 收尾回复可 fork。
   * onFork(index, msg) 交给 ChatPage 去调后端；forkBusyIndex 让被点的那条按钮变忙态。
   */
  function forkProps(msgIndex) {
    if (!onFork || !canForkMessage(messages[msgIndex])) return {}
    return {
      onFork: () => onFork(msgIndex, messages[msgIndex]),
      forkDisabled,
      forkBusy: forkBusyIndex === msgIndex,
    }
  }

  $effect(() => {
    // 追踪整个 messages 内容变化（包括流式追加）
    JSON.stringify(messages)
    if (listEl && (isAtBottom || shouldScrollToBottom)) {
      scrollToBottom()
    }
  })

  let handledScrollToken = 0
  let scrollCorrectionTimer = null

  function targetScrollTop(target) {
    const listRect = listEl.getBoundingClientRect()
    const targetRect = target.getBoundingClientRect()
    const targetTop = listEl.scrollTop + targetRect.top - listRect.top
    const centeredTop = targetTop - Math.max(0, (listEl.clientHeight - targetRect.height) / 2)
    return Math.max(0, Math.min(centeredTop, listEl.scrollHeight - listEl.clientHeight))
  }

  function scrollToUserMessage(targetIndex, token) {
    if (!listEl || token !== messageScrollRequest.token) return
    const target = listEl.querySelector(`[data-user-message-index="${targetIndex}"]`)
    if (!target) return

    // scrollIntoView may choose an outer scroll container and its final position
    // is easily invalidated while restored message cards finish laying out. Scroll
    // the actual message list explicitly, then correct once after the animation.
    isAtBottom = false
    listEl.scrollTo({ top: targetScrollTop(target), behavior: 'smooth' })

    if (scrollCorrectionTimer) clearTimeout(scrollCorrectionTimer)
    scrollCorrectionTimer = setTimeout(() => {
      if (!listEl || token !== messageScrollRequest.token) return
      const settledTarget = listEl.querySelector(`[data-user-message-index="${targetIndex}"]`)
      if (settledTarget) listEl.scrollTop = targetScrollTop(settledTarget)
      scrollCorrectionTimer = null
    }, 550)
  }

  $effect(() => {
    const token = messageScrollRequest.token
    const targetSessionId = messageScrollRequest.sessionId
    const targetIndex = messageScrollRequest.messageIndex
    // A cross-session request may arrive before restoration has populated this
    // keyed list. Tracking the message count retries after the target DOM exists.
    messages.length
    if (!token || token === handledScrollToken || targetSessionId !== currentSession.sessionId || !Number.isInteger(targetIndex)) return
    if (messages[targetIndex]?.role !== 'user') return
    // 跳转目标落在被省略的中间轮次里：先展开整段历史再滚。historyFold 是这个 effect 的
    // 依赖，展开后它会再跑一次，那时 token 还没被标记为已处理，滚动照常进行。
    const targetTurn = turnContaining(turnBounds, targetIndex)
    if (targetTurn && historyFold.hiddenStarts.has(targetTurn.startIndex)) {
      historyExpanded = true
      return
    }

    handledScrollToken = token
    requestAnimationFrame(() => {
      requestAnimationFrame(() => scrollToUserMessage(targetIndex, token))
    })
  })

  onDestroy(() => {
    if (scrollCorrectionTimer) clearTimeout(scrollCorrectionTimer)
    if (unsubscribeAppLogo) {
      unsubscribeAppLogo()
      unsubscribeAppLogo = null
    }
  })

  // 轮次边界（每条 user 消息连同其后的 assistant/tool 为一轮）。这一步很便宜，
  // 折叠窗口要先靠它决定哪些轮次根本不进 DOM。
  const turnBounds = $derived(scanTurns(messages))
  const turns = $derived(turnBounds.filter(bound => !bound.ungrouped))

  // 「进入会话」时一次性定下折叠快照：foldSnapshotStart 记下快照里最后一轮的 startIndex，
  // 之后新流进来的轮次永远渲染 —— 否则用户发完第 4 条消息，刚看过的上一轮会被收起来。
  // 用 startIndex 而不是 endIndex：endIndex 会随流式帧往后长，按它划界会让推理中的最后一轮
  // 掉出快照，尾窗往前挪一轮，横幅前面就凭空多显示一轮。
  // 它故意不是 $state：写它不该触发重算（重算由 turns 驱动），也就不多渲染一整帧。
  let foldSnapshotStart = null
  const historyFold = $derived.by(() => {
    foldSnapshotStart = snapshotBoundaryStart(turns, foldSnapshotStart)
    return computeHistoryFold(turnsInSnapshot(turns, foldSnapshotStart), {
      expanded: historyExpanded,
      revealCount: historyRevealed * HISTORY_FOLD_REVEAL_TURNS,
    })
  })

  // 计算消息分组：折叠窗口外的轮次只留一个 historyHidden 标记，agent 分组那套重活
  // （buildTurnAgentGrouping、详细块）一概不算 —— 这就是「加速展示」的来源。
  const groups = $derived(turnBounds.map(bound => {
    if (bound.ungrouped) return { ...bound }
    if (historyFold.hiddenStarts.has(bound.startIndex)) return { ...bound, historyHidden: true }
    return { ...buildTurnGroup(bound), historyFoldAfter: historyFold.bannerAfterStart === bound.startIndex }
  }))

  function buildTurnGroup(bound) {
    const { startIndex, endIndex, lastAssistantIndex } = bound
    const isCollapsed = collapsedGroups.has(startIndex)
    // 是否存在中间消息（user 和 lastAssistant 之间的 tool/assistant）
    const hasIntermediate = lastAssistantIndex >= 0 && lastAssistantIndex > startIndex + 1

    // Compact mode represents one user turn with exactly one outer card per
    // participating agent. Unscoped assistant messages share the default
    // assistant card, while tool results follow their declaring tool_use_id.
    const { effectiveAgentIds, compactAgentBlocks } = buildTurnAgentGrouping(
      messages,
      startIndex + 1,
      endIndex,
    )

    // Detailed blocks preserve the old behavior: each assistant message starts
    // a new visual block and its following tool messages stay with it.
    const detailedAgentBlocks = []
    let detailedStart = startIndex + 1
    let detailedAgentId = null
    for (let j = startIndex + 1; j <= endIndex; j++) {
      const m = messages[j]
      const msgAgentId = effectiveAgentIds.get(j)
      if (m.role === 'assistant') {
        if (detailedStart < j) detailedAgentBlocks.push({ start: detailedStart, end: j - 1, agentId: detailedAgentId })
        detailedStart = j
        detailedAgentId = msgAgentId
      } else if (m.role === 'tool') {
        if (msgAgentId && detailedAgentId && msgAgentId !== detailedAgentId) {
          detailedAgentBlocks.push({ start: detailedStart, end: j - 1, agentId: detailedAgentId })
          detailedStart = j
          detailedAgentId = msgAgentId
        } else if (!detailedAgentId && msgAgentId) {
          detailedAgentId = msgAgentId
        }
      }
    }
    if (detailedStart <= endIndex) {
      detailedAgentBlocks.push({ start: detailedStart, end: endIndex, agentId: detailedAgentId })
    }

    return { ...bound, isCollapsed, hasIntermediate, compactAgentBlocks, detailedAgentBlocks }
  }

  function isGroupDetailed(startIndex) {
    return replyModeOverrides.has(startIndex) ? !displayMessageDetails : displayMessageDetails
  }

  function toggleReplyMode(startIndex) {
    const targetDetailed = !isGroupDetailed(startIndex)
    const next = new Set(replyModeOverrides)
    if (next.has(startIndex)) next.delete(startIndex)
    else next.add(startIndex)
    replyModeOverrides = next
    // Switching to detailed view should immediately reveal the whole turn,
    // even if it had previously been auto-collapsed.
    if (targetDetailed && collapsedGroups.has(startIndex) && onToggleCollapse) {
      onToggleCollapse(startIndex)
    }
  }

  function getBlockAgent(block) {
    if (!block?.agentId) return null
    return agentList.find(a => a.agent_id === block.agentId) || null
  }

  function getBlockMessageIndices(block) {
    if (block?.indices) return block.indices
    return Array.from({ length: block.end - block.start + 1 }, (_, offset) => block.start + offset)
  }

  function getBlockName(block) {
    const agent = getBlockAgent(block)
    if (agent?.nickname) return agent.nickname
    const firstAssistant = getBlockMessageIndices(block)
      .map(index => messages[index])
      .find(m => m?.role === 'assistant')
    return firstAssistant?.agent_nickname || firstAssistant?.name || t('roleAssistant')
  }

  function getBlockStat(block) {
    const indices = getBlockMessageIndices(block)
    for (let offset = indices.length - 1; offset >= 0; offset--) {
      const msg = messages[indices[offset]]
      if (msg?.role === 'assistant' && msg.stat) return msg.stat
    }
    return null
  }

  function formatTokenCount(n) {
    return n >= 10000 ? `${(n / 1000).toFixed(1)}k` : `${n ?? 0}`
  }

  function formatTimestamp(timestamp) {
    if (!timestamp) return ''
    const date = new Date(timestamp)
    if (Number.isNaN(date.getTime())) return ''
    const month = String(date.getMonth() + 1).padStart(2, '0')
    const day = String(date.getDate()).padStart(2, '0')
    const hours = String(date.getHours()).padStart(2, '0')
    const minutes = String(date.getMinutes()).padStart(2, '0')
    const seconds = String(date.getSeconds()).padStart(2, '0')
    return `${month}/${day} ${hours}:${minutes}:${seconds}`
  }

  function getBlockInferenceTimes(block) {
    let outputStartedAt = ''
    let loopCompletedAt = ''
    for (const index of getBlockMessageIndices(block)) {
      const msg = messages[index]
      if (msg?.role !== 'assistant') continue
      if (!outputStartedAt && msg.stat?.first_token_timestamp) {
        outputStartedAt = msg.stat.first_token_timestamp
      }
      if (msg.stat) {
        loopCompletedAt = msg.stat.completed_at || msg.timestamp || loopCompletedAt
      }
    }
    return { outputStartedAt, loopCompletedAt }
  }

  // 紧凑模式的统计标签来自末次 assistant 推理；速度也必须使用同一次
  // 推理的 token 与起止时间，不能跨越中间的工具执行阶段。
  function getBlockLastAssistant(block) {
    const indices = getBlockMessageIndices(block)
    for (let offset = indices.length - 1; offset >= 0; offset--) {
      const msg = messages[indices[offset]]
      if (msg?.role === 'assistant' && msg.stat) return msg
    }
    return null
  }

  function buildBlockStatTooltip(s, block) {
    const fmtMs = (n) => n == null ? 'N/A' : n >= 10000 ? `${(n / 1000).toFixed(1)}s` : `${n}ms`
    const { outputStartedAt, loopCompletedAt } = getBlockInferenceTimes(block)
    const lastAssistant = getBlockLastAssistant(block)
    const lines = [
      `${t('tokenIn')} ${formatTokenCount(s.prompt_tokens)}   ${t('tokenOut')} ${formatTokenCount(s.completion_tokens)}   ${t('tokenTotal')} ${formatTokenCount(s.total_tokens)}`,
      `${t('tokenCached')} ${s.cached_input_tokens == null ? 'N/A' : formatTokenCount(s.cached_input_tokens)}`,
      // 末次推理输出速度：末轮 token 数 / 末轮模型请求开始到推理输出完成。
      `${t('statLastOutputSpeed')} ${formatOutputSpeed(s.completion_tokens, lastAssistant?.started_at || s.request_started_at, s.completed_at || lastAssistant?.timestamp)}`,
    ]
    if (s.total_prompt_tokens !== s.prompt_tokens || s.total_completion_tokens !== s.completion_tokens) {
      lines.push(`${t('tokenCumIn')} ${formatTokenCount(s.total_prompt_tokens)}   ${t('tokenCumOut')} ${formatTokenCount(s.total_completion_tokens)}   ${t('tokenCumTotal')} ${formatTokenCount(s.total_all_tokens)}`)
    }
    if (s.ttft_ms != null) lines.push(`${t('statTtft')} ${fmtMs(s.ttft_ms)}`)
    if (s.net_ms != null) lines.push(`${t('statNet')} ${fmtMs(s.net_ms)}`)
    if (s.total_ms != null) lines.push(`${t('statRound')} ${fmtMs(s.total_ms)}`)
    if (s.overall_ms != null) lines.push(`${t('statOverall')} ${fmtMs(s.overall_ms)}`)
    const outputStartedTime = formatTimestamp(outputStartedAt)
    const loopCompletedTime = formatTimestamp(loopCompletedAt)
    if (outputStartedTime) lines.push(`${t('statOutputStartedTime')} ${outputStartedTime}`)
    if (loopCompletedTime) lines.push(`${t('statLoopCompletedTime')} ${loopCompletedTime}`)
    return lines.join('\n')
  }

  function getToolResultId(msg) {
    return msg?.tool_use_id || null
  }

  function getCompactToolResults(block) {
    const indices = getBlockMessageIndices(block)
    const callIds = new Set()
    for (const index of indices) {
      for (const tc of messages[index]?.tool_calls || []) {
        const id = tc.id || tc.tool_use_id
        if (id) callIds.add(id)
      }
    }
    const results = {}
    for (const index of indices) {
      const msg = messages[index]
      // Match every result frame to its originating call, including temporary
      // streaming results.  The call card owns the status icon and detail area;
      // standalone tool bubbles are only a fallback for unmatched results.
      const resultId = getToolResultId(msg)
      if (msg?.role === 'tool' && resultId && callIds.has(resultId)) {
        results[resultId] = msg
      }
    }
    return results
  }

  function isMatchedToolResult(msg, toolResults) {
    const resultId = getToolResultId(msg)
    return msg?.role === 'tool' && resultId && toolResults[resultId]
  }

  function isToolError(content) {
    return isToolErrorContent(content)
  }

  function getBlockCopyText(block) {
    const parts = []
    for (const index of getBlockMessageIndices(block)) {
      const msg = messages[index]
      if (!msg) continue
      if (msg.role === 'assistant') {
        if (msg.content) parts.push(msg.content)
        for (const tc of msg.tool_calls || []) parts.push(`🛠️${tc.name ?? t('unknownTool')}`)
      } else if (msg.role === 'tool') {
        parts.push(isToolError(msg.content) ? '✖️' : '✔️')
      }
    }
    return parts.join(' ')
  }

  function toggleCollapse(startIndex) {
    if (!listEl) {
      if (onToggleCollapse) onToggleCollapse(startIndex)
      return
    }

    const isCurrentlyCollapsed = collapsedGroups.has(startIndex)

    // 展开前记录状态
    const wasAtBottom = isAtBottom
    let anchorTopBefore = 0
    if (isCurrentlyCollapsed) {
      const anchorEl = listEl.querySelector(`[data-anchor="${startIndex}"]`)
      if (anchorEl) {
        anchorTopBefore = anchorEl.getBoundingClientRect().top
      }
    }

    // 执行状态切换
    if (onToggleCollapse) onToggleCollapse(startIndex)

    if (isCurrentlyCollapsed) {
      // 展开：slide 动画结束后再修正滚动位置
      setTimeout(() => {
        if (wasAtBottom) {
          // 展开前在底部 → 动画结束后继续滚到底，anchor 保持在底部
          scrollToBottom()
        } else {
          // 展开前不在底部 → 测量 anchor 位移并补偿
          const anchorEl = listEl.querySelector(`[data-anchor="${startIndex}"]`)
          if (!anchorEl) return
          const anchorTopAfter = anchorEl.getBoundingClientRect().top
          const delta = anchorTopAfter - anchorTopBefore
          if (Math.abs(delta) > 1) {
            listEl.scrollTop += delta
          }
        }
      }, SLIDE_DURATION + 20)
    }
    // 折叠时 anchor 本身不动，无需调整
  }
</script>

<div class="message-list" bind:this={listEl} onscroll={onScroll}>
  {#if messages.length === 0}
    <div class="empty">
      <div class="logo-container">
        {#if logoConfig && logoConfig.trim() !== ''}
          <AppLogo class="empty-custom-logo" />
        {/if}
        <img src="/logo.svg" alt="Logo" class="default-logo" />
      </div>
      <div class="empty-text">{t('startChat')}</div>
    </div>
  {:else}
    {#each groups as group (group.startIndex)}
      {#if group.ungrouped}
        <!-- 非 user 消息（如 system 消息）单独显示，不折叠 -->
        <MessageBubble msg={messages[group.startIndex]} {agentList} {onRevoke} />
      {:else if !group.historyHidden}
        {@const userMsg = messages[group.startIndex]}
        {@const fileJournalTurnKey = resolveFileJournalTurnKey(fileJournalTurnKeyMap, userMsg.timestamp)}
        {@const groupDetailed = isGroupDetailed(group.startIndex)}
        <div class="group" class:collapsed={group.isCollapsed} data-start-index={group.startIndex}>
          <!-- user 消息始终显示 -->
          <MessageBubble
            msg={userMsg}
            {agentList}
            {onRevoke}
            scrollTargetIndex={group.startIndex}
            hasFileChanges={fileJournalTurnKey !== null}
            fileDiffData={fileJournalTurnKey ? (fileDiffCache[fileJournalTurnKey] || null) : null}
            fileDiffVisible={fileJournalTurnKey ? fileDiffVisible.has(fileJournalTurnKey) : false}
            onToggleFileDiff={fileJournalTurnKey && onToggleFileDiff ? () => onToggleFileDiff(fileJournalTurnKey) : undefined}
          />

          {#if groupDetailed && !group.isCollapsed}
            <!-- Detailed mode: preserve the original per-message cards and execution folding. -->
            {#each group.detailedAgentBlocks as block (block.start)}
              <div class="agent-block detailed">
                {#each Array.from({ length: block.end - block.start + 1 }) as _, offset}
                  {@const msgIndex = block.start + offset}
                  {@const msg = messages[msgIndex]}
                  {@const isLastAssistant = msgIndex === group.lastAssistantIndex && group.lastAssistantIndex >= 0}
                  {#if isLastAssistant}
                    <div data-anchor={group.startIndex}>
                      <MessageBubble
                        {msg}
                        {agentList}
                        {onRevoke}
                        replyDetailed={true}
                        onToggleReplyMode={() => toggleReplyMode(group.startIndex)}
                        collapseButton={group.hasIntermediate ? 'collapse' : null}
                        onCollapse={group.hasIntermediate ? () => toggleCollapse(group.startIndex) : undefined}
                        showRetry={msgIndex === retryAssistantIndex}
                        onRetry={msgIndex === retryAssistantIndex ? onRetryLastInference : undefined}
                        {retryDisabled}
                        {...forkProps(msgIndex)}
                      />
                    </div>
                  {:else}
                    <div transition:slide={{ duration: SLIDE_DURATION }} data-intermediate={group.startIndex}>
                      <MessageBubble {msg} {agentList} {onRevoke} {...forkProps(msgIndex)} />
                    </div>
                  {/if}
                {/each}
              </div>
            {/each}
          {:else if !groupDetailed}
            <!-- Compact mode: one assistant-style card per continuous agent block. -->
            {#each group.compactAgentBlocks as block (block.start)}
              {@const blockForkIndex = onFork ? lastForkableIndex(messages, getBlockMessageIndices(block)) : -1}
              {@const blockAgent = getBlockAgent(block)}
              {@const blockStat = getBlockStat(block)}
              {@const blockToolResults = getCompactToolResults(block)}
              <div class="agent-block compact" data-anchor={group.startIndex}>
                <div class="agent-block-label">
                  {#if blockAgent}
                    <IconDisplay value={blockAgent.avatar || '🤖'} size={18} />
                  {/if}
                  <span>{getBlockName(block)}</span>
                  <div class="agent-block-actions">
                    {#if blockStat}
                      <span class="agent-block-tokens" title={buildBlockStatTooltip(blockStat, block)}>
                        {formatTokenCount(blockStat.prompt_tokens)}/{formatTokenCount(blockStat.completion_tokens)} tokens
                      </span>
                    {/if}
                    {#if getBlockMessageIndices(block).includes(retryAssistantIndex) && onRetryLastInference}
                      <button class="agent-block-retry-btn" onclick={onRetryLastInference} disabled={retryDisabled}>{t('retryLastInference')}</button>
                    {/if}
                    {#if blockForkIndex >= 0}
                      <!-- 紧凑模式整轮被折成一张卡片：fork 取该块最后一条收尾回复 -->
                      <button
                        class="agent-block-fork-btn"
                        onclick={() => onFork(blockForkIndex, messages[blockForkIndex])}
                        disabled={forkDisabled}
                        title={forkBusyIndex === blockForkIndex ? t('forkSessionBusy') : t('forkSessionTitle')}
                      >{forkBusyIndex === blockForkIndex ? t('forkSessionBusy') : t('forkSession')}</button>
                    {/if}
                    {#if block === group.compactAgentBlocks.at(-1)}
                      <button class="agent-block-mode-btn" onclick={() => toggleReplyMode(group.startIndex)}>{t('detailedReply')}</button>
                    {/if}
                    <CopyButton getText={() => getBlockCopyText(block)} />
                  </div>
                </div>
                <div class="agent-block-content">
                  {#each getBlockMessageIndices(block) as msgIndex}
                    {@const msg = messages[msgIndex]}
                    {#if !isMatchedToolResult(msg, blockToolResults)}
                      <MessageBubble {msg} {agentList} {onRevoke} compact={true} toolResultsById={blockToolResults} />
                    {/if}
                  {/each}
                </div>
              </div>
            {/each}
          {:else}
            <!-- 折叠状态：只显示最后一条 assistant 消息 -->
            {#if group.lastAssistantIndex >= 0}
              {@const msg = messages[group.lastAssistantIndex]}
              <div data-anchor={group.startIndex}>
                <MessageBubble
                  {msg}
                  {agentList}
                  {onRevoke}
                  replyDetailed={true}
                  onToggleReplyMode={() => toggleReplyMode(group.startIndex)}
                  collapseButton={group.hasIntermediate ? 'expand' : null}
                  onCollapse={group.hasIntermediate ? () => toggleCollapse(group.startIndex) : undefined}
                  showRetry={group.lastAssistantIndex === retryAssistantIndex}
                  onRetry={group.lastAssistantIndex === retryAssistantIndex ? onRetryLastInference : undefined}
                  {retryDisabled}
                  {...forkProps(group.lastAssistantIndex)}
                />
              </div>
            {/if}
          {/if}
        </div>
      {/if}

      {#if group.historyFoldAfter}
        <!-- 全宽单行横幅：中间轮次为加速显示而不渲染。两个动作各自独立 —— 「显示最后两轮会
             话」每次只把隐藏段末端的两轮拉回来（横幅还在，只是少省两轮），「点击显示完整会
             话历史」一次到底。 -->
        <div class="history-fold">
          <span class="history-fold-text">{t('historyFoldHint', { turns: historyFold.hiddenTurns, messages: historyFold.hiddenMessages })}</span>
          <button
            class="history-fold-action history-fold-expand"
            type="button"
            onclick={() => { historyExpanded = true }}
          >{t('historyFoldExpand')}</button>
          <button
            class="history-fold-action history-fold-reveal"
            type="button"
            onclick={() => { historyRevealed += 1 }}
          >{t('historyFoldReveal')}</button>
        </div>
      {/if}
    {/each}
  {/if}
</div>

<style>
  .message-list {
    flex: 1;
    overflow-y: auto;
    padding: 16px;
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .empty {
    flex: 1;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 16px;
    color: var(--text-secondary);
    padding: 40px 0;
  }
  .empty :global(.logo-container) {
    display: flex;
    align-items: center;
    justify-content: center;
  }
  .default-logo {
    width: auto;
    height: 64px;
  }
  .empty-text {
    font-size: 1rem;
  }
  .group {
    display: flex;
    flex-direction: column;
    gap: 12px;
  }
  .group.collapsed {
    gap: 12px;
  }

  /* 省略中间轮次的横幅：全宽、单行，两个动作链接排在文案后面 */
  .history-fold {
    align-self: stretch;
    width: 100%;
    box-sizing: border-box;
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    padding: 6px 12px;
    border: 1px dashed var(--border, #444);
    border-radius: 6px;
    background: transparent;
    color: var(--text-secondary, #888);
    font-family: inherit;
    font-size: 0.8rem;
    line-height: 1.5;
    white-space: nowrap;
  }
  .history-fold:hover {
    border-color: var(--primary, #4a9eff);
    color: var(--text, #333);
  }
  .history-fold-text {
    min-width: 0;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  /* 横幅里的两个动作：看起来是链接，实际是按钮（键盘可 Tab 到） */
  .history-fold-action {
    flex-shrink: 0;
    padding: 0;
    border: none;
    background: none;
    font-family: inherit;
    font-size: inherit;
    color: var(--primary, #4a9eff);
    text-decoration: underline;
    cursor: pointer;
  }
  .history-fold-action:hover {
    opacity: 0.75;
    text-decoration: none;
  }

  /* Detailed mode keeps the original, visually invisible grouping container. */
  .agent-block.detailed {
    display: flex;
    flex-direction: column;
    gap: 8px;
  }

  /* Compact mode: one assistant-style card for the complete continuous
     assistant/tool loop of the same agent. */
  .agent-block.compact {
    align-self: flex-start;
    box-sizing: border-box;
    width: min(85%, 100%);
    padding: 10px 14px;
    border-radius: 8px;
    background: var(--bg-secondary);
    border: 1px solid var(--border);
    color: var(--text);
  }
  .agent-block-label {
    display: flex;
    align-items: center;
    gap: 4px;
    margin-bottom: 4px;
    font-size: 0.9rem;
    font-weight: 600;
    opacity: 0.8;
  }
  .agent-block-actions {
    display: flex;
    align-items: center;
    gap: 4px;
    margin-left: auto;
  }
  .agent-block-mode-btn {
    padding: 2px 8px;
    font-family: inherit;
    font-size: 0.75rem;
    font-weight: 400;
    color: var(--text-secondary, #888);
    background: var(--bg-tertiary, rgba(0,0,0,0.15));
    border: none;
    border-radius: 4px;
    cursor: pointer;
    letter-spacing: 0.05em;
    line-height: 1.4;
    white-space: nowrap;
    transition: background 0.1s;
  }
  .agent-block-mode-btn:hover {
    background: var(--bg-secondary, rgba(0,0,0,0.2));
    color: var(--text, #333);
  }
  .agent-block-retry-btn,
  .agent-block-fork-btn {
    padding: 2px 8px;
    font-family: inherit;
    font-size: 0.75rem;
    font-weight: 400;
    color: var(--text-secondary, #888);
    background: var(--bg-tertiary, rgba(0,0,0,0.15));
    border: none;
    border-radius: 4px;
    cursor: pointer;
    letter-spacing: 0.05em;
    line-height: 1.4;
    white-space: nowrap;
    transition: background 0.1s;
  }
  .agent-block-retry-btn:hover:not(:disabled),
  .agent-block-fork-btn:hover:not(:disabled) {
    background: var(--bg-secondary, rgba(0,0,0,0.2));
    color: var(--text, #333);
  }
  .agent-block-retry-btn:active:not(:disabled),
  .agent-block-fork-btn:active:not(:disabled) {
    background: var(--primary, #4a9eff);
    color: #fff;
  }
  .agent-block-retry-btn:disabled,
  .agent-block-fork-btn:disabled { opacity: 0.5; cursor: not-allowed; }
  .agent-block-mode-btn:active {
    background: var(--primary, #4a9eff);
    color: #fff;
  }
  .agent-block-tokens {
    color: var(--text-secondary, #888);
    font-size: 0.75rem;
    font-weight: 600;
    white-space: nowrap;
    letter-spacing: 0.02em;
    opacity: 0.75;
  }
  .agent-block-content {
    display: block;
    min-width: 0;
    line-height: 1.6;
  }

  /* ===== 移动端断点（<1024px，与 Layout / app.css 的 max-width: 1023px 同一档；PC
     上把窗口缩到该宽度以下同样走这里，这是预期的）=====
     窄屏里可读字数就是全部：卡片自身已经被 MessageBubble 拉到整行，这里再把列表的
     左右内边距清零 —— 那 32px 在手机上不是“留白”，是少掉的一整段正文。上下方向仍
     保留呼吸感，横向则让消息框贴着视口边缘贯通。 */
  @media (max-width: 1023px) {
    .message-list {
      padding: 12px 0;
    }
    /* 紧凑模式整轮卡片是这一轮回答的“外框”，宽度跟随列表；贴边后去掉左右边框和圆角，
       否则视口边缘会出现两条多余的竖线。 */
    .agent-block.compact {
      width: 100%;
      border-radius: 0;
      border-left: none;
      border-right: none;
    }
  }
</style>
