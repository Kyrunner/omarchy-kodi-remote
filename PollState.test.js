const assert = require("node:assert/strict")
const P = require("./PollState.js")

const KEY_A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
const KEY_B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
const KEY_C = "cccccccccccccccccccccccccccccccc"
const URI_A = "file:///tmp/cache/" + KEY_A + ".png"
const URI_B = "file:///tmp/cache/" + KEY_B + ".png"

function pollPayload(opts) {
  return JSON.stringify(Object.assign({
    ok: true,
    error: "",
    volume: 50,
    muted: false,
    passthrough: false,
    players: []
  }, opts || {}))
}

// 1. Poll publishes playback & volume state immediately while starting the
//    bounded artwork worker independently; subsequent control state updates
//    continue publishing even while artwork is still in flight.
{
  let s = P.initialState()
  let r = P.requestRefresh(s, 1000, "periodic")
  assert.equal(r.startPoll, true)
  s = r.state

  const playerA = {
    playerid: 1,
    title: "Example Film",
    paused: false,
    poster_url: "",
    poster_key: KEY_A,
    poster_pending: true
  }
  let fin = P.pollStreamFinished(s, pollPayload({ volume: 65, muted: false, players: [playerA] }), 1020)
  assert.equal(fin.publish, true)
  assert.equal(fin.ok, true)
  assert.equal(fin.volume, 65)
  assert.equal(fin.muted, false)
  assert.equal(fin.players[0].title, "Example Film")
  assert.equal(fin.players[0].poster_url, "")
  assert.equal(fin.startArtwork, true)
  assert.equal(fin.startPoll, false)
  s = fin.state
  let currentPlayers = fin.players

  let ex = P.pollExited(s, 1021)
  assert.equal(ex.startPoll, false)
  s = ex.state

  // While artwork is STILL running, a second poll publishes updated volume/mute
  // without waiting for artwork and without spawning a second artwork worker.
  r = P.requestRefresh(s, 2000, "explicit")
  assert.equal(r.startPoll, true)
  s = r.state

  fin = P.pollStreamFinished(s, pollPayload({ volume: 40, muted: true, players: [playerA] }), 2020)
  assert.equal(fin.publish, true)
  assert.equal(fin.volume, 40)
  assert.equal(fin.muted, true)
  assert.equal(fin.startArtwork, false)
  s = fin.state
  currentPlayers = fin.players
  s = P.pollExited(s, 2021).state

  // Artwork finally finishes and merges local file:/// URI into currentPlayers.
  const artRaw = JSON.stringify({
    ok: true,
    error: "",
    posters: { [KEY_A]: URI_A }
  })
  const artFin = P.artworkStreamFinished(s, artRaw, currentPlayers, 3500)
  assert.equal(artFin.playersChanged, true)
  assert.equal(artFin.players[0].poster_url, URI_A)
  assert.equal(artFin.players[0].poster_pending, false)
  assert.equal(artFin.startArtwork, false)
  s = artFin.state
  currentPlayers = artFin.players

  const artEx = P.artworkExited(s, currentPlayers, 3501)
  assert.equal(artEx.startArtwork, false)
}

// 2. Post-control refresh NEVER skips an active poll (streamFinished first,
//    then pollExited): stale pre-control payload is ignored and the queued
//    confirming poll launches immediately upon process exit.
{
  let s = P.initialState()
  let r = P.requestRefresh(s, 1000, "periodic")
  assert.equal(r.startPoll, true)
  s = r.state

  let c1 = P.controlStarted(s)
  assert.equal(c1.stopSettle, true)
  s = c1.state

  let c2 = P.controlFinished(s)
  assert.equal(c2.restartSettle, true)
  s = c2.state

  let settle = P.requestRefresh(s, 1500, "settle")
  assert.equal(settle.startPoll, false)
  assert.equal(settle.state.pollPending, true)
  s = settle.state

  let fin1 = P.pollStreamFinished(s, pollPayload({ muted: false }), 1600)
  assert.equal(fin1.publish, false)
  assert.equal(fin1.startPoll, false)
  s = fin1.state

  let ex1 = P.pollExited(s, 1601)
  assert.equal(ex1.startPoll, true)
  s = ex1.state

  let fin2 = P.pollStreamFinished(s, pollPayload({ muted: true }), 1630)
  assert.equal(fin2.publish, true)
  assert.equal(fin2.muted, true)
  assert.equal(fin2.startPoll, false)
}

