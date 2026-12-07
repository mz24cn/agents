/**
 * 前后端接口契约的前端半边（审计 §4.6 FE-05、§10 P1-13）。
 *
 * 权威的一份在 Python 侧：`tests/test_frontend_api_paths.py` 拿 runtime.handler_base._ROUTES
 * 逐条核对 web/src/lib/api.js 里每个 request('VERB', '/v1/...') —— 方法也必须一致。
 * 那条不在 `npm test` 里跑（CI 的前端 job 只跑 npm test），所以这里补上前端能自查的部分，
 * 两边各自盯住不同的失败方式：
 *   - 后端守卫：前端调到不存在的路径 / 动词写错 → 浏览器里 404，后端测试全绿；
 *   - 本文件：声明层退化（api.js 不再是唯一的 /v1 出口）、以及审计点名过的死接口复活。
 */
import { describe, it, expect } from 'vitest'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'

const API_SRC = readFileSync(join(__dirname, 'api.js'), 'utf8')

const CALL_RE = /request\(\s*'(GET|POST|PUT|DELETE)'\s*,\s*(['"`])(\/v1\/[^'"`\n]*)\2/g

function callSites(src) {
  const out = []
  for (const m of src.matchAll(CALL_RE)) {
    out.push({ verb: m[1], path: m[3].split('?')[0] })
  }
  return out
}

/** 组件里手写的取数字面量（api.js 之外的 /v1 出口），用于棘轮而非全禁。 */
function componentFetchLiterals() {
  const hits = []
  const walk = (dir) => {
    for (const name of readdirSync(dir)) {
      const p = join(dir, name)
      const st = statSync(p)
      if (st.isDirectory()) { walk(p); continue }
      if (!p.endsWith('.svelte')) continue
      const lines = readFileSync(p, 'utf8').split('\n')
      lines.forEach((ln, i) => {
        // 只算真正的取数调用（fetch/apiFetch + /v1 字面量），注释里提到路径不算
        if (/(apiFetch|fetch)\(\s*[`'"][^`'"]*\/v1\//.test(ln)) {
          hits.push(`${p.replace(/^.*[\\/]src[\\/]/, 'src/')}:${i + 1}`)
        }
      })
    }
  }
  walk(join(__dirname, '..', 'components'))
  return hits
}

describe('前端接口契约（web 侧）', () => {
  it('api.js 仍是成规模的声明层（抽取式没烂）', () => {
    const sites = callSites(API_SRC)
    // 与 tests/test_frontend_api_paths.py 的阈值一致：历史基线 83 个调用点，
    // 掉到 58 以下说明 api.js 结构变了、两边守卫都在空转。
    expect(sites.length).toBeGreaterThanOrEqual(58)
  })

  it('审计点名过的死接口没有被重新调用', () => {
    const called = new Set(callSites(API_SRC).map(s => s.path))
    // 这四条后端从来没有路由（审计 §4.6 FE-05 的样本），只能以注释形式出现
    for (const dead of [
      '/v1/workspace/tree',
      '/v1/sessions/batch-delete',
      '/v1/sessions/revoke-before',
      '/v1/sessions/tree/terminal-layer',
    ]) {
      expect(called.has(dead), `api.js 又调了后端不存在的路径: ${dead}`).toBe(false)
    }
  })

  it('组件里手写取数保持棘轮不增（当前 2 处，都有明确理由）', () => {
    // 例外清单（新增必须写明为什么不能走 api.js 包装）：
    //   src/components/models/ModelForm.svelte   —— /v1/infer 探针：要自己拿 SSE reader 与
    //     中止信号，startInference 的会话/重连语义会盖掉这里需要的「一次性探测」；
    //   src/components/setup/AuthSettingsPage.svelte —— /v1/setup?op=hello 重启轮询：
    //     这条要的是「401 也算后端已经活过来」，走 apiFetch 会被 401→登录弹窗拖住。
    const hits = componentFetchLiterals()
    expect(hits.length, `组件里手写取数变多了: ${hits.join(', ')}`).toBeLessThanOrEqual(2)
  })
})
