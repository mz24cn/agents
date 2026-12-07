// build-version Vite 插件 —— 从 vite.config.js 拆出来，是为了能被单独 import 到
// 守卫测试里（web/src/buildVersionPlugin.test.js）：留在 config 文件里，测试就
// 必须把整份 Vite 配置连同 @sveltejs/vite-plugin-svelte 一起载进来（实测多花
// ~27 s），而不是测这一个钩子。
//
// 语义（三条都在守卫里钉住）：
//   1. 戳写进**这次构建的产物目录**（resolved outDir），不是 `<config 目录>/dist`。
//      `vite build --outDir <仓库外>` 时顺手写仓库 web/dist，等于凭空造/刷新一个
//      runtime 会 advertise 成 frontend_build 的目录（runtime/env_manager.py
//      frontend_build_version 取的是 web/dist 里最新的 mtime）。
//   2. 干净 checkout 里没有 web/dist（`.gitignore` 里整个目录被忽略，git 索引 0 个
//      文件），戳文件必须自己把目标父目录建出来，不能要求「先 mkdir dist」。
//   3. 只在 writeBundle 阶段写，不挂 closeBundle：closeBundle 连构建失败也会跑，
//      曾经把一份**没写进去**的 dist 盖上一个更新的戳，让环境看起来有一个磁盘上
//      不存在的前端，随后推出去的增量包里只有一个戳。

import { mkdirSync, writeFileSync } from 'fs'
import { resolve } from 'path'

function pad2(v) {
  return String(v).padStart(2, '0')
}

/** dist/build_version 的内容：`yyMMdd_HHmmss`（本地时区） */
export function buildTimestamp(now = new Date()) {
  const yy = String(now.getFullYear()).slice(2)
  const MM = pad2(now.getMonth() + 1)
  const dd = pad2(now.getDate())
  const hh = pad2(now.getHours())
  const mm = pad2(now.getMinutes())
  const ss = pad2(now.getSeconds())
  return `${yy}${MM}${dd}_${hh}${mm}${ss}`
}

export function buildVersionPlugin() {
  // Resolved by Vite, so a CLI `--outDir` override is already reflected here.
  let outDir = null

  return {
    name: 'build-version',
    configResolved(config) {
      // config.build.outDir is relative to config.root unless absolute;
      // path.resolve handles both.
      outDir = resolve(config.root, config.build.outDir)
    },
    writeBundle() {
      const ts = buildTimestamp()
      mkdirSync(outDir, { recursive: true })
      writeFileSync(resolve(outDir, 'build_version'), ts, 'utf-8')
    },
  }
}
