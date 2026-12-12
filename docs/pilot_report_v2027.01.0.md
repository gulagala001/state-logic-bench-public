# StateLogic-Bench `v2027.01.0` Empirical Evaluation Report (60 Multi-Language Tasks, Append-Only Delta Evaluation)

> **Full Snapshot**: [`examples/snapshots/v2027.01.0.public.json`](../examples/snapshots/v2027.01.0.public.json) (`80` public entries across `60` real-world tasks: `20 B / 20 C / 20 A1 / 20 A2` spanning **Python (`36`) · TypeScript/JS (`9`) · Go (`9`) · Rust (`6`)**)  
> **Full Snapshot SHA-256**: `7846c7585adff28a9879e45a75ecdf479cdf0648a3fa503411e94e56b97263d1` (cryptographically `parent_snapshot_sha256`-bound to untouched frozen `v2026.12.1` SHA `40ad973d2bae968f2cc14be256d8a8602b0cda05276e8e4cd2fc698387ba9cf7`)  
> **Delta Snapshot (Evaluated Here)**: [`examples/snapshots/v2027.01.0_delta.public.json`](../examples/snapshots/v2027.01.0_delta.public.json) (`32` entries across `24` new multi-language tasks: `8 B / 8 C v2_cli_daemon / 8 A1 / 8 A2`; SHA `3fccb284084956a7f9fb90d9fc5fcb38e13b249e7d7144b0313a9c4354e4499e`)  
> **Evaluation Date**: `2026-11-26` – `2026-11-27`  
> **Append-Only & Zero-Rerun Cost Discipline**: All `36` frozen Python tasks (`48` entries) from [`docs/pilot_report_v2026.12.1.md`](pilot_report_v2026.12.1.md) were **never modified and never re-run**. Only the `24` newly added multi-language tasks (`32` model invocations per model; Track C submitted once and offline-graded across `functional`, `concurrent`, and `crash_recovery`) were executed, saving >60% API cost while preserving exact methodological parity.  
> **Knowledge Cutoff Reference**: `2026-10-01` (`56 / 60` = **`93.3%`** Post-Cutoff overall; **`24 / 24` = `100.0%`** of newly added `v2.2` tasks are Post-Cutoff)  
> **Timeout Policy**: **Uncapped contestant wall-clock time** (`--no-contestant-timeout`, `contestant_timeout_seconds: null`); grader budgets unchanged  
> **Scoring Scope**: `summary_scope: "verified_snapshot"` via `slb summarize --snapshot examples/snapshots/v2027.01.0_delta.public.json --require-content-digest --track-a-joint --track-c-joint --knowledge-cutoff 2026-10-01`, combined with frozen `v2026.12.1` verified results  
> **Provenance & Isolation Disclosure**: Model runs executed on local macOS (`runner_isolation_mode: "local_host_runner"`, `official_eligible: false`), with raw artifacts permanently archived under local `bench-eval-vault/v2027.01.0_delta/`. Full 60-task Linux multi-language CI (Python 3.12 + Node 24 + Go 1.26 + Rust stable + Docker E2E + all 5 frozen snapshot digest checks) passed 100% on GitHub Actions CI Run `45888737892` (`test` `32m33s` PASS, `docker-e2e` `1m4s` PASS).

---

## 1. Combined 60-Task Multi-Language Leaderboard (`v2027.01.0`)

All `96 / 96` new multi-language model invocations (`3 models × 32 delta items`) plus `48` offline Track C concurrent/crash gradings completed with **0 timeouts**, **0 infrastructure errors**, and **0 `INVALID` submissions** (combined `240 / 240` model invocations across `v2026.12.1 + v2027.01.0-delta`).

