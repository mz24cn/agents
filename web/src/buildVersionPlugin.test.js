// @vitest-environment node
/**
 * buildVersionPlugin（web/build-version-plugin.mjs，由 web/vite.config.js 挂载）的
 * 守卫 —— 干净 checkout 里 `web/dist`
 * 是不存在的（`.gitignore` 里整个 `web/dist/` 被忽略，git 索引里 0 个文件），
 * 所以「先 mkdir dist 再构建」不能成为构建的前提：
 *
 *   1. 戳文件必须由插件自己创建目标目录后再写。此前 `writeFileSync(<config 目录>/dist/build_version)`
 *      在一个没有 dist 的目录里跑 `vite build --outDir <别处>` 时，276 个模块都转换完了才
 *      以 ENOENT 失败 —— 一次本身没问题的构建被戳文件写挂。
 *   2. 戳属于**这次构建的产物目录**：`--outDir` 指到仓库外时，不能顺手在仓库
 *      `web/dist` 里创建/刷新一个 runtime 会当成 frontend_build advertise 的目录
 *      （见 runtime/env_manager.py 的 frontend_build_version）。
 *   3. 戳只在 writeBundle 阶段写（构建失败时不写）—— 这条边界此前就有，这里钉住它。
 */
import { describe, it, expect, afterEach } from 'vitest'
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { buildVersionPlugin } from '../build-version-plugin.mjs'

const STAMP = /^\d{6}_\d{6}$/

function readStamp(dir) {
  return readFileSync(join(dir, 'build_version'), 'utf-8')
}

describe('buildVersionPlugin：戳文件跟着 outDir 走，并且自己建目标目录', () => {
  const scratch = []
  const makeDir = () => {
    const dir = mkdtempSync(join(tmpdir(), 'fe-build-version-'))
    scratch.push(dir)
    return dir
  }
  afterEach(() => {
    while (scratch.length) rmSync(scratch.pop(), { recursive: true, force: true })
  })

  it('干净 checkout（outDir 不存在）：writeBundle 自己创建 dist 并写入时间戳', () => {
    const root = makeDir()
    const plugin = buildVersionPlugin()
    plugin.configResolved({ root, build: { outDir: 'dist' } })
    expect(existsSync(join(root, 'dist'))).toBe(false) // 没有预先 mkdir 的前提
    plugin.writeBundle()
    expect(readStamp(join(root, 'dist'))).toMatch(STAMP)
  })

  it('--outDir 指到项目外：戳写进那份产物里，仓库里的 web/dist 不被创建也不被刷新', () => {
    const root = makeDir() // 模拟仓库根（<root>/web 才是 vite root）
    const outDir = makeDir()
    const plugin = buildVersionPlugin()
    plugin.configResolved({ root: join(root, 'web'), build: { outDir } })
    plugin.writeBundle()
    expect(readStamp(outDir)).toMatch(STAMP)
    expect(existsSync(join(root, 'web', 'dist'))).toBe(false)
    expect(existsSync(join(root, 'dist'))).toBe(false)
  })

  it('outDir 为项目内相对路径时按 root 解析（不落到进程 cwd）', () => {
    const root = makeDir()
    const plugin = buildVersionPlugin()
    plugin.configResolved({ root, build: { outDir: 'build/web' } })
    plugin.writeBundle()
    expect(readStamp(join(root, 'build', 'web'))).toMatch(STAMP)
  })

  it('构建失败时不写戳：插件没有 closeBundle 钩子，戳只挂在 writeBundle 上', () => {
    const root = makeDir()
    const plugin = buildVersionPlugin()
    expect(typeof plugin.writeBundle).toBe('function')
    expect(plugin.closeBundle).toBeUndefined()
    plugin.configResolved({ root, build: { outDir: 'dist' } })
    // 没跑 writeBundle（构建失败）时，连目录都不该被创建出来
    expect(existsSync(join(root, 'dist'))).toBe(false)
  })
})
