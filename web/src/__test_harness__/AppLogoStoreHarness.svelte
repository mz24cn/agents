<script>
  /**
   * 只服务于测试的宿主组件（不属于应用代码，没有任何应用侧 import，因此不会进产物）。
   *
   * MessageList / AppLogo 通过 getContext('appLogoStore') 取应用级 logo store，测试要
   * 复现“会话切换 → MessageList 实例被重建”这个场景，就必须有一个真实父组件把 store
   * 放进 context（直接 mount MessageList 时 getContext 返回 undefined，订阅分支根本不执行，
   * 泄漏就测不出来）。
   */
  import { setContext } from 'svelte'
  import MessageList from '../components/chat/MessageList.svelte'

  let { store, messages = [] } = $props()
  // 测试替身：props 每次挂载就是这一份，故意直接装到 context/ref 上（不是业务组件）。
  // svelte-ignore state_referenced_locally
  setContext('appLogoStore', store)
</script>

<MessageList {messages} />
