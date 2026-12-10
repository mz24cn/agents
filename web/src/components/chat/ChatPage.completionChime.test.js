/**
 * Wiring guard: the completion chime is fed by the page's own knowledge of runs,
 * not by a guess of its own.
 *
 * The announcer (``lib/completion-sound.js``) is right about what a verdict means
 * and about ringing once; what it cannot be tested for on its own is **where the
 * page tells it things**. Those seams are invisible in the browser in the worst
 * way -- a chime that never sounds, or one that sounds when the user is staring
 * at the answer, or the same round ringing from both the stream and the status
 * event. So each seam is pinned here.
 */
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

const source = readFileSync(join(__dirname, 'ChatPage.svelte'), 'utf8')

/**
 * Body of a function, up to the closing brace at the function's own indentation.
 * The indentation is captured because some of these are nested inside others
 * (``migrateKey`` lives inside ``_doSend``), and a fixed indent would either stop
 * short or swallow half the enclosing function.
 */
function functionBody(name) {
  const match = source.match(new RegExp(`( *)function ${name}\\([^)]*\\) \\{[\\s\\S]*?\\n\\1\\}`))
  expect(match, `${name} not found`).toBeTruthy()
  return match[0]
}

describe('ChatPage 完成提示音的接线', () => {
  it('状态事件里的收尾走 chimeForStatus，并标明这是后端的判决', () => {
    // The verdict is what decides success vs failure; a stream's [DONE] does not.
    expect(source).toMatch(
      /taskChime\.ended\(sid, chimeForStatus\(data\.status\), \{[\s\S]{0,160}authoritative: true, status: data\.status,/,
    )
  })

  it('status 事件说在跑，就记下这一轮在跑', () => {
    const streaming = source.match(/if \(data\.status === 'streaming'\) \{[\s\S]*?\n {10}\}/)
    expect(streaming, "the 'streaming' status branch was not found").toBeTruthy()
    expect(streaming[0]).toMatch(/taskChime\.started\(sid\)/)
  })

  it('重连快照里在跑的一轮也算在跑', () => {
    // A run that started before this page loaded, or while its events channel was
    // down, would otherwise end unheard.
    const snapshot = source.match(/if \(status === 'streaming'\) \{[\s\S]*?\n {12}\}/)
    expect(snapshot, "the init-snapshot 'streaming' branch was not found").toBeTruthy()
    expect(snapshot[0]).toMatch(/taskChime\.started\(sid\)/)
  })

  it('软暂停收尾不出声，但要把排着的兜底结算掉', () => {
    const paused = source.match(/else if \(data\.status === 'paused'\) \{[\s\S]*?\n {10}\}/)
    expect(paused, "the 'paused' status branch was not found").toBeTruthy()
    expect(paused[0]).toMatch(/taskChime\.ended\(sid, null, \{ authoritative: true, status: data\.status \}\)/)
  })

  it('本页读到的流读完了只是一次猜测：不带 authoritative', () => {
    const done = functionBody('onStreamDone')
    expect(done).toMatch(/taskChime\.ended\(keyRef\.key, CHIME_SUCCESS\)/)
    // The verdict arrives a moment after [DONE]; a guess that skips the grace
    // window would ring "finished" for a round that ended in an error.
    expect(done).not.toMatch(/authoritative/)
  })

  it('流报错而会话根本没起过 id，才算这一轮失败', () => {
    const err = functionBody('onStreamErr')
    const failureAt = err.indexOf('taskChime.ended(keyRef.key, CHIME_FAILURE)')
    expect(failureAt).toBeGreaterThan(-1)
    // Every path that hands the session to a retained stream returns before this:
    // the run is still going there, and ringing would be ringing mid-round.
    expect(err.indexOf('subscribeToExistingSession(sid, { handoff: true })')).toBeLessThan(failureAt)
  })

  it('盯住一个会话不等于这一轮在跑：只有后端说在跑才算', () => {
    // Opening a finished session gets an immediate [DONE] from the retained
    // stream; without the guard the chime would announce the session's past.
    expect(source).toMatch(/if \(backendStreamingSessions\.has\(sid\)\) taskChime\.started\(sid\)/)
  })

  it('会话 id 一换，追踪跟着换', () => {
    const migrate = functionBody('migrateKey')
    expect(migrate).toMatch(/taskChime\.retarget\(keyRef\.key, newKey\)/)
    expect(migrate.indexOf('taskChime.retarget')).toBeLessThan(migrate.indexOf('migrateSessionStoreKey'))
  })

  it('离开页面时排着的兜底铃声丢掉', () => {
    const destroy = source.match(/onDestroy\(\(\) => \{[\s\S]*?\n {2}\}\)/)
    expect(destroy, 'onDestroy not found').toBeTruthy()
    expect(destroy[0]).toMatch(/taskChime\.cancelPending\(\)/)
  })

  it('挂载时先把铃声取好，最小化窗口里结束的那一轮不必等窗口恢复', () => {
    // 隐藏/被遮挡的页面不会去加载媒体：第一次出声若同时是第一次取 mp3，声音会
    // 晚到"用户已经回来了"那一刻。预热要排在事件通道打开之前。
    const mount = source.match(/onMount\(\(\) => \{[\s\S]*?\n {2}\}\)/)
    expect(mount, 'onMount not found').toBeTruthy()
    expect(mount[0]).toMatch(/preloadChimes\(\)/)
    expect(mount[0].indexOf('preloadChimes()')).toBeLessThan(mount[0].indexOf('subscribeSessionEvents('))
  })

  it('设置页有开关，且中英文都有文案', () => {
    const setup = readFileSync(join(__dirname, '..', 'setup', 'SetupPage.svelte'), 'utf8')
    expect(setup).toMatch(/cycleSoundMode/)
    expect(setup).toMatch(/SOUND_MODE_GLYPH\[soundMode\]/)
    const libDir = join(__dirname, '..', '..', 'lib')
    const dictionaries = ['i18n-zh.js', 'i18n-en.js']
      .map(file => readFileSync(join(libDir, file), 'utf8'))
    for (const dictionary of dictionaries) {
      for (const key of ['soundModeTip', 'soundModeOff', 'soundModeBackground', 'soundModeAlways']) {
        expect(dictionary, `${key} missing`).toMatch(new RegExp(`${key}:\\s*'[^']+'`))
      }
    }
  })
})
