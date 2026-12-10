/**
 * The courtesy sound a finished round makes.
 *
 * A generation that ends while the user is looking at something else is
 * invisible: the tab sits in another window, the conversation is one row in the
 * sidebar, or the round simply ran long enough that nobody stayed. Two chimes say
 * what happened without asking for the desktop-notification permission, which is
 * the wrong instrument for a service on a LAN box: ``success`` for a round that
 * finished on its own terms, ``failure`` for one that ended with an error turn.
 *
 * Three decisions live here, and each is testable on its own:
 *
 *   * what a session status *means* -- ``chimeForStatus``. The backend's
 *     ``done_*`` statuses are the authority (``session-facts.js`` reads the same
 *     ones for the sidebar's colour); the local stream callbacks are a second
 *     reporter of the same fact, not a second event;
 *   * whether this tab may make a sound right now -- ``shouldChime``: off, only
 *     while the tab is in the background, or always;
 *   * the fact that **one round has exactly one chime** -- the announcer. One
 *     ending arrives through the stream that carried it *and* through the global
 *     status events (and, for a session started before this page loaded, only
 *     through the events). The announcer therefore tracks which runs it saw
 *     *start* here and answers an ending once: an end for a run it never saw
 *     running is a stale snapshot or a duplicate report, and stays silent.
 *
 * The clips themselves are static frontend assets in ``web/public``: Vite copies
 * them into ``web/dist`` and the backend's static handler serves them, exactly
 * like ``/logo.svg`` — no endpoint to write and no authorization to thread
 * through a media URL. The trade is that changing a clip means rebuilding the
 * frontend, not dropping a file into a data directory. A missing clip stays
 * silence too: the static handler answers an unknown path with ``index.html``,
 * which an ``<audio>`` element cannot decode — no dialog, no error row, nothing
 * to dismiss.
 */

/** What the user picks in the settings top bar; persisted per browser, not per session. */
export const SOUND_MODES = ['off', 'background', 'always']
export const DEFAULT_SOUND_MODE = 'background'
export const SOUND_MODE_STORAGE_KEY = 'completion_sound_mode'

export const CHIME_SUCCESS = 'success'
export const CHIME_FAILURE = 'failure'

// The clips live in web/public and are addressed the way /logo.svg is. They stay
// here rather than in api.js because they are not /v1 calls -- and
// tests/test_completion_chimes.py reads exactly these literals to prove the
// asset behind each one is committed.
const CHIME_SOURCES = {
  [CHIME_SUCCESS]: '/success.mp3',
  [CHIME_FAILURE]: '/failure.mp3',
}

/** Chime URL; empty for an unknown name, which callers treat as silence. */
export function chimeUrl(name) {
  return CHIME_SOURCES[name] || ''
}

/**
 * How long an ending reported by a stream waits for the backend's own status
 * frame before it plays its own guess. Long enough for a same-process publish
 * (the frame is enqueued right after the stream's ``[DONE]``), short enough that
 * a tab whose events channel is away still hears something.
 */
export const STATUS_GRACE_MS = 600

/**
 * A session status -> the chime it deserves, or ``null`` for "not an ending".
 *
 * ``done_error_*`` is the backend's terminal status for a round that produced an
 * error turn, and ``done_interrupted_no_result`` for one that produced nothing at
 * all -- both are the failure chime. Every other plain ``done_*`` is a round that
 * finished on its own terms. The rest is silence, each for its own reason:
 * ``done_pausing_*`` is the stop the user asked for, and
 * ``done_interrupted_awaiting_input`` is not an ending at all -- that generation
 * paused so a client-side tool could answer, and continues a moment later.
 */
export function chimeForStatus(status) {
  const value = String(status || '')
  if (!value.startsWith('done_')) return null
  if (value.startsWith('done_error')) return CHIME_FAILURE
  if (value.startsWith('done_pausing')) return null
  if (value === 'done_interrupted_awaiting_input') return null
  if (value.startsWith('done_interrupted')) return CHIME_FAILURE
  return CHIME_SUCCESS
}

/** Off / only in the background / always. Unknown values read as the default. */
export function normalizeSoundMode(mode) {
  return SOUND_MODES.includes(mode) ? mode : DEFAULT_SOUND_MODE
}

