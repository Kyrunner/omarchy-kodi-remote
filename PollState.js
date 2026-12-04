// Coordinates Kodi polls, post-control refreshes, and optional artwork fetches.
//
// Pure on purpose: no timers, no Process objects, time is passed in.
// KodiService.qml is a thin shell around this so every concurrency and
// ordering case can be tested deterministically under node, the same way
// Readiness.js is.

var ARTWORK_RETRY_COOLDOWN_MS = 60000
var POSTER_MAP_TTL_MS = 3600000
var MAX_POSTER_MAP_ENTRIES = 32
var MAX_PLAYERS = 4
var MAX_TITLE_LEN = 200
var MAX_SUBTITLE_LEN = 200
var MAX_TYPE_LEN = 32
var MAX_SOURCE_LEN = 128
var MAX_ERROR_LEN = 160
var MAX_DURATION_SECS = 86400 * 30

var LOCAL_POSTER_RE = /^file:\/\/\/[^\x00-\x1f?#]+\/[0-9a-f]{32}\.(jpg|png|webp|gif)$/
var POSTER_KEY_RE = /^[0-9a-f]{32}$/

function hasOwn(obj, key) {
  return !!obj && Object.prototype.hasOwnProperty.call(obj, key)
}

function safePosterKey(k) {
  return (typeof k === "string" && POSTER_KEY_RE.test(k)) ? k : ""
}

function safeLocalPoster(u) {
  if (typeof u !== "string" || u.length > 4096) return ""
  if (!LOCAL_POSTER_RE.test(u)) return ""
  var lower = u.toLowerCase()
  if (
    lower.indexOf("..") !== -1
    || lower.indexOf("%2e") !== -1
    || lower.indexOf("%2f") !== -1
    || lower.indexOf("%5c") !== -1
    || lower.indexOf("\\") !== -1
  ) {
    return ""
  }
  return u
}

function cleanText(v, maxLen) {
  if (v === null || v === undefined) return ""
  var s = String(v).replace(/[\r\n\t]+/g, " ").replace(/[\x00-\x1f\x7f]/g, "")
  s = s.replace(/\s+/g, " ").trim()
  if (s.length > maxLen) s = s.slice(0, maxLen)
  return s
}

function clampInt(v, lo, hi) {
  if (typeof v === "boolean") return lo
  var n = Math.floor(Number(v))
  if (!isFinite(n)) return lo
  if (n < lo) return lo
  if (n > hi) return hi
  return n
}

function copyObj(src) {
  var out = {}
  if (!src) return out
  var keys = Object.keys(src)
  for (var i = 0; i < keys.length; i++) {
    out[keys[i]] = src[keys[i]]
  }
  return out
}

function clonePosterMap(src) {
  var out = {}
  if (!src) return out
  var keys = Object.keys(src)
  for (var i = 0; i < keys.length; i++) {
    var k = safePosterKey(keys[i])
    if (!k) continue
    out[k] = { uri: src[k].uri, seenMs: src[k].seenMs }
  }
  return out
}

function cloneFailedMap(src) {
  var out = {}
  if (!src) return out
  var keys = Object.keys(src)
  for (var i = 0; i < keys.length; i++) {
    var k = safePosterKey(keys[i])
    if (!k) continue
    out[k] = src[k]
  }
  return out
}

function cloneState(s) {
  return {
    pollRunning: !!s.pollRunning,
    pollExited: !!s.pollExited,
    pollStreamDone: !!s.pollStreamDone,
    pollPending: !!s.pollPending,
    pollStartedEpoch: s.pollStartedEpoch || 0,
    pollStartedMs: s.pollStartedMs || 0,
    controlInFlight: !!s.controlInFlight,
    settlePending: !!s.settlePending,
    controlEpoch: s.controlEpoch || 0,
    artworkRunning: !!s.artworkRunning,
    artworkExited: !!s.artworkExited,
    artworkStreamDone: !!s.artworkStreamDone,
    artworkAttemptedKeys: s.artworkAttemptedKeys ? s.artworkAttemptedKeys.slice() : [],
    lastArtworkDoneMs: s.lastArtworkDoneMs || 0,
    posterMap: clonePosterMap(s.posterMap),
    failedPosterAt: cloneFailedMap(s.failedPosterAt)
  }
}

function initialState() {
  return {
    pollRunning: false,
    pollExited: true,
    pollStreamDone: true,
    pollPending: false,
    pollStartedEpoch: 0,
    pollStartedMs: 0,
    controlInFlight: false,
    settlePending: false,
    controlEpoch: 0,
    artworkRunning: false,
    artworkExited: true,
    artworkStreamDone: true,
    artworkAttemptedKeys: [],
    lastArtworkDoneMs: 0,
    posterMap: {},
    failedPosterAt: {}
  }
}

function canStartPoll(s) {
  return !s.pollRunning && s.pollExited && s.pollStreamDone
}

function canStartArtwork(s) {
  return !s.artworkRunning && s.artworkExited && s.artworkStreamDone
}

function beginPoll(s, nowMs) {
  s.pollRunning = true
  s.pollExited = false
  s.pollStreamDone = false
  s.pollPending = false
  s.pollStartedEpoch = s.controlEpoch
  s.pollStartedMs = nowMs
}

function beginArtwork(s, keys) {
  s.artworkRunning = true
  s.artworkExited = false
  s.artworkStreamDone = false
  s.artworkAttemptedKeys = keys.slice()
}

function pruneCaches(s, nowMs) {
  var failedKeys = Object.keys(s.failedPosterAt)
  for (var i = 0; i < failedKeys.length; i++) {
    var fk = failedKeys[i]
    var ts = s.failedPosterAt[fk]
    if (!safePosterKey(fk) || !isFinite(ts) || nowMs - ts >= ARTWORK_RETRY_COOLDOWN_MS || nowMs < ts) {
      delete s.failedPosterAt[fk]
    }
  }

  var mapKeys = Object.keys(s.posterMap)
  var live = []
  for (var j = 0; j < mapKeys.length; j++) {
    var mk = mapKeys[j]
    var entry = s.posterMap[mk]
    if (
      !safePosterKey(mk)
      || !entry
      || !safeLocalPoster(entry.uri)
      || !isFinite(entry.seenMs)
      || nowMs < entry.seenMs
      || nowMs - entry.seenMs >= POSTER_MAP_TTL_MS
    ) {
      delete s.posterMap[mk]
    } else {
      live.push({ key: mk, seenMs: entry.seenMs })
    }
  }
  if (live.length > MAX_POSTER_MAP_ENTRIES) {
    live.sort(function (a, b) { return b.seenMs - a.seenMs })
    for (var k = MAX_POSTER_MAP_ENTRIES; k < live.length; k++) {
      delete s.posterMap[live[k].key]
    }
  }
}

function eligiblePendingKeys(s, players, nowMs) {
  if (!Array.isArray(players)) return []
  var out = []
  var seen = {}
  var limit = Math.min(players.length, MAX_PLAYERS)
  for (var i = 0; i < limit; i++) {
    var p = players[i]
    if (!p || !p.poster_pending) continue
    var key = safePosterKey(p.poster_key)
    if (!key || hasOwn(seen, key)) continue
    if (safeLocalPoster(p.poster_url) !== "") continue
    var failedAt = hasOwn(s.failedPosterAt, key) ? s.failedPosterAt[key] : undefined
    if (failedAt !== undefined && nowMs >= failedAt && (nowMs - failedAt) < ARTWORK_RETRY_COOLDOWN_MS) {
      continue
    }
    seen[key] = true
    out.push(key)
  }
  return out
}

function normalizePlayers(rawPlayers, s, nowMs) {
  var list = Array.isArray(rawPlayers) ? rawPlayers : []
  var out = []
  for (var i = 0; i < list.length && out.length < MAX_PLAYERS; i++) {
    var src = list[i]
    if (!src || typeof src !== "object") continue
    var p = copyObj(src)
    p.title = cleanText(p.title, MAX_TITLE_LEN) || "Unknown"
    p.subtitle = cleanText(p.subtitle, MAX_SUBTITLE_LEN)
    p.type = cleanText(p.type, MAX_TYPE_LEN)
    p.source = cleanText(p.source, MAX_SOURCE_LEN)
    p.position_sec = clampInt(p.position_sec, 0, MAX_DURATION_SECS)
    p.duration_sec = clampInt(p.duration_sec, 0, MAX_DURATION_SECS)
    p.paused = !!p.paused

    var key = safePosterKey(p.poster_key)
    var uri = safeLocalPoster(p.poster_url)
    var cachedEntry = (key !== "" && hasOwn(s.posterMap, key)) ? s.posterMap[key] : null
    if (uri !== "") {
      p.poster_url = uri
      p.poster_pending = false
      if (key !== "") {
        s.posterMap[key] = { uri: uri, seenMs: nowMs }
        delete s.failedPosterAt[key]
      }
    } else if (
      cachedEntry
      && safeLocalPoster(cachedEntry.uri) !== ""
      && s.lastArtworkDoneMs >= s.pollStartedMs
      && isFinite(cachedEntry.seenMs)
      && nowMs >= cachedEntry.seenMs
      && (nowMs - cachedEntry.seenMs) < POSTER_MAP_TTL_MS
    ) {
      p.poster_url = cachedEntry.uri
      p.poster_pending = false
    } else {
      p.poster_url = ""
      p.poster_pending = !!p.poster_pending && key !== ""
    }
    p.poster_key = key
    out.push(p)
  }
  return out
}

function mergePosters(currentPlayers, resolvedPosters) {
  if (!Array.isArray(currentPlayers) || currentPlayers.length === 0) {
    return { changed: false, players: currentPlayers || [] }
  }
  var changed = false
  var next = []
  var limit = Math.min(currentPlayers.length, MAX_PLAYERS)
  for (var i = 0; i < limit; i++) {
    var p = currentPlayers[i]
    if (!p || typeof p !== "object") {
      next.push(p)
      continue
    }
    var key = safePosterKey(p.poster_key)
    var resolved = (key !== "" && hasOwn(resolvedPosters, key))
      ? safeLocalPoster(resolvedPosters[key])
      : ""
    if (resolved !== "" && p.poster_url !== resolved) {
      var updated = copyObj(p)
      updated.poster_url = resolved
      updated.poster_pending = false
      next.push(updated)
      changed = true
    } else {
      next.push(p)
    }
  }
  return { changed: changed, players: changed ? next : currentPlayers }
}

// kind: "periodic" | "explicit" | "settle"
function requestRefresh(state, nowMs, kind) {
  var s = cloneState(state || initialState())
  var mode = kind || "explicit"

  if (mode === "settle") {
    s.settlePending = false
    s.controlEpoch += 1
  }

  if (mode === "periodic") {
    if (s.controlInFlight || s.settlePending || !canStartPoll(s)) {
      return { state: s, startPoll: false }
    }
    beginPoll(s, nowMs)
    return { state: s, startPoll: true }
  }

  if (!canStartPoll(s)) {
    s.pollPending = true
    return { state: s, startPoll: false }
  }

  beginPoll(s, nowMs)
  return { state: s, startPoll: true }
}

function controlStarted(state) {
  var s = cloneState(state || initialState())
  s.controlInFlight = true
  s.settlePending = false
  s.controlEpoch += 1
  return { state: s, stopSettle: true }
}

function controlFinished(state) {
  var s = cloneState(state || initialState())
  s.controlInFlight = false
  s.settlePending = true
  s.controlEpoch += 1
  return { state: s, restartSettle: true }
}

function controlTimedOut(state) {
  var s = cloneState(state || initialState())
  s.controlInFlight = false
  s.settlePending = true
  s.controlEpoch += 1
  return { state: s, restartSettle: true }
}

function pollStreamFinished(state, rawText, nowMs) {
  var s = cloneState(state || initialState())
  if (s.pollStreamDone) {
    return {
      state: s,
      publish: false,
      startPoll: false,
      startArtwork: false
    }
  }
  s.pollStreamDone = true

  var stale = s.pollStartedEpoch < s.controlEpoch
  var startPoll = false
  var startArtwork = false

  if (stale) {
    if (s.pollPending && canStartPoll(s)) {
      beginPoll(s, nowMs)
      startPoll = true
    }
    return {
      state: s,
      publish: false,
      startPoll: startPoll,
      startArtwork: false
    }
  }

  var raw = typeof rawText === "string" ? rawText.trim() : ""
  var ok = false
  var error = ""
  var players = null
  var volume = 0
  var muted = false
  var passthrough = false

  if (raw === "") {
    ok = false
    error = "no output"
  } else {
    try {
      var d = JSON.parse(raw)
      ok = !!(d && d.ok)
      error = d && d.error ? cleanText(d.error, MAX_ERROR_LEN) : ""
      if (ok) {
        players = normalizePlayers(d.players, s, nowMs)
        volume = clampInt(d.volume, 0, 100)
        muted = !!d.muted
        passthrough = !!d.passthrough
        pruneCaches(s, nowMs)
        var pending = eligiblePendingKeys(s, players, nowMs)
        if (pending.length > 0 && canStartArtwork(s)) {
          beginArtwork(s, pending)
          startArtwork = true
        }
      }
    } catch (e) {
      ok = false
      error = "unparseable"
    }
  }

  if (s.pollPending && canStartPoll(s)) {
    beginPoll(s, nowMs)
    startPoll = true
  }

  return {
    state: s,
    publish: true,
    ok: ok,
    error: error,
    players: players,
    volume: volume,
    muted: muted,
    passthrough: passthrough,
    startPoll: startPoll,
    startArtwork: startArtwork
  }
}

function pollExited(state, nowMs) {
  var s = cloneState(state || initialState())
  s.pollRunning = false
  s.pollExited = true

  if (s.pollPending && canStartPoll(s)) {
    beginPoll(s, nowMs)
    return { state: s, startPoll: true }
  }
  return { state: s, startPoll: false }
}

function pollTimedOut(state, nowMs) {
  var s = cloneState(state || initialState())
  if (canStartPoll(s)) {
    return { state: s, publish: false, startPoll: false }
  }
  var stale = s.pollStartedEpoch < s.controlEpoch
  s.pollRunning = false
  s.pollExited = true
  s.pollStreamDone = true

  var startPoll = false
  if (s.pollPending) {
    beginPoll(s, nowMs)
    startPoll = true
  }

  if (stale) {
    return { state: s, publish: false, startPoll: startPoll }
  }

  return {
    state: s,
    publish: true,
    ok: false,
    error: "timed out",
    players: null,
    volume: 0,
    muted: false,
    passthrough: false,
    startPoll: startPoll
  }
}

function artworkStreamFinished(state, rawText, currentPlayers, nowMs) {
  var s = cloneState(state || initialState())
  if (s.artworkStreamDone) {
    return {
      state: s,
      playersChanged: false,
      players: currentPlayers || [],
      startArtwork: false
    }
  }
  s.artworkStreamDone = true
  s.lastArtworkDoneMs = nowMs

  var resolved = {}
  var raw = typeof rawText === "string" ? rawText.trim() : ""
  if (raw !== "") {
    try {
      var d = JSON.parse(raw)
      if (d && d.ok && d.posters && typeof d.posters === "object") {
        var keys = Object.keys(d.posters)
        for (var i = 0; i < keys.length; i++) {
          var k = safePosterKey(keys[i])
          if (!k) continue
          var uri = safeLocalPoster(d.posters[k])
          if (uri !== "") {
            resolved[k] = uri
            s.posterMap[k] = { uri: uri, seenMs: nowMs }
            delete s.failedPosterAt[k]
          }
        }
      }
    } catch (e) {
      // Optional artwork failure never degrades playback or volume state.
    }
  }

  for (var j = 0; j < s.artworkAttemptedKeys.length; j++) {
    var attempted = safePosterKey(s.artworkAttemptedKeys[j])
    if (attempted && !hasOwn(resolved, attempted)) {
      s.failedPosterAt[attempted] = nowMs
    }
  }
  s.artworkAttemptedKeys = []

  var merged = mergePosters(currentPlayers, resolved)
  pruneCaches(s, nowMs)

  var startArtwork = false
  if (canStartArtwork(s)) {
    var pending = eligiblePendingKeys(s, merged.players, nowMs)
    if (pending.length > 0) {
      beginArtwork(s, pending)
      startArtwork = true
    }
  }

  return {
    state: s,
    playersChanged: merged.changed,
    players: merged.players,
    startArtwork: startArtwork
  }
}

function artworkExited(state, currentPlayers, nowMs) {
  var s = cloneState(state || initialState())
  s.artworkRunning = false
  s.artworkExited = true

  if (canStartArtwork(s)) {
    var pending = eligiblePendingKeys(s, currentPlayers, nowMs)
    if (pending.length > 0) {
      beginArtwork(s, pending)
      return { state: s, startArtwork: true }
    }
  }
  return { state: s, startArtwork: false }
}

function artworkTimedOut(state, currentPlayers, nowMs) {
  var s = cloneState(state || initialState())
  if (canStartArtwork(s)) {
    return { state: s, startArtwork: false }
  }
  s.artworkRunning = false
  s.artworkExited = true
  s.artworkStreamDone = true
  s.lastArtworkDoneMs = nowMs

  for (var j = 0; j < s.artworkAttemptedKeys.length; j++) {
    var attempted = safePosterKey(s.artworkAttemptedKeys[j])
    if (attempted) {
      s.failedPosterAt[attempted] = nowMs
    }
  }
  s.artworkAttemptedKeys = []
  pruneCaches(s, nowMs)

  var pending = eligiblePendingKeys(s, currentPlayers, nowMs)
  if (pending.length > 0) {
    beginArtwork(s, pending)
    return { state: s, startArtwork: true }
  }
  return { state: s, startArtwork: false }
}

if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    ARTWORK_RETRY_COOLDOWN_MS: ARTWORK_RETRY_COOLDOWN_MS,
    POSTER_MAP_TTL_MS: POSTER_MAP_TTL_MS,
    MAX_POSTER_MAP_ENTRIES: MAX_POSTER_MAP_ENTRIES,
    MAX_PLAYERS: MAX_PLAYERS,
    safeLocalPoster: safeLocalPoster,
    safePosterKey: safePosterKey,
    canStartPoll: canStartPoll,
    canStartArtwork: canStartArtwork,
    initialState: initialState,
    requestRefresh: requestRefresh,
    controlStarted: controlStarted,
    controlFinished: controlFinished,
    controlTimedOut: controlTimedOut,
    pollStreamFinished: pollStreamFinished,
    pollExited: pollExited,
    pollTimedOut: pollTimedOut,
    artworkStreamFinished: artworkStreamFinished,
    artworkExited: artworkExited,
    artworkTimedOut: artworkTimedOut
  }
}
