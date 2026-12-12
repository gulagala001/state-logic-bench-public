# Keep a live listening queue seamless on a small device
Design `Player` in `src/lib.rs`. A queue lists occurrences, not unique songs; editing it alone never starts an idle player.
Jump plays the chosen occurrence from the beginning, even the one already playing. Stop frees the device and clears pause.
Follow the live order without wrapping. Moving the current occurrence must not interrupt it; if removed, continue from the first surviving playable successor in the old order.
Start preparing the selected item immediately. Once started, even while paused, have the next playable item preparing or ready. You may also preload anywhere ahead in the playable suffix.
Don't reload a prepared handoff or restart work still needed for either of those positions. Start ready music in the same event, never overlapping two songs.
Pause holds playback in place, including across changes of selection. Continue buffering; resume without replaying what was heard.
A failed occurrence is skipped until the user explicitly jumps to it. A silent load becomes a failure after a full patience interval waiting as the selected item.
Keep at most one deck per occurrence. Release spent and out-of-path decks in the same event. Late or duplicate device events must never take over, skip a song, or undo a user action.
If nothing remains, fall silent and free every deck. A later jump must work without rebuilding the player.
Use the standard library and the device ports in `src/contract.rs`; choose your own scheduling and ownership model.
