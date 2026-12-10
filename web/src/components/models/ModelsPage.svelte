<script>
  import { models } from '../../lib/api.js'
  import { catalog, loadModels, refreshModels } from '../../lib/catalog-state.svelte.js'
  import ConfirmDialog from '../ConfirmDialog.svelte'
  import { t } from '../../lib/i18n.svelte.js'

  let { onEdit = null, onCopy = null, sortByTimeDesc = false } = $props()

  let modelList = $derived.by(() => {
    const items = [...catalog.models.items]
    if (sortByTimeDesc) {
      items.sort((a, b) => {
        const timeDiff = (b.last_modified || '').localeCompare(a.last_modified || '')
        if (timeDiff !== 0) return timeDiff
        return (a.model_id || '').localeCompare(b.model_id || '')
      })
    } else {
      items.sort((a, b) => (a.model_id || '').localeCompare(b.model_id || ''))
    }
    return items
  })
  let loading = $derived(catalog.models.loading && !catalog.models.loaded)
  let error = $derived(catalog.models.error)
  let deleteTarget = $state(null)

  async function fetchModels({ force = false } = {}) {
    try {
      if (force) await refreshModels()
      else await loadModels()
    } catch {
      catalog.models.error = catalog.models.error || t('fetchModelListFailed')
    }
  }

  function handleDeleteClick(model) { deleteTarget = model }

  function handleEditClick(model) {
    if (onEdit) onEdit(model)
  }

  function handleCopyClick(model) {
    if (onCopy) onCopy(model)
  }

  async function handleDeleteConfirm() {
    if (!deleteTarget) return
    const id = deleteTarget.model_id
    deleteTarget = null
    try {
      await models.delete(id)
      await fetchModels({ force: true })
    } catch (err) {
      catalog.models.error = err.message || t('deleteModelFailed')
    }
  }

  // 「disabled」是一个纯前端的人为约定：标签里写上它，表示这个端点其实调不通/已经
  // 废弃（后端并不会因为这个名字停用模型，注册表里它照样存在）。列表把这种行整行置灰
  // 示意「不可用」，但操作按钮不参与置灰 —— 编辑/复制/删除照旧可用，否则没法把它
  // 改回来或删掉。匹配时 trim + 忽略大小写，容忍「Disabled」这类手滑。
  const DISABLED_LABEL = 'disabled'
  function isDisabledModel(model) {
    return (model?.labels ?? []).some((label) => String(label).trim().toLowerCase() === DISABLED_LABEL)
  }

  // 「上次使用」列：后端为每个端点记两个内存打点 —— 被选中跑请求的时间、以及上次
  // 出现「重发也改变不了」的失败的时间（重启清零，且只反映本服务自己的流量：端点可能
  // 还在服务别的调用者）。列显示较新的一次；较新那次是故障且该端点仍在故障冷却里时标成
  // 故障色 —— 那正是标签请求会先走同组其它模型的时段。
  function relativeTime(ts) {
    const seconds = Math.max(0, Date.now() / 1000 - ts)
    if (seconds < 60) return t('justNow')
    if (seconds < 3600) return t('minutesAgo', { n: Math.floor(seconds / 60) })
    if (seconds < 86400) return t('hoursAgo', { n: Math.floor(seconds / 3600) })
    return t('daysAgo', { n: Math.floor(seconds / 86400) })
  }

  function lastUsedInfo(model) {
    const usedAt = Number(model?.last_used_at) || 0
    const failureAt = Number(model?.last_failure_at) || 0
    if (!usedAt && !failureAt) return null
    const failureIsNewer = failureAt > usedAt
    return {
      text: relativeTime(failureIsNewer ? failureAt : usedAt),
      fault: failureIsNewer && !!model?.cooling,
    }
  }

  function handleDeleteCancel() { deleteTarget = null }

  let mounted = $state(false)
  $effect(() => {
    if (!mounted) {
      mounted = true
      fetchModels()
    }
  })
</script>