// 3. Same post-control race with reversed Qt signal ordering (pollExited first,
//    then pollStreamFinished).
{
  let s = P.initialState()
  s = P.requestRefresh(s, 1000, "periodic").state
  s = P.controlStarted(s).state
  s = P.controlFinished(s).state
  s = P.requestRefresh(s, 1500, "settle").state
  assert.equal(s.pollPending, true)

  let ex1 = P.pollExited(s, 1600)
  assert.equal(ex1.startPoll, false)
  s = ex1.state

  let fin1 = P.pollStreamFinished(s, pollPayload({ volume: 90 }), 1601)
  assert.equal(fin1.publish, false)
  assert.equal(fin1.startPoll, true)
  s = fin1.state

  let fin2 = P.pollStreamFinished(s, pollPayload({ volume: 85 }), 1630)
  assert.equal(fin2.publish, true)
  assert.equal(fin2.volume, 85)
}

// 4. Pre-control poll finishing during control/settle window does NOT overwrite
//    state, and periodic ticks during settle are deferred to the settle poll.
{
  let s = P.initialState()
  s = P.requestRefresh(s, 1000, "periodic").state
  s = P.controlStarted(s).state

  let fin = P.pollStreamFinished(s, pollPayload({ muted: false }), 1050)
  assert.equal(fin.publish, false)
  s = fin.state
  s = P.pollExited(s, 1051).state

  s = P.controlFinished(s).state

  let tick = P.requestRefresh(s, 1200, "periodic")
  assert.equal(tick.startPoll, false)
  s = tick.state

  let settle = P.requestRefresh(s, 1500, "settle")
  assert.equal(settle.startPoll, true)
  s = settle.state

  let fin2 = P.pollStreamFinished(s, pollPayload({ muted: true }), 1520)
  assert.equal(fin2.publish, true)
  assert.equal(fin2.muted, true)
}

// 5. Explicit refresh during active poll queues follow-up rather than dropping.
{
  let s = P.initialState()
  s = P.requestRefresh(s, 1000, "periodic").state
  let exp = P.requestRefresh(s, 1050, "explicit")
  assert.equal(exp.startPoll, false)
  assert.equal(exp.state.pollPending, true)
  s = exp.state

  let fin = P.pollStreamFinished(s, pollPayload({ volume: 50 }), 1100)
  assert.equal(fin.publish, true)
  assert.equal(fin.startPoll, false)
  s = fin.state

  let ex = P.pollExited(s, 1101)
  assert.equal(ex.startPoll, true)
}

// 6. Artwork failure applies per-key cooldown (no retry storm), never breaks
//    players, and immediately fetches when playback switches to a new key.
{
  let s = P.initialState()
  const pA = { playerid: 1, title: "Item A", poster_url: "", poster_key: KEY_A, poster_pending: true }
  s = P.requestRefresh(s, 1000, "periodic").state
  let fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 1020)
  assert.equal(fin.startArtwork, true)
  s = fin.state
  let players = fin.players
  s = P.pollExited(s, 1021).state

  let artFin = P.artworkStreamFinished(s, '{"ok":false,"error":"timed out","posters":{}}', players, 4000)
  assert.equal(artFin.playersChanged, false)
  assert.equal(artFin.startArtwork, false)
  s = artFin.state
  let artEx = P.artworkExited(s, players, 4001)
  assert.equal(artEx.startArtwork, false)
  s = artEx.state

  s = P.requestRefresh(s, 9000, "periodic").state
  fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 9020)
  assert.equal(fin.publish, true)
  assert.equal(fin.startArtwork, false)
  s = fin.state
  s = P.pollExited(s, 9021).state

  const pB = { playerid: 1, title: "Item B", poster_url: "", poster_key: KEY_B, poster_pending: true }
  s = P.requestRefresh(s, 14000, "periodic").state
  fin = P.pollStreamFinished(s, pollPayload({ players: [pB] }), 14020)
  assert.equal(fin.startArtwork, true)
  s = fin.state
  players = fin.players
  s = P.pollExited(s, 14021).state

  let artB = P.artworkStreamFinished(s, JSON.stringify({ ok: true, posters: { [KEY_B]: URI_B } }), players, 14500)
  assert.equal(artB.playersChanged, true)
  s = artB.state
  players = artB.players
  s = P.artworkExited(s, players, 14501).state

  s = P.requestRefresh(s, 4000 + P.ARTWORK_RETRY_COOLDOWN_MS + 100, "periodic").state
  fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 4000 + P.ARTWORK_RETRY_COOLDOWN_MS + 120)
  assert.equal(fin.startArtwork, true)
}

