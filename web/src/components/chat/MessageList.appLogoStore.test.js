// @vitest-environment jsdom
/**
 * 审计 FE-02：MessageList 的 appLogoStore 订阅必须成对清理。
 *
 * MessageList 是按 sessionId 重建的（换会话 = 新实例），以前组件体里的
 * `appLogoStore.subscribe(...)` 没人 unsubscribe —— 每切一次会话就多挂一个订阅者，
 * 而且旧实例的 logoConfig 一直挂在应用级 store 上。这里用带计数器的 store 复现：
 *   1) 反复挂载/卸载（模拟切会话）后，store 上的活跃订阅必须回到 0；
 *   2) 清理订阅不能把功能清掉：挂载期间改 store 值，空会话 logo 区仍要响应。
 */
import { describe, it, expect, afterEach } from 'vitest'
import { mount, unmount, flushSync } from 'svelte'
import { writable } from 'svelte/store'
import AppLogoStoreHarness from '../../__test_harness__/AppLogoStoreHarness.svelte'

let host = null
let instance = null

/** 记录“当前活跃订阅数”的 store，用来直接观测泄漏。 */
function countingStore(initial) {
  const inner = writable(initial)
  let active = 0
  return {
    subscribe(run) {
      active += 1
      const unsubscribe = inner.subscribe(run)
      return () => {
        active -= 1
        unsubscribe()
      }
    },
    set: (value) => inner.set(value),
    update: (fn) => inner.update(fn),
    get activeSubscribers() {
      return active
    },
  }
}

function mountHarness(store) {
  host = document.createElement('div')
  document.body.appendChild(host)
  instance = mount(AppLogoStoreHarness, { target: host, props: { store, messages: [] } })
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

describe('MessageList — appLogoStore 订阅清理（FE-02）', () => {
  it('反复挂载/卸载（切会话）后，store 上的活跃订阅回到 0', () => {
    const store = countingStore('')
    for (let round = 1; round <= 3; round += 1) {
      mountHarness(store)
      expect(store.activeSubscribers, `第 ${round} 次挂载后应有订阅`).toBeGreaterThan(0)
      unmount(instance)
      instance = null
      host?.remove()
      host = null
      expect(store.activeSubscribers, `第 ${round} 次卸载后订阅应清零`).toBe(0)
    }
  })

  it('清理订阅不影响响应：挂载期间改 store 值，空会话的 logo 区仍更新', () => {
    const store = countingStore('')
    const el = mountHarness(store)
    const container = el.querySelector('.logo-container')
    expect(container).toBeTruthy()
    // 未配置自定义 logo：只有默认 /logo.svg
    expect(container.querySelectorAll('img').length).toBe(1)
    store.set('🤖')
    flushSync()
    // 配置后 AppLogo 这一支被渲染出来（自定义 logo + 默认 logo）
    expect(container.children.length).toBeGreaterThan(1)
    unmount(instance)
    instance = null
    expect(store.activeSubscribers).toBe(0)
  })
})