<div class="models-page">
  {#if error}
    <div class="error-msg">{error}</div>
  {/if}

  <div class="page-content">
    {#if loading}
      <div class="loading">{t('loading')}</div>
    {:else if modelList.length === 0 && !error}
      <div class="empty">{t('noModels')}</div>
    {:else if modelList.length > 0}
      <table>
        <colgroup>
          <col style="width:14%" />
          <col style="width:11%" />
          <col style="width:24%" />
          <col style="width:7%" />
          <col style="width:17%" />
          <col style="width:10%" />
          <col style="width:17%" />
        </colgroup>
        <thead>
          <tr>
            <th>{t('modelIdHeader')}</th>
            <th>{t('modelNameHeader')}</th>
            <th>{t('apiBaseHeader')}</th>
            <th>{t('protocolHeader')}</th>
            <th>{t('labels')}</th>
            <th title={t('modelLastUsedHint')}>{t('modelLastUsedHeader')}</th>
            <th>{t('actions')}</th>
          </tr>
        </thead>
        <tbody>
          {#each modelList as m (m.model_id)}
            {@const disabledRow = isDisabledModel(m)}
            {@const lastUsed = lastUsedInfo(m)}
            <tr class:disabled-row={disabledRow} title={disabledRow ? t('modelDisabledRowHint') : undefined}>
              <td class="nowrap">{m.model_id}</td>
              <td class="nowrap">{m.model_name}</td>
              <td class="ellipsis">{m.api_base}</td>
              <td class="nowrap">{m.api_protocol}</td>
              <td class="labels-cell"><div class="labels-wrap">{#each m.labels ?? [] as label}<span class="label-tag">{label}</span>{/each}</div></td>
              <td class="nowrap last-used-cell">
                {#if lastUsed}
                  <span class:fault={lastUsed.fault} title={lastUsed.fault ? t('modelFaultCellHint') : undefined}>{#if lastUsed.fault}⚠ {/if}{lastUsed.text}</span>
                {/if}
              </td>
              <td class="nowrap actions-cell">
                <span class="btn-group">
                  <button class="btn btn-sm" onclick={() => handleEditClick(m)}>{t('edit')}</button>
                  <button class="btn btn-sm btn-secondary" onclick={() => handleCopyClick(m)}>{t('copyModel')}</button>
                  <button class="btn btn-sm btn-danger" onclick={() => handleDeleteClick(m)}>{t('delete')}</button>
                </span>
              </td>
            </tr>
          {/each}
        </tbody>
      </table>
    {/if}
  </div>
</div>

<ConfirmDialog
  open={deleteTarget !== null}
  title={t('confirmDeleteModel', { id: deleteTarget?.model_id ?? '' })}
  onConfirm={handleDeleteConfirm}
  onCancel={handleDeleteCancel}
/>

<style>
  .models-page {
    height: 100%;
    display: flex;
    flex-direction: column;
  }
  .btn-sm { padding: 4px 12px; font-size: 0.85rem; background: var(--bg-secondary); color: var(--text); border: 1px solid var(--border); border-radius: 4px; cursor: pointer; }
  .btn-sm:hover { opacity: 0.8; }
  .btn-secondary { background: var(--bg-secondary); color: var(--text); border: 1px solid var(--border); }
  .btn-secondary:hover { background: var(--primary); color: #fff; border-color: var(--primary); }
  .btn-danger { background: var(--danger); color: #fff; border: none; }
  .btn-danger:hover { background: var(--danger-hover); }
  .error-msg { background: var(--danger); color: #fff; padding: 10px 14px; border-radius: 6px; margin: 0 20px; font-size: 0.9rem; }
  .page-content {
    flex: 1;
    overflow-y: auto;
    padding: 20px;
  }
  .loading, .empty { text-align: center; padding: 40px 0; color: var(--text-secondary); font-size: 1rem; }

  table { width: 100%; border-collapse: collapse; table-layout: fixed; }
  th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); vertical-align: top; }
  th { background: var(--bg-secondary); color: var(--text-secondary); font-weight: 600; font-size: 0.85rem; }
  td { font-size: 0.9rem; color: var(--text); }
  .nowrap { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .ellipsis { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .btn-group { display: inline-flex; gap: 8px; }
  .labels-wrap { display: flex; flex-wrap: wrap; gap: 4px; }

  /* 「上次使用」列（见脚本里的 lastUsedInfo）：次要色 —— 它是历史，不是当前状态。
     只有较新的一次打点是故障、且该端点仍在故障冷却里时，才换成故障棕并加 ⚠：那正是
     标签请求会先走同组其它模型的时段。 */
  .last-used-cell { color: var(--text-secondary); }
  .last-used-cell .fault { color: var(--model-fault); }

  /* 标签含 "disabled" 的行（见脚本里的 isDisabledModel）：整行置灰，示意这个模型实际
     调不通。置灰只作用在内容单元格上 —— .actions-cell 不参与，所以编辑/复制/删除的颜色
     与可点性完全不变（置灰的是"这个端点还能用吗"，不是"你还能不能操作这行"）。
     标签胶囊单独抹成灰色：默认的绿色描边会反过来暗示"这个模型是好的"。 */
  .disabled-row td:not(.actions-cell) { opacity: 0.45; }
  .disabled-row .label-tag { border-color: var(--text-secondary); color: var(--text-secondary); }

  /* 滚动条样式 */
</style>