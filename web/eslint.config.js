// ESLint 9 flat config —— 审计 §9「零 linter」/ Q7 授权后引入。
//
// 意图说清楚，避免以后被当成噪音源关掉：
//   - 只抓**真问题**：未定义标识符、未使用变量、可疑控制流、Svelte 误用（事件处理器写法、
//     响应性丢失、`{#each}` 缺 key 等），不引 Prettier/Biome，不做全仓格式化。
//   - 不用大面积 disable 压错误。下面每条关闭/放宽都写明了为什么，且都是「有意的框架用法」
//     而不是「先关掉再说」。规则命中产生的代码改动才是这批的产出。
import js from '@eslint/js'
import eslintPluginSvelte from 'eslint-plugin-svelte'
import globals from 'globals'

// Svelte 5 的 runes 是编译期语法，运行时并不存在这些标识符，ESLint 的 `no-undef`
// 不认识它们。显式声明成只读全局是「区分有意的框架用法」，不是掩盖问题。
const runes = {
  $state: 'readonly',
  $derived: 'readonly',
  $effect: 'readonly',
  $props: 'readonly',
  $inspect: 'readonly',
}

export default [
  // 全局忽略必须是一个**只有 ignores** 的对象。flat config 里 `ignores` 有两种
  // 语义：单独出现 = 完全不把这些文件交给任何配置；和 rules/languageOptions/
  // linterOptions 混在同一个对象里 = 只让「这一条配置」跳过这些文件，它们照样被
  // 后面的配置 lint。之前两者写在同一个对象上，于是 build 之后 `npm run lint`
  // 会去 lint dist/assets/*.js 这些打包产物（180 个 error 全从那里来）。
  {
    ignores: [
      // 构建产物：不是源码，lint 它们只会把真实噪音盖住
      'dist/**',
      'node_modules/**',
      // 构建版本戳文件（buildVersionPlugin 生成）
      'src/__generated__/**',
    ],
  },

  {
    // 失效的 disable 注释本身也算问题：防止「先关掉再说」的注释在重构后变成僵尸。
    linterOptions: {
      reportUnusedDisableDirectives: 'error',
      reportUnusedInlineConfigs: 'error',
    },
  },

  js.configs.recommended,
  ...eslintPluginSvelte.configs['flat/recommended'],

  {
    files: ['**/*.js', '**/*.svelte'],
    languageOptions: {
      ecmaVersion: 2023,
      sourceType: 'module',
      globals: {
        ...globals.browser,
        ...runes,
        // vite.config.js 的 buildVersionPlugin 注入的构建常量（见 src/env.d.ts）
        __BUILD_TIME__: 'readonly',
      },
    },
    rules: {
      // `{@html}` **不全局关闭**：这条保持 error，每个调用点必须自己举证（局部
      // eslint-disable + 写明「输入来自哪里、经过哪一层消毒/为什么可信」）。
      // 关掉它等于替 14 处调用点做保证，而保证应当落在调用点上——审计 §9 的这条
      // 就是为了让「HTML 注入面」可清点上数，而不是让报告声称「都消毒过了」。
      'svelte/no-at-html-tags': 'error',
      // 62 处命中全是「为拼请求 URL 而临时 new 的 URL / URLSearchParams」，从来不进 $state。
      // 这条规则要求换成 SvelteURL / SvelteURLSearchParams，只有在对象被响应式追踪时才有价值；
      // 对一次性局部对象，包一层 Svelte 代理纯属增加运行时开销。逐处确认过，不是没看就关。
      'svelte/prefer-svelte-reactivity': 'off',
      // 36 处 `{#each}` 缺 key。补 key 会改变 DOM 复用身份（Svelte 默认按对象身份复用），
      // 属于需要逐页视觉回归的改动，不能和 lint 接入同批做。这批降级为 warning：
      // 仍然在输出里可见、可数，并用 package.json 的 `--max-warnings` 当棘轮禁止继续增长。
      'svelte/require-each-key': 'warn',
      // 空 catch 在本仓是「跳过畸形 JSON 行 / 尽力而为的清理」的有意写法，块内均有注释。
      'no-empty': ['error', { allowEmptyCatch: true }],
      // `while (true)` + break 是 SSE / 分页循环的常见写法，循环里的常量条件不算错误。
      'no-constant-condition': ['error', { checkLoops: false }],
      'no-unused-vars': [
        'error',
        {
          args: 'after-used',
          argsIgnorePattern: '^_',
          varsIgnorePattern: '^_',
          caughtErrors: 'none',
          ignoreRestSiblings: true,
        },
      ],
    },
  },

  {
    // 测试与测试专用 harness：jsdom / node 全局都要认，`it`/`describe` 由 vitest 注入。
    files: ['**/*.test.js', 'src/__test_harness__/**'],
    languageOptions: {
      globals: { ...globals.browser, ...globals.node, ...runes, ...globals.es2024 },
    },
  },

  {
    files: ['vite.config.js', 'eslint.config.js', '**/*.mjs', '**/*.cjs'],
    languageOptions: { globals: { ...globals.node } },
  },
]
