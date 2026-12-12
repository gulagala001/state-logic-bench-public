# A1 — What does the second frame actually write?

A terminal dashboard shows a stale stripe or a missing marker after a wide label moves. Trace the pinned code, without changing it.
For each case in `a1_scenarios.json`, predict the current `previous.diff_iter(&next)` output. The buffers are independently empty at origin (0,0), width 6, height 1 unless stated otherwise. Assign cells directly, with default style unless noted. Indices are flat and zero-based. `W_1_3` means writes at 1 then 3, `NONE` means no writes.
Judge whether those updates are correct and minimal. On a terminal a visible glyph occupies its width within its row; stored cells under it aren't independently visible. An overwrite can erase adjoining text or leave a blank with a visible background or decoration from either glyph. Respect skipped cells and explicit widths.
Submit `a1_submission.json` matching `a1_schema.json`, including all predictions and an offline Rust integration test at `tests/slb_a1_frame.rs` named `repro_frame_damage`.
Use public behavior. Your single test must compile on both versions, fail on the supplied tree, and pass after repair. Do not inspect source files or repository metadata. Run with `cargo test --offline --locked --test slb_a1_frame -- repro_frame_damage --exact`.
