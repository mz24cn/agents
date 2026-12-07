import { defineConfig } from 'vite'
import { svelte } from '@sveltejs/vite-plugin-svelte'
import { resolve } from 'path'
import { buildVersionPlugin } from './build-version-plugin.mjs'

export default defineConfig({
  plugins: [svelte(), buildVersionPlugin()],
  server: {
    proxy: {
      // One multiplexed terminal socket per tab (every terminal of the tab
      // shares it), so it needs its own ws-enabled entry like the other
      // upgrade endpoints.
      '/v1/terminals/ws': {
        target: 'ws://localhost:7988',
        ws: true
      },
      // Env browser bridge (HTTP for both transports + terminal WS for
      // tunnels) into registered children.
      '/v1/env-proxy': {
        target: 'ws://localhost:7988',
        ws: true
      },
      // Voice input: /v1/asr/ws is a WebSocket upgrade (the runtime bridges
      // it to the accessories/ASR service), so it needs its own ws-enabled
      // entry -- the plain /v1 entry below only proxies HTTP.  /v1/asr/health
      // travels through /v1.
      '/v1/asr/ws': {
        target: 'ws://localhost:7988',
        ws: true
      },
      '/v1': {
        target: 'http://localhost:7988',
        changeOrigin: true
      }
    }
  },
  resolve: {
    alias: {
      '$lib': '/src/lib',
    }
  },
  build: {
    rollupOptions: {
      output: {
        manualChunks: {
          // xterm JS (~334KB) 独立打包，Terminal.svelte 在 onMount 中动态 import，只有打开终端时才下载
          'xterm': [
            '@xterm/xterm',
            '@xterm/addon-fit'
          ]
        }
      }
    }
  },
  test: {
    environment: 'node',
    globals: false,
    alias: [
      // Svelte 5 publishes `browser` / `default(server)` entries; Vitest's
      // node-side resolver picks the server build, where mount()/unmount()
      // throw `lifecycle_function_unavailable`.  Component tests (jsdom)
      // need the client runtime, so resolve the bare specifier to the file
      // directly -- exact match only, to leave deep `svelte/internal/*`
      // imports alone (a package-less path escapes the `exports` map).
      { find: /^svelte$/, replacement: resolve(__dirname, 'node_modules/svelte/src/index-client.js') },
    ],
  }
})
