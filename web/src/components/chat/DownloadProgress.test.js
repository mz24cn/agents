// @vitest-environment jsdom
/**
 * DownloadProgress 的渲染条件，含预览收尾阶段新增的 done：
 * 下载数据拿完之后条子不是被直接抽走，而是满格 + 淡出（时长见 lib/preview-progress.js）。
 * 会话加载那条进度条不传 done，行为必须和以前一模一样。
 */
import { describe, it, expect, afterEach } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import DownloadProgress from './DownloadProgress.svelte'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'

let instance = null
let host = null

function render(props) {
  host = document.createElement('div')
  document.body.appendChild(host)
  instance = mount(DownloadProgress, { target: host, props })
  flushSync()
  return host
}

afterEach(() => {
  instance && unmount(instance)
  instance = null
  host?.remove()
  host = null
  document.body.innerHTML = ''
})

const bar = () => document.querySelector('.download-progress')

describe('DownloadProgress', () => {
  it('renders a determinate bar while loading', () => {
    render({ visible: true, loading: true, received: 250, total: 1000, ariaLabel: 'Loading file preview' })
    const el = bar()
    expect(el).not.toBeNull()
    expect(el.getAttribute('role')).toBe('progressbar')
    expect(el.getAttribute('aria-valuenow')).toBe('25')
    expect(el.querySelector('.download-progress-fill').style.width).toBe('25%')
    expect(el.className).not.toContain('done')
  })

  it('hides when loading finished and the done phase was not requested', () => {
    render({ visible: true, loading: false, received: 1000, total: 1000 })
    expect(bar()).toBeNull()
  })

  it('keeps a shown bar alive at 100% during the done phase', () => {
    render({ visible: true, loading: false, done: true, received: 1000, total: 1000 })
    const el = bar()
    expect(el).not.toBeNull()
    expect(el.className).toContain('done')
    expect(el.getAttribute('aria-valuenow')).toBe('100')
    expect(el.querySelector('.download-progress-fill').style.width).toBe('100%')
  })

  it('visible still gates everything', () => {
    render({ visible: false, loading: true, done: true, received: 500, total: 1000 })
    expect(bar()).toBeNull()
  })

  it('falls back to the indeterminate animation without a known total', () => {
    render({ visible: true, loading: true, received: 4096, total: 0 })
    const el = bar()
    expect(el.className).toContain('indeterminate')
    expect(el.getAttribute('aria-valuenow')).toBeNull()
  })
})

describe('session-load progress bar keeps the old contract', () => {
  it('ChatPage does not opt into the done phase', () => {
    const src = readFileSync(join(__dirname, 'ChatPage.svelte'), 'utf8')
    const block = src.slice(src.indexOf('<DownloadProgress'), src.indexOf('/>', src.indexOf('<DownloadProgress')))
    expect(block).toContain('visible={sessionDownload.visible}')
    expect(block).toContain('loading={sessionDownload.loading}')
    expect(block).not.toContain('done=')
  })
})
