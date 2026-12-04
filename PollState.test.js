const assert = require("node:assert/strict")
const P = require("./PollState.js")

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
    poster_key: "keyA",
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
    posters: { keyA: "file:///tmp/cache/keyA.png" }
  })
  const artFin = P.artworkStreamFinished(s, artRaw, currentPlayers, 3500)
  assert.equal(artFin.playersChanged, true)
  assert.equal(artFin.players[0].poster_url, "file:///tmp/cache/keyA.png")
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

  // Control starts & completes, then settle triggers while poll #1 is STILL active.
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

  // Poll #1 finishes stdout first: pre-control payload MUST NOT be published.
  let fin1 = P.pollStreamFinished(s, pollPayload({ muted: false }), 1600)
  assert.equal(fin1.publish, false)
  assert.equal(fin1.startPoll, false) // waits for pollExited so StdioCollector is clean
  s = fin1.state

  // Poll #1 exits -> queued post-control poll launches immediately!
  let ex1 = P.pollExited(s, 1601)
  assert.equal(ex1.startPoll, true)
  s = ex1.state

  // Poll #2 finishes -> authoritative post-control state is published!
  let fin2 = P.pollStreamFinished(s, pollPayload({ muted: true }), 1630)
  assert.equal(fin2.publish, true)
  assert.equal(fin2.muted, true)
  assert.equal(fin2.startPoll, false)
}

// 3. Same post-control race with reversed Qt signal ordering (pollExited first,
//    then pollStreamFinished): still never drops the queued post-control poll
//    and never restarts before stdout has drained.
{
  let s = P.initialState()
  s = P.requestRefresh(s, 1000, "periodic").state
  s = P.controlStarted(s).state
  s = P.controlFinished(s).state
  s = P.requestRefresh(s, 1500, "settle").state
  assert.equal(s.pollPending, true)

  // Process exits before stdout streamFinished fires: waits for stream drain.
  let ex1 = P.pollExited(s, 1600)
  assert.equal(ex1.startPoll, false)
  s = ex1.state

  // Stdout finishes draining: stale payload dropped, queued poll starts now!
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

  // Pre-control poll finishes while control is still running: ignored.
  let fin = P.pollStreamFinished(s, pollPayload({ muted: false }), 1050)
  assert.equal(fin.publish, false)
  s = fin.state
  s = P.pollExited(s, 1051).state

  s = P.controlFinished(s).state

  // Periodic tick during settle window does not start a pre-settle poll.
  let tick = P.requestRefresh(s, 1200, "periodic")
  assert.equal(tick.startPoll, false)
  s = tick.state

  // Settle fires -> starts confirming post-control poll.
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
  const pA = { playerid: 1, title: "Item A", poster_url: "", poster_key: "keyA", poster_pending: true }
  s = P.requestRefresh(s, 1000, "periodic").state
  let fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 1020)
  assert.equal(fin.startArtwork, true)
  s = fin.state
  let players = fin.players
  s = P.pollExited(s, 1021).state

  // Artwork times out / returns error JSON: players untouched, keyA cooled down.
  let artFin = P.artworkStreamFinished(s, '{"ok":false,"error":"timed out","posters":{}}', players, 4000)
  assert.equal(artFin.playersChanged, false)
  assert.equal(artFin.startArtwork, false)
  s = artFin.state
  let artEx = P.artworkExited(s, players, 4001)
  assert.equal(artEx.startArtwork, false)
  s = artEx.state

  // Next poll 5s later with same keyA does NOT re-spawn artwork inside cooldown.
  s = P.requestRefresh(s, 9000, "periodic").state
  fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 9020)
  assert.equal(fin.publish, true)
  assert.equal(fin.startArtwork, false)
  s = fin.state
  s = P.pollExited(s, 9021).state

  // Switching to item B (different poster_key) starts artwork immediately.
  const pB = { playerid: 1, title: "Item B", poster_url: "", poster_key: "keyB", poster_pending: true }
  s = P.requestRefresh(s, 14000, "periodic").state
  fin = P.pollStreamFinished(s, pollPayload({ players: [pB] }), 14020)
  assert.equal(fin.startArtwork, true)
  s = fin.state
  players = fin.players
  s = P.pollExited(s, 14021).state

  // Finish keyB artwork, then advance past cooldown: keyA is eligible again.
  let artB = P.artworkStreamFinished(s, '{"ok":true,"posters":{"keyB":"file:///tmp/keyB.png"}}', players, 14500)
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
  const pA = { playerid: 1, title: "Item A", poster_url: "", poster_key: "keyA", poster_pending: true }
  const pB = { playerid: 1, title: "Item B", poster_url: "", poster_key: "keyB", poster_pending: true }

  s = P.requestRefresh(s, 1000, "periodic").state
  let fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 1020)
  assert.equal(fin.startArtwork, true)
  s = fin.state
  s = P.pollExited(s, 1021).state

  // While artwork for keyA is still running, poll reports playback switched to keyB.
  s = P.requestRefresh(s, 2000, "periodic").state
  fin = P.pollStreamFinished(s, pollPayload({ players: [pB] }), 2020)
  assert.equal(fin.startArtwork, false) // bounded to one worker at a time
  s = fin.state
  let players = fin.players
  s = P.pollExited(s, 2021).state

  // Artwork finishes with keyA (did not fetch keyB): once exited, fetches keyB.
  let artFin = P.artworkStreamFinished(s, '{"ok":true,"posters":{"keyA":"file:///tmp/keyA.png"}}', players, 2500)
  assert.equal(artFin.playersChanged, false)
  assert.equal(artFin.startArtwork, false)
  s = artFin.state

  let artEx = P.artworkExited(s, players, 2501)
  assert.equal(artEx.startArtwork, true)
  assert.deepEqual(artEx.state.artworkAttemptedKeys, ["keyB"])
}