| Rank | Model & Effort | Harness & Provider | Full 60 (`v2027.01.0`) | Post-Cutoff (`56`) | Delta 24 (`TS/Go/Rust`) | Track B (`20`) | Track C Joint (`20`, `F / Con / Crash`) | Track A Joint (`20`, `A1 / A2`) | Mean Wall (`80` items) | Token Usage (`80` items) |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | **`gpt-6.2-astra`** (`xhigh`) | `codex-exec` | **`51 / 60` (`85.0%`)** | **`47 / 56` (`83.9%`)** | **`20 / 24` (`83.3%`)** | **`19 / 20` (`95.0%`)** | **`16 / 20` (`80.0%`)** (`18 / 19 / 17`) | **`16 / 20` (`80.0%`)** (`16 / 20`) | `451.9s` (delta `302.3s`) | Codex **`5.81M`** (`72.6k`/item; delta `1.34M` / `41.8k`) |
| 2 | **`gpt-6.2-sol`** (`xhigh`) | `codex-exec` | **`46 / 60` (`76.7%`)** | **`44 / 56` (`78.6%`)** | **`20 / 24` (`83.3%`)** | **`19 / 20` (`95.0%`)** | `14 / 20` (`70.0%`) (`19 / 16 / 17`) | `13 / 20` (`65.0%`) (`15 / 17`) | **`423.2s`** (delta `344.6s`) | Codex **`7.20M`** (`90.0k`/item; delta `2.06M` / `64.2k`) |
| 3 | **`deepseek-v4.1-flash-1017`** (`max`) | `dsh-headless` (`bailian-token-plan`) | **`37 / 60` (`61.7%`)** | **`34 / 56` (`60.7%`)** | `15 / 24` (`62.5%`) | `12 / 20` (`60.0%`) | `15 / 20` (`75.0%`) (`19 / 18 / 18` — **#2!**) | `10 / 20` (`50.0%`) (`12 / 17`) | `1,102.2s` (delta `997.4s`) | DSH net **`23.90M`** (`298.8k`/item; delta net `8.76M`), raw `683.4M` (`96.5%` cache) |

---

## 2. Four-Language Performance Breakdown (`60` Tasks)

| Model | Python (`36`, Frozen `v2026.12.1`) | TypeScript / JS (`9`, `3B / 3C / 3A`) | Go (`9`, `3B / 3C / 3A`) | Rust (`6`, `2B / 2C / 2A`) | Combined (`60`) |
|---|---:|---:|---:|---:|---:|
| **`gpt-6.2-astra`** (`xhigh`) | **`31 / 36` (`86.1%`)** | **`9 / 9` (`100.0%`)** | **`7 / 9` (`77.8%`)** | `4 / 6` (`66.7%`) | **`51 / 60` (`85.0%`)** |
| **`gpt-6.2-sol`** (`xhigh`) | `26 / 36` (`72.2%`) | `8 / 9` (`88.9%`) | **`7 / 9` (`77.8%`)** | **`5 / 6` (`83.3%`)** | `46 / 60` (`76.7%`) |
| **`deepseek-v4.1-flash-1017`** (`max`) | `22 / 36` (`61.1%`) | `6 / 9` (`66.7%`) | `4 / 9` (`44.4%`) | **`5 / 6` (`83.3%`)** | `37 / 60` (`61.7%`) |

---

## 3. Four Key Empirical Findings

### 3.1 Paired `A1 ∧ A2` Prevented a 100% False-Saturation Illusion on Real Multi-Language Repos
Across all `8` newly added real-world multi-language OSS repositories (`nodejs/undici#6211`, `nodejs/undici#6245`, `websockets/ws#2359`, `tokio-rs/bytes#872`, `smol-rs/async-task#108`, `klauspost/compress#1359`, `klauspost/compress#1351`, `go-chi/chi#1213`):
- **All three models swept `8 / 8` (`100.0%`) on zero-spoiler Track A2 bug repair.** Under a patch-only SWE-bench metric, every single one of these 8 post-cutoff multi-language PRs would look completely saturated.
- **Mandatory paired A1 state-machine reconstruction separated the three models cleanly (`5/8 = 62.5%` vs `4/8 = 50.0%` vs `3/8 = 37.5%`).** On three deep concurrency/stream-lifecycle repositories (`smol-rs/async-task#108`, `klauspost/compress#1359`, `klauspost/compress#1351`), **all three models produced a passing local patch while failing to reconstruct the underlying runtime state machine and fault transitions (`0/3` Joint)**. This provides direct cross-language proof that paired `A1 ∧ A2` distinguishes shallow patch synthesis from true state-machine comprehension.

### 3.2 Language Asymmetry: Rust Inversion & Go Divergence
- **Rust (`6` tasks) inverted the overall ranking**: both **`gpt-6.2-sol` (`5/6 = 83.3%`)** and **`deepseek-v4.1-flash-1017` (`5/6 = 83.3%`)** outperformed flagship **`gpt-6.2-astra` (`4/6 = 66.7%`)**. `astra` failed multi-file Rust CLI `c22_rs_transactional_file_patcher` during `init` (rejecting a valid directory entry with `patchtx: missing or changed tree entry: cfg/settings`), whereas `sol` and `1017` both passed all three profiles (`functional`, `concurrent`, and `crash_recovery`).
- **Go (`9` tasks) exposed the sharpest gap for `deepseek-v4.1-flash-1017`**: `1017` dropped to **`4 / 9` (`44.4%`)** on Go (missing all 3 Go Track A1 reconstructions plus Go multi-file CLI concurrency/CRC invariants on `c22_go_dir_mirror_sync_daemon` and `c22_go_wal_kv_compactor_cli`), while `astra` and `sol` both scored `7 / 9` (`77.8%`).
- **TypeScript / JS (`9` tasks)**: `astra` swept **`9 / 9` (`100.0%`)**, `sol` scored `8 / 9` (`88.9%`), and `1017` scored `6 / 9` (`66.7%`, missing `b22_ts_multitab_auth_session_coordinator` stale-session publication, `c22_ts_live_presence_channel_hub` concurrent channel serialization, and `a22_oss_undici_agent_aborted_pool_close` A1 dispatcher registry carrier).

### 3.3 Token & Speed Pareto Dominance of `gpt-6.2-astra` Widens on Multi-Language Tasks
- On the 24 new multi-language tasks (`32` items), **`gpt-6.2-astra` tied `gpt-6.2-sol` at `20/24` while spending 35.0% fewer Codex tokens (`1.34M` vs `2.06M`) and running 12.3% faster (`302.3s` vs `344.6s` mean wall)**.
- Across the combined 60-task bank (`80` items), `astra` leads `sol` by **+8.3 pp (`85.0%` vs `76.7%`)** while consuming **19.3% fewer total Codex tokens (`5.81M` vs `7.20M`)**.
- **`deepseek-v4.1-flash-1017 (max)`** remains #2 overall on Track C (`15/20 = 75.0%`, ahead of `sol`'s `14/20 = 70.0%`), trading long iterative sessions (`1,102s` mean wall, max `3,689.6s` on Rust `c22_rs_transactional_file_patcher`) and high prompt-cache reuse (`96.5%` cache-read rate).

### 3.4 Honest Anti-Saturation Audit & Next-Wave Design Signal
Every failure across all 96 delta runs was audited directly from grader counterexamples:
- **Zero pedantic or mis-specified failures.** Every Track B (`1/24`), Track C (`4/24`), and Track A1 (`12/24`) failure reflects a concrete state-logic defect:
  - `b22_ts_multitab_auth_session_coordinator` (`1017`): `gate1_safety` — `tab published a stale session status`.
  - `c22_rs_transactional_file_patcher` (`astra`): `functional` — `init` falsely rejected valid tree entry `cfg/settings`.
  - `c22_go_dir_mirror_sync_daemon` (`1017`): `concurrent` — `publication isolation: status returned while writer was paused`.
  - `c22_ts_live_presence_channel_hub` (`1017`): `concurrent` — `paused_publish_serialization: same-channel publisher finished before the paused writer`.
  - `c22_go_wal_kv_compactor_cli` (`1017`): `functional` — `[crc_integrity] verify on a truncated sealed segment` silently returned exit 0 instead of rejecting sealed-segment corruption.
  - `a22_oss_async_task_waker_vtable_identity` (`0/3` Joint), `a22_oss_compress_flate_closed_writer` (`0/3` Joint), `a22_oss_compress_zstd_close_pending` (`0/3` Joint): all 3 models missed core runtime state carriers or fault-state transitions in A1 while passing A2.
- **Constructive saturation feedback for `v2.3`**: `gpt-6.2-astra` sits at `85.0%` overall (`95.0%` Track B, `80.0%` Track C, `80.0%` Track A). While multi-language Track A1 successfully pulled Track A down from `91.7%` to `62.5%` on the delta batch, Track B (`8/8` for both GPT models) and Track C `crash_recovery` (`8/8` across all 3 models on `v2.2`) proved easier than `v2.1`'s hardest traps (`b21_event_time_watermark_windows` `0/3`, `c21_batch_job_queue` `0/3`, `c21_event_webhook_relay` `0/3`). Future `v2.3` expansions should deliberately inject silent-peer liveness traps in Track B and cross-boundary external-side-effect idempotency after `SIGKILL` in Track C to bring flagship scores into the `55%–70%` target band.

---

## 4. Complete 24-Task Multi-Language Delta Matrix (`v2027.01.0-delta`)

> Frozen `v2026.12.1` 36-task Python matrix is preserved verbatim in [`docs/pilot_report_v2026.12.1.md`](pilot_report_v2026.12.1.md#4-complete-36-task-per-model-matrix).

### 4.1 Track B — `0→1` Multi-Language Mechanism Design (`8` Tasks)

| # | Task ID | Language | Quadrant | Origin Date | `gpt-6.2-astra` | `gpt-6.2-sol` | `deepseek-1017 (max)` |
|---:|---|---|---|---|---|---|---|
| 1 | `b22_go_backpressure_fanout_router` | Go | `system_tools_lang` | `2026-11-26` | PASS (`232s`) | PASS (`279s`) | PASS (`980s`) |
| 2 | `b22_go_graceful_worker_drain_controller` | Go | `system_tools_lang` | `2026-11-26` | PASS (`179s`) | PASS (`199s`) | PASS (`586s`) |
| 3 | `b22_go_partition_lease_rebalance_arbiter` | Go | `system_tools_lang` | `2026-11-26` | PASS (`189s`) | PASS (`271s`) | PASS (`348s`) |
| 4 | `b22_rs_incremental_artifact_graph` | Rust | `system_tools_lang` | `2026-11-26` | PASS (`299s`) | PASS (`305s`) | PASS (`1687s`) |
| 5 | `b22_rs_segmented_log_compactor` | Rust | `system_tools_lang` | `2026-11-26` | PASS (`293s`) | PASS (`389s`) | PASS (`1057s`) |
| 6 | `b22_ts_collab_undo_sync_engine` | TypeScript | `client_interaction` | `2026-11-26` | PASS (`264s`) | PASS (`269s`) | PASS (`982s`) |
| 7 | `b22_ts_multitab_auth_session_coordinator` | TypeScript | `client_interaction` | `2026-11-26` | PASS (`278s`) | PASS (`246s`) | FAIL (`916s`, stale session status) |
| 8 | `b22_ts_streaming_agent_ui_turn_arbiter` | TypeScript | `client_interaction` | `2026-11-26` | PASS (`199s`) | PASS (`218s`) | PASS (`1385s`) |

### 4.2 Track C — `1→99` Multi-File Non-HTTP/Non-SQLite CLI & Daemon (`8` Tasks, `F / Con / Crash`)

| # | Task ID | Language | Quadrant | Origin Date | `gpt-6.2-astra` | `gpt-6.2-sol` | `deepseek-1017 (max)` |
|---:|---|---|---|---|---|---|---|
| 1 | `c22_go_dir_mirror_sync_daemon` | Go | `system_tools_lang` | `2026-11-26` | **`PPP`** (`663s`) | **`PPP`** (`613s`) | `PFP` (`2911s`, pub isolation) |
| 2 | `c22_go_fenced_cron_supervisor` | Go | `system_tools_lang` | `2026-11-26` | **`PPP`** (`445s`) | **`PPP`** (`410s`) | **`PPP`** (`1970s`) |
| 3 | `c22_go_wal_kv_compactor_cli` | Go | `system_tools_lang` | `2026-11-26` | **`PPP`** (`678s`) | **`PPP`** (`502s`) | `FPP` (`1472s`, sealed CRC verify) |
| 4 | `c22_rs_content_snapshot_cli` | Rust | `system_tools_lang` | `2026-11-26` | **`PPP`** (`752s`) | **`PPP`** (`633s`) | **`PPP`** (`1134s`) |
| 5 | `c22_rs_transactional_file_patcher` | Rust | `system_tools_lang` | `2026-11-26` | `FPP` (`783s`, init tree check) | **`PPP`** (`816s`) | **`PPP`** (`3690s`) |
| 6 | `c22_ts_form_draft_autosave_broker` | TypeScript | `client_interaction` | `2026-11-26` | **`PPP`** (`306s`) | **`PPP`** (`457s`) | **`PPP`** (`948s`) |
| 7 | `c22_ts_live_presence_channel_hub` | TypeScript | `client_interaction` | `2026-11-26` | **`PPP`** (`379s`) | **`PPP`** (`552s`) | `PFP` (`2589s`, lock bypass) |
| 8 | `c22_ts_offline_notes_sync_cli` | TypeScript | `client_interaction` | `2026-11-26` | **`PPP`** (`685s`) | **`PPP`** (`534s`) | **`PPP`** (`2068s`) |

### 4.3 Track A — `99→100` Real Multi-Language OSS Paired `A1 / A2` (`8` Tasks, 100% Post-Cutoff)

| # | Task ID | Language | Upstream PR (Merged) | `gpt-6.2-astra` (`A1/A2`) | `gpt-6.2-sol` (`A1/A2`) | `deepseek-1017` (`A1/A2`) |
|---:|---|---|---|---|---|---|
| 1 | `a22_oss_async_task_waker_vtable_identity` | Rust | `smol-rs/async-task#108` (`2026-11-14`) | `F / P` (`159s + 116s`) | `F / P` (`276s + 182s`) | `F / P` (`544s + 368s`) |
| 2 | `a22_oss_bytes_chain_chunks_vectored` | Rust | `tokio-rs/bytes#872` (`2026-11-17`) | **`P / P`** (`57s + 197s`) | **`P / P`** (`85s + 334s`) | **`P / P`** (`246s + 328s`) |
| 3 | `a22_oss_chi_wrap_writer_readfrom_status` | Go | `go-chi/chi#1213` (`2026-10-18`) | **`P / P`** (`62s + 213s`) | **`P / P`** (`96s + 385s`) | `F / P` (`279s + 272s`) |
| 4 | `a22_oss_compress_flate_closed_writer` | Go | `klauspost/compress#1359` (`2026-11-26`) | `F / P` (`87s + 653s`) | `F / P` (`183s + 587s`) | `F / P` (`497s + 944s`) |
| 5 | `a22_oss_compress_zstd_close_pending` | Go | `klauspost/compress#1351` (`2026-11-26`) | `F / P` (`126s + 547s`) | `F / P` (`132s + 954s`) | `F / P` (`250s + 1570s`) |
| 6 | `a22_oss_undici_agent_aborted_pool_close` | JS/Node | `nodejs/undici#6211` (`2026-11-20`) | **`P / P`** (`84s + 289s`) | **`P / P`** (`147s + 325s`) | `F / P` (`439s + 648s`) |
| 7 | `a22_oss_undici_cache_batch_rollback` | JS/Node | `nodejs/undici#6245` (`2026-11-23`) | **`P / P`** (`106s + 148s`) | **`P / P`** (`118s + 147s`) | **`P / P`** (`225s + 109s`) |
| 8 | `a22_oss_ws_redirect_error_close` | JS/Node | `websockets/ws#2359` (`2026-11-13`) | **`P / P`** (`65s + 142s`) | `F / P` (`112s + 274s`) | **`P / P`** (`296s + 181s`) |

---

## 5. Delta Resource Usage Breakdown (`32` Model Invocations per Model)

| Model | Track | Total Wall | Mean / Median / Max Wall | Token Telemetry (`32/32` reported) |
|---|---|---:|---:|---|
| **`gpt-6.2-astra`** | **B** (`8`) | `1,931.8s` | `241.5s` / `248.0s` / `299.0s` | `262.7k` total (`32.8k` mean, `32.3k` med) |
| **`gpt-6.2-astra`** | **C** (`8`) | `4,689.2s` | `586.2s` / `670.2s` / `782.8s` | `379.8k` total (`47.5k` mean, `46.3k` med) |
| **`gpt-6.2-astra`** | **A1** (`8`) | `746.0s` | `93.2s` / `85.5s` / `158.9s` | `254.6k` total (`31.8k` mean, `29.5k` med) |
| **`gpt-6.2-astra`** | **A2** (`8`) | `2,305.6s` | `288.2s` / `205.0s` / `653.1s` | `439.0k` total (`54.9k` mean, `40.6k` med) |
| **`gpt-6.2-sol`** | **B** (`8`) | `2,174.6s` | `271.8s` / `269.6s` / `389.3s` | `365.6k` total (`45.7k` mean, `43.1k` med) |
| **`gpt-6.2-sol`** | **C** (`8`) | `4,516.6s` | `564.6s` / `542.9s` / `816.4s` | `665.2k` total (`83.1k` mean, `86.4k` med) |
| **`gpt-6.2-sol`** | **A1** (`8`) | `1,148.5s` | `143.6s` / `125.1s` / `276.1s` | `394.7k` total (`49.3k` mean, `46.4k` med) |
| **`gpt-6.2-sol`** | **A2** (`8`) | `3,187.0s` | `398.4s` / `329.3s` / `954.2s` | `630.6k` total (`78.8k` mean, `70.9k` med) |
| **`deepseek-v4.1-flash-1017`** | **B** (`8`) | `7,940.4s` | `992.6s` / `981.0s` / `1,686.7s` | Net `2.28M` (`1.23M` in + `1.05M` out); raw `43.6M` (`94.8%` cache) |
| **`deepseek-v4.1-flash-1017`** | **C** (`8`) | `16,781.7s` | `2,097.7s` / `2,019.1s` / `3,689.6s` | Net `4.40M` (`2.38M` in + `2.02M` out); raw `142.7M` (`96.9%` cache) |
| **`deepseek-v4.1-flash-1017`** | **A1** (`8`) | `2,774.7s` | `346.8s` / `287.6s` / `543.8s` | Net `1.12M` (`0.68M` in + `0.44M` out); raw `11.5M` (`90.2%` cache) |
| **`deepseek-v4.1-flash-1017`** | **A2** (`8`) | `4,420.4s` | `552.6s` / `348.2s` / `1,570.0s` | Net `0.96M` (`0.65M` in + `0.31M` out); raw `21.3M` (`95.5%` cache) |
