<script>
  import { tools, mcpServers } from '../../lib/api.js'
  import { refreshTools } from '../../lib/catalog-state.svelte.js'
  import { t } from '../../lib/i18n.svelte.js'
  import JsonEditor from '../JsonEditor.svelte'
  import ConfirmDialog from '../ConfirmDialog.svelte'
  import { parseLabels } from '../../lib/labels.js'

  let { tool = null, mcpServer = null, onSuccess, onCancel } = $props()

  // 「按打开时的那份 tool 建表单」是有意为之：SetupPage 把这些表单挂在互斥的
  // {#if activeTab === 'tool-edit'} 分支里，换编辑对象必然先离开该分支、表单被卸载重建，
  // 不存在「实例复用、数据还是上一个」的串数据路径。所以这里要的就是 props 的初始值 ——
  // 改成 $derived 反而会让 props 变化时把用户正在编辑的内容冲掉。
  // svelte-ignore state_referenced_locally
  const _init = tool ?? {}
  // svelte-ignore state_referenced_locally
  const isEdit = tool !== null
  // svelte-ignore state_referenced_locally
  const isMcpEdit = mcpServer !== null || (_init.mcpServerConfig !== undefined && _init.mcpServerConfig !== null)

  let tool_type = $state(isMcpEdit ? 'mcp' : (_init.tool_type ?? 'function'))
  let name = $state(_init.name ?? '')
  let description = $state(_init.description ?? '')
  let parameters_text = $state(
    _init.parameters ? JSON.stringify(_init.parameters, null, 2) : ''
  )
  let function_file_path = $state(_init.function_file_path ?? '')
  let function_name = $state(_init.function_name ?? '')
  let skill_dir = $state(_init.skill_dir ?? '')
  let labelsText = $state((_init.labels ?? []).join(', '))

  const MCP_PLACEHOLDER = JSON.stringify({
    mcpServers: {
      time: { command: 'uvx', args: ['mcp-server-time', '--local-timezone=Asia/Shanghai'] },
      myHttpServer: { url: 'http://localhost:8000/mcp', headers: { Authorization: 'Bearer <token>' } },
    }
  }, null, 2)

  // For edit mode, show the full mcpServers wrapper to match registration format
  // svelte-ignore state_referenced_locally
  const _mcpServerName = mcpServer?.serverName ?? _init.mcpServerName ?? 'myServer'
  // svelte-ignore state_referenced_locally
  const _mcpServerConfig = mcpServer?.config ?? _init.mcpServerConfig ?? {}
  let mcp_config_text = $state(isMcpEdit ? JSON.stringify({ mcpServers: { [_mcpServerName]: _mcpServerConfig } }, null, 2) : '')

  let errors = $state({})
  let submitError = $state('')
  let submitting = $state(false)
  let testing = $state(false)
  let testDialogOpen = $state(false)
  let testDialogTitle = $state('')
  let testDialogMessage = $state('')

  // Whether the placeholders should describe a client-side tool: the AskUser
  // schema in the placeholder is the whole example, no extra panel needed.
  const isClientSide = $derived(tool_type === 'client_side')

  function validate() {
    const e = {}
    if (tool_type === 'mcp') {
      if (!mcp_config_text.trim()) {
        e.mcp_config = t('mcpConfigRequired')
      } else {
        try {
          const parsed = JSON.parse(mcp_config_text)
          if (!parsed.mcpServers || typeof parsed.mcpServers !== 'object') {
            e.mcp_config = t('mcpServersMissing')
          }
        } catch {
          e.mcp_config = t('jsonInvalid')
        }
      }
    } else if (tool_type === 'skill') {
      if (!skill_dir.trim()) e.skill_dir = t('skillDirRequired')
    } else {
      // function and client_side share the registration JSON; only a function
      // tool additionally needs its executable entity (file + function name).
      if (!name.trim()) e.name = t('toolNameRequired')
      if (!description.trim()) e.description = t('toolDescRequired')
      if (!parameters_text.trim()) {
        e.parameters = t('parametersRequired')
      } else {
        try { JSON.parse(parameters_text) } catch { e.parameters = t('jsonInvalid') }
      }
      if (tool_type === 'function') {
        if (!function_file_path.trim()) e.function_file_path = t('functionFileRequired')
        if (!function_name.trim()) e.function_name = t('functionNameRequired')
      }
    }
    errors = e
    return Object.keys(e).length === 0
  }

  function buildToolTestConfig() {
    if (tool_type === 'mcp') {
      return { tool_type: 'mcp', mcp_config: JSON.parse(mcp_config_text) }
    }
    if (tool_type === 'skill') {
      return { tool_type: 'skill', skill_dir: skill_dir.trim() }
    }
    if (tool_type === 'client_side') {
      // Nothing to import or connect: the server validates the registration
      // JSON it will hand to the model, and never executes the tool itself.
      return {
        tool_type: 'client_side',
        name: name.trim(),
        description: description.trim(),
        parameters: JSON.parse(parameters_text),
      }
    }
    return {
      tool_type: 'function',
      function_file_path: function_file_path.trim(),
      function_name: function_name.trim(),
    }
  }

  async function testToolConfig() {
    const result = await tools.test(buildToolTestConfig())
    if (result.status === 'error') {
      throw new Error(result.error || t('toolConfigTestFailed'))
    }
    return result
  }

  async function handleSubmit() {
    if (!validate()) return
    submitting = true
    submitError = ''
    const parsedLabels = parseLabels(labelsText)
    try {
      // Validate the candidate config before any registry or disk mutation.
      await testToolConfig()

      if (tool_type === 'mcp') {
        const config = JSON.parse(mcp_config_text)
        const configuredNames = Object.keys(config.mcpServers)
        const serverName = mcpServer?.serverName ?? _init.mcpServerName ?? configuredNames[0]
        // Include labels at the top level for persistence in mcp_servers.json
        config.labels = { [serverName]: parsedLabels }
        if (isMcpEdit && serverName) {
          // Test has passed — now delete old and create new.
          const oldConfig = _mcpServerConfig
          await mcpServers.delete(serverName)
          try {
            await tools.createMcp(config)
          } catch (createErr) {
            // Rollback: restore old config so the server isn't lost
            try { await mcpServers.restore(serverName, oldConfig) } catch { /* best-effort */ }
            throw createErr
          }
        } else {
          await tools.createMcp(config)
        }
        // Labels are now persisted at the top level in mcp_servers.json (server-level labels),
        // no longer pushed down to individual tools.
      } else if (tool_type === 'skill') {
        if (isEdit) {
          // Edit existing skill tool: update skill_dir, labels, and other fields
          const config = { tool_type: 'skill', labels: parsedLabels, skill_dir: skill_dir.trim() }
          await tools.update(_init.tool_id, config)
        } else {
          // Create new skill tool
          const resp = await tools.createSkill(skill_dir.trim())
          // Apply labels to the registered skill tool
          if (parsedLabels.length && resp?.tool_id) {
            await tools.update(resp.tool_id, { tool_type: 'skill', labels: parsedLabels })
          }
        }
      } else {
        const config = {
          tool_type,
          name: name.trim(),
          description: description.trim(),
          parameters: JSON.parse(parameters_text),
        }
        if (function_file_path.trim()) config.function_file_path = function_file_path.trim()
        if (function_name.trim()) config.function_name = function_name.trim()
        if (parsedLabels.length) config.labels = parsedLabels
        if (isEdit) await tools.update(_init.tool_id, config)
        else await tools.create(config)
      }
      await refreshTools()
      onSuccess()
    } catch (err) {
      submitError = err.message || t('operationFailed')
    } finally {
      submitting = false
    }
  }

  async function handleTest() {
    if (!validate()) return
    testing = true
    try {
      const result = await testToolConfig()
      testDialogTitle = t('testSuccessTitle')
      if (result.tool_type === 'mcp') {
        const toolCount = result.tools?.length ?? 0
        testDialogMessage = t('mcpTestSuccess', {
          count: toolCount,
          tools: result.tools?.join(', ') || '-',
        })
      } else if (result.tool_type === 'skill') {
        testDialogMessage = t('skillTestSuccess', { path: result.skill_md_path })
      } else if (result.tool_type === 'client_side') {
        testDialogMessage = t('clientSideTestSuccess', { name: result.name })
      } else {
        testDialogMessage = t('functionTestSuccess', { name: result.function_name })
      }
      testDialogOpen = true
    } catch (err) {
      testDialogTitle = t('testFailedTitle')
      testDialogMessage = err.message || 'Network error'
      testDialogOpen = true
    } finally {
      testing = false
    }
  }

  function closeTestDialog() {
    testDialogOpen = false
    testDialogTitle = ''
    testDialogMessage = ''
  }