export function readSoundMode() {
  try {
    if (typeof localStorage === 'undefined') return DEFAULT_SOUND_MODE
    return normalizeSoundMode(localStorage.getItem(SOUND_MODE_STORAGE_KEY))
  } catch {
    // Storage disabled (private mode, hardened browser): the default still works.
    return DEFAULT_SOUND_MODE
  }
}

export function writeSoundMode(mode) {
  const normalized = normalizeSoundMode(mode)
  try {
    localStorage?.setItem(SOUND_MODE_STORAGE_KEY, normalized)
  } catch { /* not persistable, still in effect for this page */ }
  return normalized
}

/**
 * Whether a finished round may be heard here and now.
 *
 * ``background`` is the default rather than ``always``: the chime exists to
 * reach a user who is *not* watching this tab. Playing it while they sit in
 * front of the streaming answer adds noise to something they can already see.
 */
export function shouldChime({ mode = readSoundMode(), hidden = false } = {}) {
  if (mode === 'always') return true
  if (mode === 'background') return !!hidden
  return false
}

const audioCache = new Map()

/** Test seam (same shape as api.js's ``__reset*ForTests`` helpers). */
export function __resetChimeCacheForTests() {
  audioCache.clear()
}

/**
 * Play one chime, reusing the element (and its decoded, cached bytes) afterwards.
 *
 * Returns whether the browser took the request. A browser that refuses outright
 * (no user gesture yet) throws here, and the next round asks again -- which is the
 * point of not caching a refusal: the tab gets unlocked the moment the user types
 * anything, and a courtesy sound must never turn into an error dialog or a
 * permanently muted session. A refusal that arrives asynchronously (the play
 * promise rejecting once the media is examined) is too late to report, so it is
 * swallowed.
 */
export function playChime(name, { createAudio = (src) => new Audio(src), urlFor = chimeUrl } = {}) {
  const src = name ? urlFor(name) : ''
  if (!src) return false
  let audio = audioCache.get(name)
  if (!audio) {
    try {
      audio = createAudio(src)
    } catch {
      return false
    }
    audioCache.set(name, audio)
  }
  try {
    // Rewind instead of replacing the element: a chime played twice in a row
    // (two rounds ending) must start from its first note both times.
    audio.currentTime = 0
    const played = audio.play()
    if (played && typeof played.catch === 'function') played.catch(() => {})
  } catch {
    // No media support in this runtime, or the element refused outright.
    return false
  }
  return true
}

/**
 * Warm both elements while the page is still in front of the user.
 *
 * A round that ends in a minimized window is the worst possible moment to start
 * asking for the clip: a hidden or occluded page does not get its media loaded,
 * so the first ``play()`` there is answered only when the window comes back --
 * the sound arrives after the user already came back, which is precisely the
 * case the chime exists for. Fetching (and letting the element decode) early
 * costs two small static GETs at page load and turns the later play into a
 * rewind. Loading needs no user gesture; only playback does.
 *
 * Returns the chimes it warmed, so a caller can tell a warm-up from a no-op.
 */
export function preloadChimes({ createAudio = (src) => new Audio(src), urlFor = chimeUrl } = {}) {
  const warmed = []
  for (const name of [CHIME_SUCCESS, CHIME_FAILURE]) {
    const src = urlFor(name)
    if (!src || audioCache.has(name)) continue
    try {
      const audio = createAudio(src)
      audio.preload = 'auto'
      audio.load()
      audioCache.set(name, audio)
      warmed.push(name)
    } catch {
      // No media support here: playChime would have found the same thing.
    }
  }
  return warmed
}

