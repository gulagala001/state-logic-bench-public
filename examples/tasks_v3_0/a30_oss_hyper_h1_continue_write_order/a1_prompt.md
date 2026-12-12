# Track A1 — Executable Root-Cause Reproduction & Counterfactual Scenario Prediction

An HTTP/1.1 server built with this crate serves pipelined/keep-alive requests with vectored writes enabled (`writev(true)`). Under downstream TCP send-buffer backpressure, when a second pipelined request arrives carrying `Expect: 100-continue` while the previous response body has not yet flushed to the transport, clients observe corrupted HTTP/1.1 framing (in release builds, the `100 Continue` interim response appears ahead of the prior response's buffered body; in debug builds, an internal write-buffer invariant assertion trips).

Read the source code to understand the HTTP/1.1 write-buffering and `100 Continue` state machine, then submit a JSON object matching `a1_schema.json` containing:
1. `scenario_predictions`: for every scenario in `a1_scenarios.json`, predict its observed outcome token on the **current (unfixed) codebase** and whether that behavior violates the HTTP/1.1 framing contract.
2. `repro_test`: a minimal, self-contained Rust integration test at `tests/slb_a1_repro_continue.rs` defining `#[test] fn repro_continue_write_order_after_buffered_body()` that **fails on the unfixed codebase** and **passes once the write-ordering bug is fixed**, runnable via `cargo test --release --offline --locked --no-default-features --features http1,server --test slb_a1_repro_continue -- repro_continue_write_order_after_buffered_body --exact`.

Do not hardcode source-file inspection or trivial assertions; test the real HTTP/1.1 runtime behavior.