// 7. Item switch while artwork is running launches a follow-up artwork fetch
//    for the new item as soon as the active artwork worker finishes.
{
  let s = P.initialState()
  const pA = { playerid: 1, title: "Item A", poster_url: "", poster_key: KEY_A, poster_pending: true }
  const pB = { playerid: 1, title: "Item B", poster_url: "", poster_key: KEY_B, poster_pending: true }

  s = P.requestRefresh(s, 1000, "periodic").state
  let fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 1020)
  assert.equal(fin.startArtwork, true)
  s = fin.state
  s = P.pollExited(s, 1021).state

  s = P.requestRefresh(s, 2000, "periodic").state
  fin = P.pollStreamFinished(s, pollPayload({ players: [pB] }), 2020)
  assert.equal(fin.startArtwork, false)
  s = fin.state
  let players = fin.players
  s = P.pollExited(s, 2021).state

  let artFin = P.artworkStreamFinished(s, JSON.stringify({ ok: true, posters: { [KEY_A]: URI_A } }), players, 2500)
  assert.equal(artFin.playersChanged, false)
  assert.equal(artFin.startArtwork, false)
  s = artFin.state

  let artEx = P.artworkExited(s, players, 2501)
  assert.equal(artEx.startArtwork, true)
  assert.deepEqual(artEx.state.artworkAttemptedKeys, [KEY_B])
}

// 8. Zero poster flicker when artwork completes while a poll is in flight, and
//    strict local poster URI + 32-hex key validation.
{
  let s = P.initialState()
  const pA = { playerid: 1, title: "Item A", poster_url: "", poster_key: KEY_A, poster_pending: true }

  s = P.requestRefresh(s, 1000, "periodic").state
  let fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 1020)
  s = fin.state
  let players = fin.players
  s = P.pollExited(s, 1021).state

  s = P.requestRefresh(s, 2000, "periodic").state

  let artFin = P.artworkStreamFinished(
    s,
    JSON.stringify({
      ok: true,
      posters: {
        [KEY_A]: URI_A,
        [KEY_B]: "https://evil.example.com/" + KEY_B + ".png",
        "__proto__": URI_A,
        "constructor": URI_A
      }
    }),
    players,
    2050
  )
  assert.equal(artFin.playersChanged, true)
  assert.equal(artFin.players[0].poster_url, URI_A)
  assert.equal(artFin.state.posterMap[KEY_B], undefined)
  assert.equal(Object.prototype.hasOwnProperty.call(artFin.state.posterMap, "__proto__"), false)
  assert.equal(Object.prototype.hasOwnProperty.call(artFin.state.posterMap, "constructor"), false)
  s = artFin.state
  s = P.artworkExited(s, artFin.players, 2051).state

  let fin2 = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 2080)
  assert.equal(fin2.publish, true)
  assert.equal(fin2.players[0].poster_url, URI_A)
  assert.equal(fin2.players[0].poster_pending, false)
  assert.equal(fin2.startArtwork, false)

  // Strict safeLocalPoster checks: reject traversal, percent-encoding, query, fragment, bad ext, short hash.
  assert.equal(P.safeLocalPoster(URI_A), URI_A)
  for (const bad of [
    "https://evil.example.com/" + KEY_A + ".png",
    "file:///tmp/cache/short.png",
    "file:///tmp/cache/" + KEY_A + ".svg",
    "file:///tmp/../etc/" + KEY_A + ".png",
    "file:///tmp/%2e%2e/" + KEY_A + ".png",
    "file:///tmp/%2f" + KEY_A + ".png",
    "file:///tmp/%5c" + KEY_A + ".png",
    "file:///tmp/cache/" + KEY_A + ".png?x=1",
    "file:///tmp/cache/" + KEY_A + ".png#frag",
    "file:///tmp/cache/" + KEY_A + "\n.png",
  ]) {
    assert.equal(P.safeLocalPoster(bad), "", "should reject: " + bad)
  }
}

