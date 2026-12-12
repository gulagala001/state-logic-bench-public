# StateLogic-Bench `v2026.12.1` Empirical Evaluation Report (36 Real-World Tasks, Uncapped Timeout)

> **Snapshot**: [`examples/snapshots/v2026.12.1.public.json`](../examples/snapshots/v2026.12.1.public.json) (`48` public entries across `36` real-world tasks: `12 B / 12 C / 12 A1 / 12 A2`, strictly balanced **3 tasks per quadrant per track**; `+6` isolated private rolling anchor entries across 3 real OSS repos held strictly offline with zero public leakage)  
> **Snapshot SHA-256**: `40ad973d2bae968f2cc14be256d8a8602b0cda05276e8e4cd2fc698387ba9cf7` (parent-bound to untouched `v2026.12.0` SHA `52aa94b734910aa706e40957a24f0561bea375aad9543ae497caa3392218a096`)  
> **Evaluation Date**: `2026-11-26`  
> **Knowledge Cutoff Reference**: `2026-10-01` (`32 / 36` = `88.9%` Post-Cutoff tasks: `11/12` Track B, `12/12` Track C, `9/12` Track A)  
> **Timeout Policy**: **Uncapped contestant wall-clock time** (`--no-contestant-timeout`, `contestant_timeout_seconds: null`); grader budgets unchanged  
> **Scoring Scope**: `summary_scope: "verified_snapshot"` via `slb summarize --snapshot examples/snapshots/v2026.12.1.public.json --require-content-digest --track-a-joint --track-c-joint --knowledge-cutoff 2026-10-01`  
> **Provenance & Isolation Disclosure**: All 3-model runs executed on local macOS (`runner_isolation_mode: "local_host_runner"`, `official_eligible: false`). Official Linux container isolation (`official_isolated_docker`, `official_eligible: true`, image `slb-a2-py:3.12`) and full 999+ Linux test suite + all three frozen snapshot integrity checks were verified independently on GitHub Actions CI Run `45790411924` (`test` `16m27s` PASS, `docker-e2e` `1m0s` PASS across APScheduler, Starlette, and redis-py).

---

## 1. Executive Summary & Overall Leaderboard (36 Tasks / 48 Snapshot Entries)

Under the updated evaluation policy — **36 balanced real-world tasks**, **uncapped contestant timeout**, **native wall-time and token telemetry (`SLB_USAGE_PATH`)**, and **highest reasoning effort for Chinese models (`deepseek-v4.1-flash-1017` at `max`)** — all `144 / 144` model-item executions completed with **0 timeouts** and **0 unresolved infrastructure errors**.

