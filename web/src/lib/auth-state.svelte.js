import { t } from './i18n.svelte.js'
import { auth } from './api.js'

export const authDialog = $state({
  open: false,
  password: '',
  error: '',
  submitting: false,
})

let pendingLogin = null
let pendingResolve = null
let pendingReject = null

export function ensureAuthenticated() {
  if (pendingLogin) return pendingLogin
  authDialog.open = true
  authDialog.password = ''
  authDialog.error = ''
  authDialog.submitting = false
  pendingLogin = new Promise((resolve, reject) => {
    pendingResolve = resolve
    pendingReject = reject
  })
  return pendingLogin
}

function finishLogin(ok) {
  const resolve = pendingResolve
  const reject = pendingReject
  pendingLogin = null
  pendingResolve = null
  pendingReject = null
  authDialog.submitting = false
  if (ok) {
    authDialog.open = false
    authDialog.password = ''
    authDialog.error = ''
    if (resolve) resolve(true)
  } else {
    const err = new Error(t('authCancelled'))
    err.name = 'AuthCancelled'
    if (reject) reject(err)
  }
}

export async function submitAuthLogin() {
  if (authDialog.submitting) return
  authDialog.submitting = true
  authDialog.error = ''
  try {
    // 登录也走 api.js（§10 P1-13）：apiFetch 的「401 → 登录 → 重试」把 /v1/auth/login
    // 显式排除在外，就是为了让这条路径能挂在同一个 wrapper 下而不会自己套自己。
    await auth.login(authDialog.password)
    finishLogin(true)
  } catch (err) {
    if (err?.status) {
      // 后端答了但答错：只有 invalid_password 有专属文案，其余（429/500/…）不直接把
      // 后端文案丢给用户，和改动前 authErrorMessage(data) 的口径一致。
      authDialog.error = err.code === 'invalid_password' ? t('authInvalidPassword') : t('authLoginFailed')
    } else {
      // 请求根本没到后端（后端刚重启 / 断网）：这时 err.message 是「Failed to fetch」这类
      // 传输层原因，原样显示才有排查价值，改动前也是这么做的。
      authDialog.error = err?.message || t('authLoginFailed')
    }
    authDialog.submitting = false
  }
}

export function cancelAuthLogin() {
  finishLogin(false)
}
