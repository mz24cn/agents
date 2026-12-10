// @vitest-environment jsdom
/**
 * A completion chime can fail a user in three directions: it rings for a session
 * that is not running, it rings twice for one round, or it rings in their face
 * while they are already looking at the answer. These tests hold the line on all
 * three, plus the contract the sound depends on: the URL the audio element asks
 * the static file server for.
 *
 * The audio element here is a fake -- whether the clip in web/public is really a
 * clip is guarded by tests/test_completion_chimes.py. And the clock is a fake, so
 * no test sleeps and none depends on timing.
 */
import { describe, it, expect } from 'vitest'
import {
  chimeUrl,
  CHIME_FAILURE,
  CHIME_SUCCESS,
  DEFAULT_SOUND_MODE,
  SOUND_MODES,
  SOUND_MODE_STORAGE_KEY,
  STATUS_GRACE_MS,
  chimeForStatus,
  createTaskEndAnnouncer,
  playChime,
  preloadChimes,
  readSoundMode,
  shouldChime,
  writeSoundMode,
  __resetChimeCacheForTests,
} from './completion-sound.js'

class FakeAudio {
  static instances = []
  static played = []
  constructor(src) {
    this.src = src
    this.currentTime = 0
    FakeAudio.instances.push(this)
  }
  load() { this.loaded = (this.loaded || 0) + 1 }
  addEventListener() {}
  play() {
    FakeAudio.played.push(this.src)
    return Promise.resolve()
  }
}

function useFakeAudio() {
  FakeAudio.instances = []
  FakeAudio.played = []
  globalThis.Audio = FakeAudio
  __resetChimeCacheForTests()
}

/** A clock the test drives by hand. */
function fakeTimer() {
  const scheduled = new Map()
  let next = 0
  return {
    timer: {
      set: (fn, ms) => { next += 1; scheduled.set(next, { fn, ms }); return next },
      clear: (handle) => { scheduled.delete(handle) },
    },
    pending: () => scheduled.size,
    delays: () => [...scheduled.values()].map(entry => entry.ms),
    fireAll: () => {
      const due = [...scheduled.values()]
      scheduled.clear()
      for (const entry of due) entry.fn()
    },
  }
}

/** An announcer whose playback and clock the test can see into. */
function harness({ mode = 'always', hidden = false, graceMs = STATUS_GRACE_MS } = {}) {
  const played = []
  const clock = fakeTimer()
  const announcer = createTaskEndAnnouncer({
    play: (chime) => { played.push(chime); return true },
    mode: () => mode,
    hidden: () => hidden,
    graceMs,
    timer: clock.timer,
  })
  return { announcer, played, clock }
}

describe('铃声的来路', () => {
  it('铃声是 web/public 下的静态文件，不经过后端接口', () => {
    expect(chimeUrl(CHIME_SUCCESS)).toBe('/success.mp3')
    expect(chimeUrl(CHIME_FAILURE)).toBe('/failure.mp3')
  })

  it('认不出的名字不播，也不去要一个不存在的资源', () => {
    useFakeAudio()
    expect(playChime('victory')).toBe(false)
    expect(playChime('')).toBe(false)
    expect(FakeAudio.instances).toEqual([])
  })

  it('同一个铃声复用同一个音频元素：第二次从第一个音开始，而不是新建一个', () => {
    useFakeAudio()
    expect(playChime(CHIME_SUCCESS)).toBe(true)
    FakeAudio.instances[0].currentTime = 99
    expect(playChime(CHIME_SUCCESS)).toBe(true)
    expect(FakeAudio.instances.length).toBe(1)
    expect(FakeAudio.instances[0].currentTime).toBe(0)
    expect(FakeAudio.played).toEqual(['/success.mp3', '/success.mp3'])
  })

  it('浏览器拒绝自动播放时不抛异常，下一轮再试一次', () => {
    useFakeAudio()
    // The first play() call is where the browser says no (no gesture yet).
    const original = FakeAudio.prototype.play
    FakeAudio.prototype.play = function () { throw new Error('autoplay policy') }
    expect(playChime(CHIME_FAILURE)).toBe(false)
    FakeAudio.prototype.play = original
    // A refusal is not remembered: once the tab is unlocked the next round rings.
    expect(playChime(CHIME_FAILURE)).toBe(true)
    expect(FakeAudio.played).toEqual(['/failure.mp3'])
  })
})