// 9. Prototype-key collision protection, MAX_PLAYERS cap, and backward-clock eviction.
{
  let s = P.initialState()
  s = P.requestRefresh(s, 5000, "periodic").state
  const many = []
  for (let i = 0; i < 8; i++) {
    many.push({
      playerid: i + 1,
      title: "Title\n" + i,
      poster_url: i === 0 ? URI_A : "",
      poster_key: i === 0 ? KEY_A : (i === 1 ? "__proto__" : KEY_B),
      poster_pending: true
    })
  }
  let fin = P.pollStreamFinished(s, pollPayload({ volume: 250, players: many }), 5020)
  assert.equal(fin.players.length, P.MAX_PLAYERS)
  assert.equal(fin.volume, 100)
  assert.equal(fin.players[0].title, "Title 0")
  assert.equal(fin.players[1].poster_key, "")
  assert.equal(fin.players[1].poster_pending, false)
  assert.equal(fin.state.posterMap[KEY_A].uri, URI_A)

  // Backward clock jump evicts posterMap entry instead of keeping it indefinitely.
  s = P.pollExited(fin.state, 5021).state
  s = P.requestRefresh(s, 1000, "periodic").state
  let finBack = P.pollStreamFinished(s, pollPayload({ players: [] }), 1020)
  assert.equal(finBack.state.posterMap[KEY_A], undefined)
}

// 10. Watchdog recovery for stuck poll, stuck artwork, and stuck control processes.
{
  // Poll watchdog: resets stuck poll, publishes timed out, ignores late zombie stream,
  // and launches queued pollPending immediately if one was waiting.
  let s = P.initialState()
  s = P.requestRefresh(s, 1000, "periodic").state
  assert.equal(P.canStartPoll(s), false)

  let to = P.pollTimedOut(s, 21000)
  assert.equal(to.publish, true)
  assert.equal(to.ok, false)
  assert.equal(to.error, "timed out")
  assert.equal(to.startPoll, false)
  assert.equal(P.canStartPoll(to.state), true)

  // Late zombie stream from killed process is ignored.
  let late = P.pollStreamFinished(to.state, pollPayload({ volume: 99 }), 21050)
  assert.equal(late.publish, false)
  assert.equal(late.startPoll, false)

  // Queued refresh while poll is stuck launches immediately when watchdog fires.
  s = P.requestRefresh(to.state, 22000, "periodic").state
  s = P.requestRefresh(s, 25000, "explicit").state
  assert.equal(s.pollPending, true)
  let toQueued = P.pollTimedOut(s, 42000)
  assert.equal(toQueued.publish, true)
  assert.equal(toQueued.startPoll, true)
  assert.equal(P.canStartPoll(toQueued.state), false)

  // Artwork watchdog: resets stuck artwork, puts attempted key on cooldown,
  // ignores late zombie stream, and picks up a newly pending different key.
  let s2 = P.initialState()
  const pA = { playerid: 1, title: "A", poster_url: "", poster_key: KEY_A, poster_pending: true }
  const pC = { playerid: 1, title: "C", poster_url: "", poster_key: KEY_C, poster_pending: true }
  s2 = P.requestRefresh(s2, 1000, "periodic").state
  let f = P.pollStreamFinished(s2, pollPayload({ players: [pA] }), 1020)
  assert.equal(f.startArtwork, true)
  s2 = P.pollExited(f.state, 1021).state

  let artTo = P.artworkTimedOut(s2, [pA], 16000)
  assert.equal(P.canStartArtwork(artTo.state), true)
  assert.equal(artTo.startArtwork, false)
  assert.equal(artTo.state.failedPosterAt[KEY_A], 16000)

  let lateArt = P.artworkStreamFinished(artTo.state, JSON.stringify({ ok: true, posters: { [KEY_A]: URI_A } }), [pA], 16050)
  assert.equal(lateArt.playersChanged, false)

  // If player switched to KEY_C while KEY_A hung, artworkTimedOut starts KEY_C.
  s2 = P.requestRefresh(s2, 2000, "periodic").state
  let artToSwitch = P.artworkTimedOut(s2, [pC], 16000)
  assert.equal(artToSwitch.startArtwork, true)
  assert.deepEqual(artToSwitch.state.artworkAttemptedKeys, [KEY_C])

  // Control watchdog: clears controlInFlight and requests settle poll.
  let s3 = P.initialState()
  s3 = P.controlStarted(s3).state
  assert.equal(s3.controlInFlight, true)
  let ctrlTo = P.controlTimedOut(s3)
  assert.equal(ctrlTo.state.controlInFlight, false)
  assert.equal(ctrlTo.state.settlePending, true)
  assert.equal(ctrlTo.restartSettle, true)
}

console.log("PollState: all assertions passed")