</script>

<form class="tool-form" onsubmit={(e) => { e.preventDefault(); handleSubmit() }}>
  <div class="form-header">
    <h3>{isMcpEdit ? t('editMcpServer') : (isEdit ? t('editTool') : t('registerTool'))}</h3>
    <button type="button" class="btn btn-back" onclick={onCancel} disabled={submitting} title={t('cancel')}>&larr; {t('cancel')}</button>
  </div>

  {#if submitError}
    <div class="form-error">{submitError}</div>
  {/if}

  <div class="form-group">
    <span class="radio-label">{t('toolTypeLabel')} <span class="required">{t('required')}</span></span>
    <div class="radio-group">
      {#each [['function','Function'],['mcp','MCP'],['skill','Skill'],['client_side', t('clientSideToolType')]] as [val, label]}
        <label class="radio-item" class:disabled={isEdit || isMcpEdit}>
          <input type="radio" name="tool_type" value={val} bind:group={tool_type} disabled={isEdit || isMcpEdit} />
          {label}
        </label>
      {/each}
    </div>
  </div>

  {#if tool_type === 'mcp'}
    <div class="form-group">
      <label for="mcp_config">{t('mcpServerConfig')} <span class="required">{t('required')}</span></label>
      <JsonEditor id="mcp_config" bind:value={mcp_config_text} rows={12} placeholder={MCP_PLACEHOLDER} />
      {#if errors.mcp_config}<span class="field-error">{errors.mcp_config}</span>{/if}
      <span class="hint">{t('mcpConfigHint')}</span>
    </div>
  {:else if tool_type === 'skill'}
    <div class="form-group">
      <label for="skill_dir">{t('skillDirLabel')} <span class="required">{t('required')}</span></label>
      <input id="skill_dir" type="text" bind:value={skill_dir} placeholder={t('skillDirPlaceholder')} />
      {#if errors.skill_dir}<span class="field-error">{errors.skill_dir}</span>{/if}
      <span class="hint">{t('skillDirHint')}</span>
    </div>
  {:else}
    {#if tool_type === 'client_side'}
      <div class="form-note">{t('clientSideHint')}</div>
    {/if}
    <div class="form-group">
      <label for="name">{t('name')} <span class="required">{t('required')}</span></label>
      <input id="name" type="text" bind:value={name} placeholder={isClientSide ? t('clientSideNamePlaceholder') : t('toolNamePlaceholder')} />
      {#if errors.name}<span class="field-error">{errors.name}</span>{/if}
    </div>

    <div class="form-group">
      <label for="description">{t('description')} <span class="required">{t('required')}</span></label>
      <textarea id="description" bind:value={description} rows="2" placeholder={isClientSide ? t('clientSideDescPlaceholder') : t('toolDescPlaceholder')}></textarea>
      {#if errors.description}<span class="field-error">{errors.description}</span>{/if}
    </div>

    <div class="form-group">
      <label for="parameters">Parameters (JSON Schema) <span class="required">{t('required')}</span></label>
      <JsonEditor id="parameters" bind:value={parameters_text} rows={6} placeholder={isClientSide ? t('clientSideParamsPlaceholder') : t('parametersPlaceholder')} />
      {#if errors.parameters}<span class="field-error">{errors.parameters}</span>{/if}
      {#if tool_type === 'client_side'}
        <span class="hint">{t('clientSideParametersHint')}</span>
      {/if}
    </div>

    {#if tool_type === 'function'}
      <div class="form-group">
        <label for="function_file_path">{t('functionFilePath')} <span class="required">{t('required')}</span></label>
        <input id="function_file_path" type="text" bind:value={function_file_path} placeholder={t('functionFilePathPlaceholder')} />
        {#if errors.function_file_path}<span class="field-error">{errors.function_file_path}</span>{/if}
        <span class="hint">{t('functionFilePathHint')}</span>
      </div>

      <div class="form-group">
        <label for="function_name">{t('functionName')} <span class="required">{t('required')}</span></label>
        <input id="function_name" type="text" bind:value={function_name} placeholder={t('functionNamePlaceholder')} />
        {#if errors.function_name}<span class="field-error">{errors.function_name}</span>{/if}
        <span class="hint">{t('functionNameHint')}</span>
      </div>
    {/if}
  {/if}

  <div class="form-group">
    <label for="tool_labels">{t('labels')}</label>
    <input id="tool_labels" type="text" bind:value={labelsText} placeholder={t('labelsPlaceholder')} />
  </div>

  <div class="form-actions">
    <button type="button" class="btn btn-test" onclick={handleTest} disabled={testing || submitting}>
      {testing ? t('submitting') : t('testTool')}
    </button>
    <button type="button" class="btn btn-cancel" onclick={onCancel} disabled={submitting || testing}>{t('cancel')}</button>
    <button type="submit" class="btn btn-primary" disabled={submitting || testing}>
      {submitting ? t('submitting') : (isEdit || isMcpEdit ? t('save') : t('register'))}
    </button>
  </div>
</form>

<ConfirmDialog
  open={testDialogOpen}
  title={testDialogTitle}
  message={testDialogMessage}
  closeText={t('testClose')}
  hideCancel={true}
  onConfirm={closeTestDialog}
  onCancel={closeTestDialog}
/>

<style>
.tool-form { background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 24px; margin-bottom: 20px; }
  .form-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; }
  .form-header h3 { margin: 0; color: var(--text); }
  .btn-back { background: transparent; color: var(--text-secondary); border: 1px solid var(--border); padding: 4px 12px; border-radius: 6px; cursor: pointer; font-size: 0.85rem; transition: all 0.15s; }
  .btn-back:hover:not(:disabled) { background: var(--border); color: var(--text); }
  .btn-back:disabled { opacity: 0.5; cursor: not-allowed; }
  .form-error { background: var(--danger); color: #fff; padding: 8px 12px; border-radius: 6px; margin-bottom: 16px; font-size: 0.9rem; }
    .form-note { background: var(--bg-secondary); border: 1px solid var(--border); border-left: 3px solid var(--primary); border-radius: 6px; padding: 10px 12px; margin-bottom: 14px; color: var(--text-secondary); font-size: 0.85rem; line-height: 1.5; }
  .form-group { margin-bottom: 14px; display: flex; flex-direction: column; }
  label { margin-bottom: 4px; font-size: 0.9rem; color: var(--text-secondary); }
  .required { color: var(--danger); }
  input, textarea { padding: 8px 10px; border: 1px solid var(--border); border-radius: 6px; background: var(--bg-secondary); color: var(--text); font-size: 0.9rem; font-family: inherit; }
  input:disabled { opacity: 0.6; cursor: not-allowed; }
  .radio-label { font-size: 0.9rem; color: var(--text-secondary); margin-bottom: 6px; }
  .radio-group { display: flex; gap: 20px; flex-wrap: wrap; }
  .radio-item { display: flex; align-items: center; gap: 6px; font-size: 0.9rem; color: var(--text); cursor: pointer; }
  .radio-item.disabled { opacity: 0.6; cursor: not-allowed; }
  .radio-item input[type="radio"] { padding: 0; border: none; background: none; width: auto; cursor: pointer; }
  textarea { resize: vertical; font-family: monospace; }
  .field-error { color: var(--danger); font-size: 0.8rem; margin-top: 2px; }
  .hint { color: var(--text-secondary); font-size: 0.8rem; margin-top: 4px; }
  .form-actions { display: flex; justify-content: flex-end; gap: 12px; margin-top: 16px; }
  .btn { padding: 8px 20px; border-radius: 6px; border: none; cursor: pointer; font-size: 0.9rem; }
  .btn:disabled { opacity: 0.6; cursor: not-allowed; }
  .btn-cancel { background: var(--bg-secondary); color: var(--text); border: 1px solid var(--border); }
  .btn-primary { background: var(--primary); color: #fff; }
  .btn-primary:hover:not(:disabled) { background: var(--primary-hover); }
  .btn-test { background: #e67e22; color: #fff; }
  .btn-test:hover:not(:disabled) { background: #d35400; }
</style>