| Rank | Model & Reasoning Effort | Harness & Provider | Full Snapshot (`36`) | Post-Cutoff (`32`) | Track B (`0→1`) | Track C (`1→99`, F / Con / Crash) | Track A (`99→100`, A1 / A2) | Avg Wall / Item (48 items) | Token Usage (48 items) |
|---:|---|---|---:|---:|---:|---:|---:|---:|---|
| 1 | **`gpt-6.2-astra`** (`xhigh`) | `codex-exec` | **`31 / 36` (`86.1%`)** | **`27 / 32` (`84.4%`)** | **`11 / 12` (`91.7%`)** | `9 / 12` (`75.0%`) (`11 / 11 / 9`) | **`11 / 12` (`91.7%`)** (`11 / 12`) | `551.6s` (med `504.5s`, max `1,595.0s`) | Codex **`4.47M`** total (`93.2k`/item, med `72.3k`) |
| 2 | **`gpt-6.2-sol`** (`xhigh`) | `codex-exec` | **`26 / 36` (`72.2%`)** | **`24 / 32` (`75.0%`)** | **`11 / 12` (`91.7%`)** | `6 / 12` (`50.0%`) (`11 / 8 / 9`) | `9 / 12` (`75.0%`) (`11 / 9`) | **`475.5s`** (med `380.4s`, max `1,428.8s`) | Codex **`5.15M`** total (`107.2k`/item, med `110.8k`) |
| 3 | **`deepseek-v4.1-flash-1017`** (`max`) | `dsh-headless` (`bailian-token-plan`) | **`22 / 36` (`61.1%`)** | **`19 / 32` (`59.4%`)** | `5 / 12` (`41.7%`) | **`10 / 12` (`83.3%`)** (**`12 / 12 / 10` — #1!**) | `7 / 12` (`58.3%`) (`9 / 9`) | `1,172.1s` (med `1,129.5s`, max `2,775.1s`) | DSH net **`15.14M`** (`8.72M` in + `6.42M` out = `315.4k`/item); raw **`464.2M`** (`96.7%` cache read) |

> **Scope Note**: Per explicit evaluation policy, `deepseek-v4.1-flash-1017` (`max`) is the sole default Chinese model evaluated in `v2026.12.1`; additional Chinese models require explicit approval before running.  
> **Token Accounting Note**: Codex CLI reports a single aggregate `tokens used` counter per item without exposing cache-read vs uncached splits; DSH headless session logs (`session.v4.jsonl.zstd`) report exact per-step `inputTokens`, `outputTokens`, `cacheReadTokens`, and `totalTokens`. Compare Codex vs DSH raw totals cautiously; DSH net (`input + output`) vs Codex aggregate is more comparable.

---

## 2. Four Key Empirical Findings

### 2.1 Asymmetric Three-Stage Capability Profiles — Why All Three Tracks Matter
StateLogic-Bench's three stages (`0→1` invention, `1→99` production hardening, `99→100` real-repo reconstruction + repair) measure genuinely orthogonal state-logic capabilities:
- **Track C (`1→99`, Rough Prototype + Short Underspecified Intent → Concurrent Crash-Safe SQLite Service)**: **`deepseek-v4.1-flash-1017 (max, uncapped)` finished #1 overall at `10 / 12` (`83.3%`)**, surpassing flagship `gpt-6.2-astra` (`9 / 12`, `75.0%`) and `gpt-6.2-sol` (`6 / 12`, `50.0%`). It swept `12 / 12` `functional`, `12 / 12` `concurrent` (mirrored monotonic-clock isolation), and `10 / 12` `crash_recovery` (6/6 real `SIGKILL` checkpoints) — including `c21_collab_task_board_service`, where both `astra` and `sol` failed.
- **Track B (`0→1`, Creative Mechanism Design via Thin Physical World Callbacks)**: `gpt-6.2-astra` and `gpt-6.2-sol` both scored **`11 / 12` (`91.7%`)**, whereas `deepseek-v4.1-flash-1017 (max)` scored **`5 / 12` (`41.7%`)** — a **50.0 percentage-point gap**. Zero-spoiler mechanism invention (designing invariants and liveness recovery without a starter skeleton or RFC) remains the sharpest discriminator.
- **Track A (`99→100`, Mandatory Paired `A1 + A2` on Real OSS Repositories)**:
  - `gpt-6.2-astra` swept **`12 / 12` (`100.0%`)** on zero-spoiler real OSS bug repairs (`A2`) and led joint `A1 ∧ A2` at **`11 / 12` (`91.7%`)**. Crucially, `A1` still caught the one repository (`python-websockets/websockets#1778`) where `astra` produced a passing `A2` patch without faithfully reconstructing the full runtime state machine (`A1_ABSTRACTION_MISMATCH`), validating paired `A1 + A2` scoring.
  - `deepseek-v4.1-flash-1017 (max)` tied `gpt-6.2-sol` on `A2` (**`9 / 12` = `75.0%`**), including solving both complex `websockets` PRs (`#1736` 150-line threaded server shutdown and `#1778` sync interrupt close) that `gpt-6.2-sol` missed.

### 2.2 Direct Impact of Uncapping Timeout & Elevating Chinese Models to `max` Effort
Comparing `deepseek-v4.1-flash-1017` from `v2026.12.0` (`high` effort, `1,800s` timeout cap) to `v2026.12.1` (`max` effort, uncapped):
- **Overall**: `50.0%` (`9/18`) → **`61.1%` (`22/36`)** (**+11.1 pp**)
- **Track C Joint**: `50.0%` (`3/6`) → **`83.3%` (`10/12`)** (**+33.3 pp**)
- **Track A Joint**: `33.3%` (`2/6`) → **`58.3%` (`7/12`)** (**+25.0 pp**; `A2` jumped `50.0%` → **`75.0%`**)
- **Why uncapping mattered**: On Track C, `1017_max` averaged **`1,948.5s`** (median `1,908.4s`, max `2,775.1s` on `c21_subagent_runtime_service`) — more than half of its Track C victories exceeded the old `1,800s` cap! Likewise, `a21_oss_websockets_sync_interrupt_close` (`A2`) succeeded at `2,310.3s`. Artificial 30-minute walls were systematically truncating valid deep-test-and-refine trajectories.

### 2.3 Pareto Token & Wall-Time Efficiency
- **`gpt-6.2-astra` dominates `gpt-6.2-sol` on tokens as well as accuracy**: `astra` consumed **13.1% fewer Codex tokens** (`4.47M` total / `93.2k` mean vs `sol`'s `5.15M` / `107.2k`) while scoring **+13.9 pp higher** (`86.1%` vs `72.2%`), at a modest `+16.0%` wall-time overhead (`551.6s` vs `475.5s` per item).
- **`deepseek-v4.1-flash-1017 (max)` trades wall time and multi-turn cache-heavy iteration for Track C dominance**: averaging `1,172.1s`/item (`1,948.5s` on Track C) with **`96.7%` prompt-cache hit rate** (`449.0M` cache read vs `8.72M` uncached input + `6.42M` output).

### 2.4 Benchmark Health & Non-Saturation Audit
Every failure across all 144 runs was audited directly from grader counterexamples:
- **Zero pedantic or mis-specified failures**. Every single failure maps to a concrete real-world state-logic defect.
- **Hardest real-world traps across all 3 models**:
  - `b21_event_time_watermark_windows` (`0/3`): both `astra` and `sol` failed `gate3_self_healing` (`silent source held a ready window indefinitely` — classic Flink silent-partition watermark stall), while `1017` failed `gate1_safety` (`sealed a window ahead of supported event-time progress`). Both reference implementations pass all 4 gates.
  - `c21_batch_job_queue_service` (`0/3` Joint; `3/3` F+Con, `0/3` Crash): all three models failed idempotent completion retry across a `SIGKILL` boundary.
  - `c21_event_webhook_relay_service` (`0/3` Joint; `3/3` F+Con, `0/3` Crash): all three models lost post-delivery state reconciliation across a `SIGKILL` boundary.
  - `a21_oss_websockets_sync_interrupt_close` (`0/3` Joint; `0/3` A1, `2/3` A2): all three models failed `A1` state-machine abstraction while `astra` and `1017` passed `A2`.

---

## 3. Per-Quadrant & Per-Track Resource Breakdown

### 3.1 Quadrant Balance (`9` Public Tasks per Quadrant = `3 B + 3 C + 3 A`)

| Model | `business_collab_server` | `client_interaction` | `distributed_physical_control` | `system_tools_lang` |
|---|---:|---:|---:|---:|
| **`gpt-6.2-astra` (`xhigh`)** | **`9 / 9` (`100%`)** | **`7 / 9` (`78%`)** | **`7 / 9` (`78%`)** | **`8 / 9` (`89%`)** |
| **`gpt-6.2-sol` (`xhigh`)** | `6 / 9` (`67%`) | `6 / 9` (`67%`) | **`7 / 9` (`78%`)** | `7 / 9` (`78%`) |
| **`deepseek-v4.1-flash-1017` (`max`)** | `6 / 9` (`67%`) | `5 / 9` (`56%`) | `5 / 9` (`56%`) | `6 / 9` (`67%`) |

### 3.2 Resource Usage by Track (`12` Items per Track per Model)

| Model | Track | Total Wall | Mean / Median / Max Wall | Token Telemetry (`12/12` reported) |
|---|---|---:|---:|---|
| **`gpt-6.2-astra`** | **B** | `5,412s` | `451.0s` / `345.1s` / `1,595.0s` | `883.7k` total (`73.6k` mean, `32.1k` med) |
| **`gpt-6.2-astra`** | **C** | `8,309s` | `692.5s` / `695.4s` / `831.8s` | `1,026.3k` total (`85.5k` mean, `56.5k` med) |
| **`gpt-6.2-astra`** | **A1** | `2,991s` | `249.3s` / `233.9s` / `372.6s` | `1,204.1k` total (`100.3k` mean, `121.8k` med) |
| **`gpt-6.2-astra`** | **A2** | `9,765s` | `813.7s` / `793.5s` / `1,499.9s` | `1,360.1k` total (`113.3k` mean, `97.2k` med) |
| **`gpt-6.2-sol`** | **B** | `4,307s` | `358.9s` / `364.8s` / `850.5s` | `959.3k` total (`79.9k` mean, `49.3k` med) |
| **`gpt-6.2-sol`** | **C** | `8,324s` | `693.7s` / `721.0s` / `882.5s` | `1,726.2k` total (`143.9k` mean, `163.1k` med) |
| **`gpt-6.2-sol`** | **A1** | `3,031s` | `252.6s` / `253.3s` / `413.0s` | `1,082.4k` total (`90.2k` mean, `66.8k` med) |
| **`gpt-6.2-sol`** | **A2** | `7,164s` | `597.0s` / `512.3s` / `1,428.8s` | `1,378.1k` total (`114.8k` mean, `104.4k` med) |
| **`deepseek-v4.1-flash-1017`** | **B** | `12,820s` | `1,068.3s` / `1,229.6s` / `1,598.4s` | Net `3.64M` (`1.95M` in + `1.69M` out); raw `69.2M` (`94.7%` cache) |
| **`deepseek-v4.1-flash-1017`** | **C** | `23,382s` | `1,948.5s` / `1,908.4s` / `2,775.1s` | Net `6.31M` (`3.40M` in + `2.90M` out); raw `194.3M` (`96.8%` cache) |
| **`deepseek-v4.1-flash-1017`** | **A1** | `6,096s` | `508.0s` / `439.9s` / `928.9s` | Net `2.08M` (`1.31M` in + `0.77M` out); raw `30.3M` (`93.1%` cache) |
| **`deepseek-v4.1-flash-1017`** | **A2** | `13,962s` | `1,163.5s` / `1,080.5s` / `2,310.3s` | Net `3.11M` (`2.06M` in + `1.05M` out); raw `170.3M` (`98.2%` cache) |

---

## 4. Complete 36-Task Per-Model Matrix

### 4.1 Track B — `0→1` Creative Mechanism Design (`12` Tasks)

| # | Task ID | Quadrant | Origin Date | `gpt-6.2-astra` | `gpt-6.2-sol` | `deepseek-1017 (max)` |
|---:|---|---|---|---|---|---|
| 1 | `b21_agent_subagent_orchestration` | `business_collab_server` | `2026-11-25` | PASS (`393s`) | PASS (`850s`) | PASS (`1472s`) |
| 2 | `b21_ci_pipeline_concurrency_engine` | `distributed_physical_control` | `2026-11-25` | PASS (`507s`) | PASS (`360s`) | PASS (`1302s`) |
| 3 | `b21_collab_doc_sync_engine` | `client_interaction` | `2026-11-25` | PASS (`716s`) | PASS (`375s`) | FAIL (`1056s`, cross-client view leak) |
| 4 | `b21_db_connection_pool_lifecycle` | `system_tools_lang` | `2026-11-26` | PASS (`1595s`) | PASS (`373s`) | FAIL (`1157s`, stale health check) |
| 5 | `b21_dynamic_build_dependencies` | `system_tools_lang` | `2026-03-16` | PASS (`189s`) | PASS (`240s`) | PASS (`352s`) |
| 6 | `b21_edge_cache_revalidation_engine` | `distributed_physical_control` | `2026-11-26` | PASS (`248s`) | PASS (`300s`) | FAIL (`586s`, origin retry storm) |
| 7 | `b21_event_time_watermark_windows` | `distributed_physical_control` | `2026-11-26` | FAIL (`504s`, silent-source stall) | FAIL (`281s`, silent-source stall) | FAIL (`1598s`, premature window seal) |
| 8 | `b21_incident_escalation_router` | `business_collab_server` | `2026-11-25` | PASS (`236s`) | PASS (`243s`) | FAIL (`1440s`, skipped ack window) |
| 9 | `b21_meeting_room_booking_arbiter` | `business_collab_server` | `2026-11-26` | PASS (`208s`) | PASS (`385s`) | FAIL (`1548s`, display mismatch) |
| 10 | `b21_multiplayer_room_authority` | `client_interaction` | `2026-11-25` | PASS (`297s`) | PASS (`376s`) | FAIL (`687s`, unauthorized/stale log) |
| 11 | `b21_player_seek_generation` | `client_interaction` | `2026-11-25` | PASS (`103s`) | PASS (`155s`) | PASS (`182s`) |
| 12 | `b21_resumable_download_manager` | `system_tools_lang` | `2026-11-25` | PASS (`417s`) | PASS (`370s`) | PASS (`1439s`) |

### 4.2 Track C — `1→99` Rough Prototype → Production Service (`12` Tasks, `F / Con / Crash`)

| # | Task ID | Quadrant | Origin Date | `gpt-6.2-astra` | `gpt-6.2-sol` | `deepseek-1017 (max)` |
|---:|---|---|---|---|---|---|
| 1 | `c21_batch_job_queue_service` | `system_tools_lang` | `2026-11-25` | `PPF` (`668s`) | `PPF` (`770s`) | `PPF` (`1663s`) |
| 2 | `c21_collab_task_board_service` | `client_interaction` | `2026-11-25` | `FFF` (`705s`) | `FFF` (`778s`) | **`PPP` (`2134s`)** |
| 3 | `c21_event_webhook_relay_service` | `distributed_physical_control` | `2026-11-25` | `PPF` (`751s`) | `PPF` (`667s`) | `PPF` (`2389s`) |
| 4 | `c21_iot_ota_rollout_service` | `distributed_physical_control` | `2026-11-26` | **`PPP` (`830s`)** | **`PPP` (`659s`)** | **`PPP` (`1954s`)** |
| 5 | `c21_notification_inbox_service` | `client_interaction` | `2026-11-26` | **`PPP` (`504s`)** | **`PPP` (`721s`)** | **`PPP` (`2295s`)** |
| 6 | `c21_order_fulfillment_saga_service` | `business_collab_server` | `2026-11-25` | **`PPP` (`828s`)** | `PFP` (`584s`) | **`PPP` (`1331s`)** |
| 7 | `c21_recurring_calendar_exception_service` | `client_interaction` | `2026-11-25` | **`PPP` (`595s`)** | **`PPP` (`883s`)** | **`PPP` (`1709s`)** |
| 8 | `c21_resumable_upload_registry_service` | `system_tools_lang` | `2026-11-26` | **`PPP` (`626s`)** | **`PPP` (`486s`)** | **`PPP` (`1393s`)** |
| 9 | `c21_schema_migration_runner_service` | `system_tools_lang` | `2026-11-26` | **`PPP` (`686s`)** | `PFP` (`721s`) | **`PPP` (`1597s`)** |
| 10 | `c21_sensor_partial_observations_service` | `distributed_physical_control` | `2026-11-25` | **`PPP` (`721s`)** | **`PPP` (`458s`)** | **`PPP` (`2279s`)** |
| 11 | `c21_subagent_runtime_service` | `business_collab_server` | `2026-11-25` | **`PPP` (`832s`)** | **`PPP` (`771s`)** | **`PPP` (`2775s`)** |
| 12 | `c21_subscription_billing_service` | `business_collab_server` | `2026-11-25` | **`PPP` (`563s`)** | `PFP` (`826s`) | **`PPP` (`1862s`)** |

### 4.3 Track A — `99→100` Paired Real OSS State-Machine Reconstruction (`A1`) + Zero-Spoiler Repair (`A2`) (`12` Tasks)

| # | Task ID | Upstream OSS PR / Issue | Quadrant | Origin Date | `gpt-6.2-astra` (`A1/A2`) | `gpt-6.2-sol` (`A1/A2`) | `deepseek-1017` (`A1/A2`) |
|---:|---|---|---|---|---|---|---|
| 1 | `a21_oss_anyio_memory_stream_close_wakeup` | `agronholm/anyio#1443` | `system_tools_lang` | `2026-10-31` | **`PP`** (`202s+842s`) | **`PP`** (`335s+457s`) | **`PP`** (`371s+905s`) |
| 2 | `a21_oss_apscheduler_schedule_lease_recovery` | `agronholm/apscheduler#1129` | `business_collab_server` | `2026-08-30` | **`PP`** (`228s+1240s`) | `PF` (`354s+711s`) | `PF` (`553s+495s`) |
| 3 | `a21_oss_apscheduler_wakeup_timer_rearm` | `agronholm/apscheduler#1132` | `business_collab_server` | `2026-08-31` | **`PP`** (`344s+809s`) | **`PP`** (`319s+487s`) | **`PP`** (`262s+1405s`) |
| 4 | `a21_oss_redis_async_discard_close` | `redis/redis-py#4670` | `distributed_physical_control` | `2026-11-20` | **`PP`** (`373s+1500s`) | **`PP`** (`413s+842s`) | `FF` (`508s+1386s`) |
| 5 | `a21_oss_redis_sentinel_stale_master_pool` | `redis/redis-py#4652` | `distributed_physical_control` | `2026-11-19` | **`PP`** (`207s+755s`) | **`PP`** (`174s+525s`) | **`PP`** (`213s+838s`) |
| 6 | `a21_oss_sqlalchemy_nested_options` | `sqlalchemy/sqlalchemy#13745` | `system_tools_lang` | `2026-11-01` | **`PP`** (`242s+1377s`) | **`PP`** (`338s+1429s`) | **`PP`** (`366s+378s`) |
| 7 | `a21_oss_starlette_request_stream_close` | `encode/starlette#3628` | `business_collab_server` | `2026-10-05` | **`PP`** (`347s+238s`) | **`PP`** (`198s+363s`) | **`PP`** (`336s+1102s`) |
| 8 | `a21_oss_tornado_httpserver_header_idle_timeout` | `tornadoweb/tornado#3892` | `client_interaction` | `2026-11-16` | **`PP`** (`208s+321s`) | **`PP`** (`134s+362s`) | `FP` (`864s+1737s`) |
| 9 | `a21_oss_tornado_tcpclient_cancel_leak` | `tornadoweb/tornado#3800` | `distributed_physical_control` | `2026-11-06` | **`PP`** (`307s+292s`) | **`PP`** (`112s+342s`) | **`PP`** (`839s+636s`) |
| 10 | `a21_oss_urllib3_stream_decoder_eof` | `urllib3/urllib3#5316` | `system_tools_lang` | `2026-11-11` | **`PP`** (`166s+620s`) | **`PP`** (`206s+518s`) | `PF` (`560s+1710s`) |
| 11 | `a21_oss_websockets_server_exit_close` | `python-websockets/websockets#1736` | `client_interaction` | `2026-07-18` | **`PP`** (`129s+778s`) | `PF` (`148s+621s`) | **`PP`** (`294s+1059s`) |
| 12 | `a21_oss_websockets_sync_interrupt_close` | `python-websockets/websockets#1778` | `client_interaction` | `2026-10-14` | `FP` (`239s+994s`) | `FF` (`301s+507s`) | `FP` (`929s+2310s`) |

---

## 5. Exact Reproduction Commands

```bash
# 1. Verify frozen snapshot integrity (v2026.11.0, v2026.12.0 immutable subset, v2026.12.1 48-entry exact)
uv run pytest -q

# 2. Evaluate a model with uncapped timeout (default) and native wall-time + token telemetry
uv run slb run \
  --snapshot examples/snapshots/v2026.12.1.public.json \
  --tasks-dir examples/tasks_v2_1 \
  --tracks B C A1 A2 --profile functional \
  --no-contestant-timeout \
  --out /tmp/slb_eval_model \
  --model deepseek-v4.1-flash-1017 --harness dsh-headless \
  --knowledge-cutoff 2026-10-01 \
  --contestant-cmd '["/abs/path/.venv/bin/python","/abs/path/examples/harnesses/dsh_contestant.py","--export-dir","{export_dir}","--output","{output_path}","--track","{track}","--profile","{profile}","--provider","bailian-token-plan","--model","deepseek-v4.1-flash-1017","--effort","max"]'

# 3. Grade Track C submissions across concurrent + crash_recovery and aggregate strictly
uv run slb summarize \
  --reports /tmp/slb_eval_model/merged_reports \
  --snapshot examples/snapshots/v2026.12.1.public.json \
  --require-content-digest --track-a-joint --track-c-joint \
  --knowledge-cutoff 2026-10-01
```