describe('铃声要提前备好', () => {
  // 最小化的窗口里结束一轮，是提示音最要紧的一次，也是最糟的一次取资源的时机：
  // 隐藏/被遮挡的页面不会去加载媒体，出声要等到窗口恢复。所以趁页面看得见先取好。
  it('页面可见时就把两个音频元素取好，出声那一刻只差倒带', () => {
    useFakeAudio()
    expect(preloadChimes()).toEqual([CHIME_SUCCESS, CHIME_FAILURE])
    expect(FakeAudio.instances.map(a => a.src)).toEqual(['/success.mp3', '/failure.mp3'])
    expect(FakeAudio.instances.map(a => a.preload)).toEqual(['auto', 'auto'])
    expect(FakeAudio.instances.map(a => a.loaded)).toEqual([1, 1])
    // 预热只是取资源，不是出声。
    expect(FakeAudio.played).toEqual([])
    // 真正要响时不再新建元素，也不再取资源。
    expect(playChime(CHIME_SUCCESS)).toBe(true)
    expect(FakeAudio.instances.length).toBe(2)
    expect(FakeAudio.instances.map(a => a.loaded)).toEqual([1, 1])
    expect(FakeAudio.played).toEqual(['/success.mp3'])
  })

  it('已经备好的不重复取', () => {
    useFakeAudio()
    preloadChimes()
    expect(preloadChimes()).toEqual([])
    expect(FakeAudio.instances.length).toBe(2)
  })

  it('这个运行时放不出声音时，预热也只是安静', () => {
    useFakeAudio()
    const original = globalThis.Audio
    globalThis.Audio = function () { throw new Error('no media support') }
    expect(preloadChimes()).toEqual([])
    expect(playChime(CHIME_SUCCESS)).toBe(false)
    globalThis.Audio = original
  })
})

describe('什么时候响', () => {
  it('默认只在页面不在眼前时响', () => {
    localStorage.clear()
    expect(readSoundMode()).toBe(DEFAULT_SOUND_MODE)
    expect(DEFAULT_SOUND_MODE).toBe('background')
  })

  it('选择存下来读回来还是同一个；认不出的值退回默认', () => {
    writeSoundMode('off')
    expect(readSoundMode()).toBe('off')
    writeSoundMode('always')
    expect(readSoundMode()).toBe('always')
    writeSoundMode('loud')
    expect(readSoundMode()).toBe(DEFAULT_SOUND_MODE)
    localStorage.setItem(SOUND_MODE_STORAGE_KEY, 'unexpected')
    expect(readSoundMode()).toBe(DEFAULT_SOUND_MODE)
    expect(SOUND_MODES).toEqual(['off', 'background', 'always'])
  })

  it('三种模式各自的条件', () => {
    expect(shouldChime({ mode: 'always', hidden: false })).toBe(true)
    expect(shouldChime({ mode: 'always', hidden: true })).toBe(true)
    expect(shouldChime({ mode: 'background', hidden: true })).toBe(true)
    expect(shouldChime({ mode: 'background', hidden: false })).toBe(false)
    expect(shouldChime({ mode: 'off', hidden: true })).toBe(false)
    // A mode nobody chose (a typo, a mode from a future version) is silence,
    // not a surprise chime.
    expect(shouldChime({ mode: 'desktop-only', hidden: true })).toBe(false)
    expect(shouldChime({ mode: null, hidden: true })).toBe(false)
  })

  it('软暂停不出声：用户自己叫停的一轮不需要被通知', () => {
    const { announcer, played, clock } = harness()
    announcer.started('s1')
    announcer.ended('s1', null, { authoritative: true, status: 'paused' })
    clock.fireAll()
    expect(played).toEqual([])
    // A stream report of the same ending arriving late stays silent too.
    announcer.ended('s1', CHIME_SUCCESS)
    clock.fireAll()
    expect(played).toEqual([])
  })
})