/**
 * One chime per round, whichever path reported its ending first.
 *
 * ``started`` / ``ended`` are fed from the places the page already learns about
 * runs -- sending a message, the global status events, the stream this tab was
 * reading -- so the announcer holds no opinion of its own about what is running,
 * only the set it was told about. Two reporters, and they disagree about one
 * thing:
 *
 *   * a status event (``authoritative: true``) **is** the backend's verdict: it
 *     says ``done_error_*`` or ``done_success_unread``, and the announcer plays
 *     immediately;
 *   * a stream that closed says "this round is over here" without knowing
 *     whether the round errored, and the backend's status frame usually lands a
 *     moment *after* the stream's ``[DONE]``. So that report waits
 *     ``graceMs``: if the status frame turns up, it replaces the guess; if the
 *     events channel is away -- the one case the fallback exists for -- the
 *     guess plays, and a round whose frames never arrive at all stays silent.
 *
 * An ending reported by a stream for a run this tab never saw starting is a
 * stale snapshot or a duplicate report, and stays silent; the backend's verdict
 * is trusted even for a run that started in another tab, because that report is
 * never a guess. One verdict per run is kept by the status it was reported under:
 * the same status can be re-broadcast for a session that is already sitting in it
 * (a late subscriber, an overlapping handoff), and a round that is heard twice is
 * a round the user did not finish twice.
 */
export function createTaskEndAnnouncer({
  play = playChime,
  mode = readSoundMode,
  hidden = () => (typeof document !== 'undefined' && document.hidden),
  graceMs = STATUS_GRACE_MS,
  timer = { set: (fn, ms) => setTimeout(fn, ms), clear: (handle) => clearTimeout(handle) },
} = {}) {
  /** Runs this tab knows are going, by session key. */
  const running = new Set()
  /** Endings reported by a stream, waiting to see whether a status frame refines them. */
  const waiting = new Map()
  /** Endings already heard for a run, keyed by session: the status it ended on. */
  const settled = new Map()

  const keyOf = (sessionId) => String(sessionId ?? '')

  function announce(key, chime) {
    const held = waiting.get(key)
    if (held) {
      timer.clear(held.handle)
      waiting.delete(key)
    }
    if (!chime) return false
    if (!shouldChime({ mode: mode(), hidden: hidden() })) return false
    return play(chime)
  }

  return {
    /** A run this tab knows about: the stream it started, or a status event. */
    started(sessionId) {
      const key = keyOf(sessionId)
      if (!key) return
      running.add(key)
      // A new run may end on the same status the last one did -- two clean
      // rounds in a row are both ``done_success_unread``, and both are heard.
      settled.delete(key)
    },

    /**
     * The run ended. *chime* is ``success`` / ``failure`` / ``null`` for an
     * ending that is not heard (a soft pause the user asked for, a generation
     * that only stepped aside for a client-side tool).
     *
     * ``status`` is the session status the ending was reported under, and it is
     * what makes one round make one sound: the same status can be re-broadcast
     * for a session that is already sitting in it, and that is not a second
     * ending. Only a run that starts again may be heard to end again --
     * ``started`` clears the memory.
     *
     * Returns whether this call played the chime.
     */
    ended(sessionId, chime, { authoritative = false, status = null } = {}) {
      const key = keyOf(sessionId)
      if (!key) return false
      const token = status == null ? null : String(status)
      if (authoritative && token !== null && settled.get(key) === token) return false
      if (!running.has(key) && !waiting.has(key) && !authoritative) return false
      if (waiting.has(key)) {
        if (!authoritative) return false   // the same ending, reported twice
        // A verdict is not a second ending, it is the first one with the
        // outcome filled in.
        settled.set(key, token)
        return announce(key, chime)
      }
      running.delete(key)
      if (authoritative) settled.set(key, token)
      if (!chime) return false
      if (!authoritative) {
        waiting.set(key, { handle: timer.set(() => announce(key, chime), graceMs) })
        return false
      }
      return announce(key, chime)
    },

    isRunning(sessionId) {
      return running.has(keyOf(sessionId))
    },

    /**
     * The run moved to another key -- a session that was ``__new__`` when the
     * request went out, or one whose id the backend replaced. Whatever was
     * already tracked follows it, so the ending is still recognised as this
     * tab's own run.
     */
    retarget(oldSessionId, newSessionId) {
      const from = keyOf(oldSessionId)
      const to = keyOf(newSessionId)
      if (!from || !to || from === to) return
      if (running.delete(from)) running.add(to)
      const held = waiting.get(from)
      if (held) {
        waiting.delete(from)
        waiting.set(to, held)
      }
      if (settled.has(from)) settled.set(to, settled.get(from))
    },

    /** Drop pending fallbacks (page teardown): a chime nobody is listening for. */
    cancelPending() {
      for (const held of waiting.values()) timer.clear(held.handle)
      waiting.clear()
    },
  }
}
