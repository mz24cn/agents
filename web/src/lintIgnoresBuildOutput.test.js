/**
 * `npm run lint` 只该 lint 源码：dist/ 与生成的版本戳必须是**全局**忽略。
 *
 * 为什么要专门钉一条：flat config 的 `ignores` 有两种语义——
 *   - 对象里只有 `ignores`：全局忽略，这些文件不交给任何配置；
 *   - 和 rules / languageOptions / linterOptions 写在同一个对象里：只让「这一条
 *     配置」跳过它们，文件仍会被后面的配置 lint。
 * 两种写法看起来一样，效果差别很大：dist/ 用的是后者时，只要本地 build 过一次，
 * `npm run lint` 就去 lint dist/assets/*.js 里的打包产物（实测 180 个 error，
 * 真正的源码问题被埋掉）。CI 上 lint 排在 build 之前，所以那里看不出来——
 * 这条守卫补的就是只有本地才会看到的那个角度。
 *
 * 判定用 ESLint 自己的 API 按文件路径算（lintText 只按路径解析配置、不读盘），
 * 所以不要求 dist/ 真的存在，测试顺序、有没有先 build 都不影响结果。
 */
import { describe, it, expect } from 'vitest'
import { ESLint } from 'eslint'
import { fileURLToPath } from 'node:url'
import { dirname, join } from 'node:path'
import config from '../eslint.config.js'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..') // web/

// 两份都必然命中规则：未使用的变量 + 未定义的标识符
const BROKEN = 'const unused = 1\nundefinedIdentifier()\n'

const BUILD_OUTPUT = ['dist/assets/app.js', 'dist/chunk.mjs', 'src/__generated__/stamp.js']

// 一个 ESLint 实例跑完所有路径：起实例要把 svelte parser/processor 载入，
// 每个路径起一个会把同一次 warm-up 付好几遍。
// overrideConfigFile: true + overrideConfig 直接用上面 import 的那份配置，
// 不再按 cwd 去磁盘上找 eslint.config.js。
let instance
function eslintInstance() {
  instance ??= new ESLint({ overrideConfig: config, overrideConfigFile: true })
  return instance
}

/** 该路径命中了哪些诊断（被忽略时 lintText 可以不返回结果，所以先摊平）。 */
async function rulesHit(relativePath) {
  const results = await eslintInstance().lintText(BROKEN, { filePath: join(ROOT, relativePath) })
  return results.flatMap((result) => result.messages)
}

// 第一次真正 lint 一个源码路径要把 svelte parser/processor 起起来：机器空时约
// 1.8s，满负荷并行时会超过 vitest 默认的 5s。这里钉一个宽 timeout，避免把
// 「配置是否忽略构建产物」这条守卫跑成看机器脸色的时间竞争。
const LINT_TIMEOUT = 30_000

describe('构建产物不参与 lint', () => {
  it('dist/ 与生成的版本戳是全局忽略对象，而不是某条配置的文件过滤', () => {
    const globalIgnores = config.filter((entry) => entry.ignores)
    expect(globalIgnores.length).toBeGreaterThan(0)
    for (const entry of globalIgnores) {
      // 混进任何别的键，这一组 ignores 就退化成「只对该条配置生效」
      expect(Object.keys(entry)).toEqual(['ignores'])
    }
    const ignored = globalIgnores.flatMap((entry) => entry.ignores)
    expect(ignored).toContain('dist/**')
    expect(ignored).toContain('src/__generated__/**')
  })

  it('打包产物路径不命中任何规则', async () => {
    for (const path of BUILD_OUTPUT) {
      const messages = await rulesHit(path)
      const rules = messages.filter((m) => m.ruleId)
      expect(rules, `${path} 被 lint 了`).toEqual([])
    }
  }, LINT_TIMEOUT)

  it('空结果来自「被忽略」，不是「没有任何配置匹配」', async () => {
    // 这两种情况都没有规则诊断；不区分的话，一条写坏的 files 也能让上面那条假绿。
    for (const path of BUILD_OUTPUT) {
      const notices = (await rulesHit(path)).filter(
        (m) => m.ruleId === null && /ignored/i.test(m.message)
      )
      expect(notices.length, `${path} 没有被忽略，只是没匹配到配置`).toBeGreaterThan(0)
    }
  }, LINT_TIMEOUT)

  it('源码路径仍然照常命中规则（忽略没有把整个前端关掉）', async () => {
    const rules = (await rulesHit('src/__lint_probe__.js')).map((m) => m.ruleId)
    expect(rules).toContain('no-unused-vars')
    expect(rules).toContain('no-undef')
  }, LINT_TIMEOUT)
})
