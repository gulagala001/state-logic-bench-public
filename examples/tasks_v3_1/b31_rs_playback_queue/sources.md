# Playback queue — engineering basis (not exported)

[Android Media3 playlists](https://developer.android.com/media/media3/exoplayer/playlists)
(updated 2026-09-08) describes seamless transitions, repeated media items and live
edits, including moving the playing item without restarting it. [Media3 preload
manager](https://developer.android.com/media/media3/exoplayer/preloading-media/preloadmanager/concepts)
(updated 2026-12-04) discusses the competing costs of speculation and handoff
delay, reuse of prepared sources and reprioritization after jumps.
[Player events](https://developer.android.com/media/media3/exoplayer/listening-to-player-events)
(updated 2026-11-09) describes transitions and playback errors.

This 2026-12-12 synthesis is not an Android API conformance test. The finite decks,
failure policy, foreground patience and arbitrarily late completions are explicit
benchmark assumptions. The measured handoff is zero additional preparation or
event turns, not an acoustic latency measurement. Unlike the historical single
decoder seek test, the controller must keep several preparations alive through
playlist edits, preserve progress, and autonomously find the next playable entry.