describe('一次结束只响一声', () => {
  it('后端的判决直接响', () => {
    const { announcer, played, clock } = harness()
    announcer.started('s1')
    announcer.ended('s1', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    clock.fireAll()
    expect(played).toEqual([CHIME_SUCCESS])
  })

  it('页面自己的流不知道结果，等一小会儿让判决先说', () => {
    const { announcer, played, clock } = harness()
    announcer.started('s1')
    expect(announcer.ended('s1', CHIME_SUCCESS)).toBe(false)
    expect(played).toEqual([])
    expect(clock.pending()).toBe(1)
    expect(clock.delays()).toEqual([STATUS_GRACE_MS])
    clock.fireAll()
    expect(played).toEqual([CHIME_SUCCESS])
  })

  it('判决在等待窗口里到了，就用判决，不再自己猜', () => {
    const { announcer, played, clock } = harness()
    announcer.started('s1')
    announcer.ended('s1', CHIME_SUCCESS)
    announcer.ended('s1', CHIME_FAILURE, { authoritative: true, status: 'done_error_interrupted' })
    clock.fireAll()
    expect(played).toEqual([CHIME_FAILURE])
  })

  it('同一个状态被重新广播时不会响第二声', () => {
    const { announcer, played, clock } = harness()
    announcer.started('s1')
    announcer.ended('s1', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    announcer.ended('s1', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    clock.fireAll()
    expect(played).toEqual([CHIME_SUCCESS])
  })

  it('新一轮起跑之后，同样的收尾状态再响一次', () => {
    const { announcer, played, clock } = harness()
    announcer.started('s1')
    announcer.ended('s1', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    announcer.started('s1')
    announcer.ended('s1', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    clock.fireAll()
    expect(played).toEqual([CHIME_SUCCESS, CHIME_SUCCESS])
  })

  it('两条流都报告结束，也只排一次', () => {
    const { announcer, played, clock } = harness()
    announcer.started('s1')
    announcer.ended('s1', CHIME_SUCCESS)
    announcer.ended('s1', CHIME_SUCCESS)
    expect(clock.pending()).toBe(1)
    clock.fireAll()
    expect(played).toEqual([CHIME_SUCCESS])
  })

  it('别的标签页起的一轮，判决照样响', () => {
    const { announcer, played, clock } = harness()
    announcer.ended('from-another-tab', CHIME_FAILURE, { authoritative: true, status: 'done_success_unread' })
    clock.fireAll()
    expect(played).toEqual([CHIME_FAILURE])
  })

  it('自己没起过、也没在读的一轮，流的"结束"不作数', () => {
    const { announcer, played, clock } = harness()
    announcer.ended('unknown', CHIME_SUCCESS)
    clock.fireAll()
    expect(played).toEqual([])
    expect(clock.pending()).toBe(0)
  })

  it('会话换了 id，追踪跟着走', () => {
    const { announcer, played, clock } = harness()
    announcer.started('__new__')
    announcer.retarget('__new__', 'real-id')
    expect(announcer.isRunning('real-id')).toBe(true)
    announcer.ended('real-id', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    clock.fireAll()
    expect(played).toEqual([CHIME_SUCCESS])
  })

  it('关声音时一声都不响', () => {
    const { announcer, played, clock } = harness({ mode: 'off' })
    announcer.started('s1')
    announcer.ended('s1', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    announcer.started('s2')
    announcer.ended('s2', CHIME_FAILURE)
    clock.fireAll()
    expect(played).toEqual([])
  })

  it('页面在眼前时"仅后台"不响，"总是"才响', () => {
    const inFront = harness({ mode: 'background', hidden: false })
    inFront.announcer.started('s1')
    inFront.announcer.ended('s1', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    inFront.clock.fireAll()
    expect(inFront.played).toEqual([])

    const away = harness({ mode: 'background', hidden: true })
    away.announcer.started('s2')
    away.announcer.ended('s2', CHIME_SUCCESS, { authoritative: true, status: 'done_success_unread' })
    away.clock.fireAll()
    expect(away.played).toEqual([CHIME_SUCCESS])
  })

  it('离开页面时排着的兜底铃声丢掉', () => {
    const { announcer, played, clock } = harness()
    announcer.started('s1')
    announcer.ended('s1', CHIME_SUCCESS)
    expect(clock.pending()).toBe(1)
    announcer.cancelPending()
    clock.fireAll()
    expect(played).toEqual([])
  })
})

describe('状态与铃声的对应', () => {
  it('出错的一轮出失败铃', () => {
    expect(chimeForStatus('done_error_interrupted')).toBe(CHIME_FAILURE)
    expect(chimeForStatus('done_error_stream_exception')).toBe(CHIME_FAILURE)
    expect(chimeForStatus('done_error_stream_error')).toBe(CHIME_FAILURE)
    expect(chimeForStatus('done_error_model_call_failed')).toBe(CHIME_FAILURE)
    // A round that produced no assistant message at all is not a success either.
    expect(chimeForStatus('done_interrupted_no_result')).toBe(CHIME_FAILURE)
  })

  it('正常收尾出成功铃', () => {
    expect(chimeForStatus('done_success_unread')).toBe(CHIME_SUCCESS)
  })

  it('还在继续的一轮、用户叫停的一轮不出声', () => {
    expect(chimeForStatus('done_interrupted_awaiting_input')).toBeNull()
    expect(chimeForStatus('done_pausing_interrupted')).toBeNull()
    expect(chimeForStatus('done_pausing_no_result')).toBeNull()
    expect(chimeForStatus('streaming')).toBeNull()
    expect(chimeForStatus('paused')).toBeNull()
    expect(chimeForStatus(null)).toBeNull()
  })
})
