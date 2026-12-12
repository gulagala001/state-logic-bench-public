# Keep a multiplayer room playable when connections drop

Design `MultiplayerRoomController` in `solution.py` for a turn-based game room. This is room and turn authority, not the rules of a particular board game.

**Lobby.** Let players join, leave, and toggle readiness. Only the connected host can start a match (with at least two ready, connected players) or remove another seat from the lobby. Playing a turn does not require being host.

**Host.** Keep a single host. Give a disconnected host time to get back; if they don't, pass authority to one connected player without waiting for another player request. A host who leaves loses authority. Returning after a handoff must not restore the old host's permissions.

**Turns.** Ready players in the match should get turns; joining the room does not by itself entitle a player to a turn. Only the connected player whose current turn it is can make a move; a move carries the turn the client saw and an action ID. Apply a legal move once and advance play. A retry or a move meant for an earlier turn (even an earlier match) must never change the current turn.

**Interruptions.** A brief disconnect and reconnect must not cost a player their seat or an otherwise unexpired turn, nor freeze other players' legitimate moves. If the turn player stays away or goes AFK, advance play without waiting for them. If too few players remain after grace, settle the match so players can ready up afresh for another. Choose your own bounded grace and turn timeout policy.

**Client view.** Publish room changes through `emit_room_state`: seats (including seats held for reconnect), the host, and phase (`lobby`, `playing`, or `settled`; returning to the lobby also settles play). Only a running match has an active turn player. The turn number clients see must identify that turn unambiguously across matches. Report the latest match's applied action IDs in order, starting empty for a fresh match. Notifications are up to you.

**Boundary.** Use the standard library and `contract.py`. Inputs arrive in delivery order; several may arrive at the same virtual time before the next tick. Use the supplied virtual clock, not wall-clock waits or backend internals.