// 8. Zero poster flicker when artwork completes while a poll is in flight, and
//    non-file:/// URIs are rejected in both poll and artwork outputs.
{
  let s = P.initialState()
  const pA = { playerid: 1, title: "Item A", poster_url: "", poster_key: "keyA", poster_pending: true }

  s = P.requestRefresh(s, 1000, "periodic").state
  let fin = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 1020)
  s = fin.state
  let players = fin.players
  s = P.pollExited(s, 1021).state

  // Start poll #2 BEFORE artwork finishes.
  s = P.requestRefresh(s, 2000, "periodic").state

  // Artwork finishes at t=2050 with a valid file:/// URI and a disallowed https:// URI.
  let artFin = P.artworkStreamFinished(
    s,
    '{"ok":true,"posters":{"keyA":"file:///tmp/keyA.png","evil":"https://evil.example.com/x.png"}}',
    players,
    2050
  )
  assert.equal(artFin.playersChanged, true)
  assert.equal(artFin.players[0].poster_url, "file:///tmp/keyA.png")
  assert.equal(artFin.state.posterMap.evil, undefined)
  s = artFin.state
  s = P.artworkExited(s, artFin.players, 2051).state

  // Poll #2 finishes at t=2080 still reporting empty poster_url (it checked disk before t=2050).
  // PollState preserves the local poster resolved during poll #2 without flicker.
  let fin2 = P.pollStreamFinished(s, pollPayload({ players: [pA] }), 2080)
  assert.equal(fin2.publish, true)
  assert.equal(fin2.players[0].poster_url, "file:///tmp/keyA.png")
  assert.equal(fin2.players[0].poster_pending, false)
  assert.equal(fin2.startArtwork, false)

  // Remote poster_url injected in poll payload is stripped.
  s = P.pollExited(fin2.state, 2081).state
  s = P.requestRefresh(s, 3000, "periodic").state
  const pRemote = {
    playerid: 1,
    title: "Item C",
    poster_url: "https://evil.example.com/p.png",
    poster_key: "",
    poster_pending: false
  }
  let fin3 = P.pollStreamFinished(s, pollPayload({ players: [pRemote] }), 3020)
  assert.equal(fin3.players[0].poster_url, "")
}

console.log("PollState: all assertions passed")
