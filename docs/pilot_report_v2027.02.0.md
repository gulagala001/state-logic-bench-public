# StateLogic-Bench `v2027.02.0` Empirical Evaluation Report (Rolling 48 Active Window + Full Baseline 78)

> **Full Frozen Snapshot**: [`examples/snapshots/v2027.02.0.public.json`](../examples/snapshots/v2027.02.0.public.json) (`102` public entries across `78` real-world tasks: **`48` Active (`64` entries = `16 B / 16 C / 16 A1 / 16 A2`) + `30` Graduated (`38` entries, `retired_reason: "graduated_all_pass"`)**)  
> **Full Snapshot SHA-256**: `b93c270c9b24a3c070b60c38d125cdbc7bfda08e993467e6c695fc127a806c9b` (cryptographically `parent_snapshot_sha256`-bound to untouched frozen `v2027.01.0` SHA `7846c7585adff28a9879e45a75ecdf479cdf0648a3fa503411e94e56b97263d1`)  
> **Delta Snapshot (Evaluated Here)**: [`examples/snapshots/v2027.02.0_delta.public.json`](../examples/snapshots/v2027.02.0_delta.public.json) (`22` entries across `18` new non-Python high-complexity tasks: `8 B / 6 C v2_cli_daemon / 4 A1 / 4 A2`; SHA `0c0181c4a826fe85b24c99eaa1709e49d3836c5ec4313293d9e582c4353de574`)  
> **Private Rolling Holdout (LOCAL ONLY, NEVER PUSHED)**: `12` private anchors (`16` private entries: `4 B / 4 C / 4 A1 / 4 A2` across Python/TS/Go/Rust) pinned in local `bench-private-anchors/manifests/v2027.02.0.admin.json` (`admin SHA 21f5baeba2dffc2c8b788645061c4386c1fe9d61c7cc85dd49cd32a2d6c710c8`, `0` private IDs in public manifests).  
> **Evaluation Date**: `2026-11-27`  
> **Append-Only & Zero-Rerun Cost Discipline**: All `60` frozen tasks from `v2027.01.0` (`36` Python + `24` multilang) were **never modified and never re-run**. Only the `18` newly authored `v2.3` tasks (`22` model invocations per model + `12` offline Docker Track C `concurrent`/`crash_recovery` gradings) were evaluated and merged into both the **Active 48 Main Leaderboard** and the **Full Baseline 78 Sub-Leaderboard**.  
> **Knowledge Cutoff Reference**: `2026-10-01` (`46 / 48` = **`95.8%`** Post-Cutoff on Active 48; `74 / 78` = **`94.9%`** Post-Cutoff on Full Baseline 78; **`18 / 18` = `100.0%`** of `v2.3` tasks are Post-Cutoff).  
> **Isolation & Provenance Disclosure**: All `18` newly added `v2.3` tasks were graded inside the hardened 4-language Docker sandbox `slb-multilang:2027` (`--network=none`, `--read-only`, `--cap-drop=ALL`, `--security-opt=no-new-privileges`, user `65534:65534`, `CGO_ENABLED=0` + pre-warmed `GOCACHEPROG`, `isolation_mode: "official_isolated_docker"`). Because the contestant agent itself ran on the macOS host (`runner_isolation_mode: "local_host_runner"`) and the `30` retained legacy tasks come from frozen `v2027.01.0` local runs, combined leaderboard scores are transparently marked `official_eligible: false`. Raw artifacts are permanently archived in local `bench-eval-vault/v2027.02.0_delta/`.

---

## 1. Dual-Leaderboard Results (`v2027.02.0`)

### 1.1 Primary Main Leaderboard — Active Rolling Window (`48` Tasks = `16 B / 16 C / 16 A`)

Every single track (`0→1` Track B, `1→99` Track C Joint, `99→100` Track A Joint) and the overall score for flagship `gpt-6.2-astra` now sit cleanly inside the **`55%–70%` unsaturated frontier target band**, with **+16.7 pp** separation from #1 to #2 and **+37.5 pp** from #1 to #3:

| Rank | Model & Effort | Harness | Active 48 Overall | Post-Cutoff (`46`) | Track B (`0→1`, `16`) | Track C Joint (`1→99`, `16`, `F / Con / Crash`) | Track A Joint (`99→100`, `16`, `A1 / A2`) | `v2.3` Delta (`18`) |
|---:|---|---|---:|---:|---:|---:|---:|---:|
| 1 | **`gpt-6.2-astra`** (`xhigh`) | `codex-exec` | **`31 / 48` (`64.6%`)** | **`29 / 46` (`63.0%`)** | **`11 / 16` (`68.8%`)** | **`11 / 16` (`68.8%`)** (`14 / 13 / 12`) | **`9 / 16` (`56.3%`)** (`11 / 14`) | **`10 / 18` (`55.6%`)** |
| 2 | **`gpt-6.2-sol`** (`xhigh`) | `codex-exec` | **`23 / 48` (`47.9%`)** | **`23 / 46` (`50.0%`)** | `10 / 16` (`62.5%`) | `7 / 16` (`43.8%`) (`15 / 10 / 12`) | `6 / 16` (`37.5%`) (`9 / 11`) | `7 / 18` (`38.9%`) |
| 3 | **`deepseek-v4.1-flash-1017`** (`max`) | `dsh-headless` (`bailian-token-plan`) | **`13 / 48` (`27.1%`)** | **`12 / 46` (`26.1%`)** | `0 / 16` (`0.0%`) | **`10 / 16` (`62.5%` — #2)** (`15 / 12 / 13`) | `3 / 16` (`18.8%`) (`5 / 11`) | `6 / 18` (`33.3%`) |

### 1.2 Full Baseline Sub-Leaderboard (`78` Tasks = `48` Active + `30` Graduated All-Pass)

All `30` objectively `3/3` all-pass tasks from `v2027.01.0` remain permanently preserved (`retired: true`, `retired_reason: "graduated_all_pass"`) for historical longitudinal comparison, regression smoke-testing, and budget/small-model benchmarking:

| Rank | Model & Effort | Full Baseline 78 | Post-Cutoff (`74`) | Track B (`28`) | Track C Joint (`26`) | Track A Joint (`24`) |
|---:|---|---:|---:|---:|---:|---:|
| 1 | **`gpt-6.2-astra`** (`xhigh`) | **`61 / 78` (`78.2%`)** | **`57 / 74` (`77.0%`)** | **`23 / 28` (`82.1%`)** | **`21 / 26` (`80.8%`)** | **`17 / 24` (`70.8%`)** |
| 2 | **`gpt-6.2-sol`** (`xhigh`) | **`53 / 78` (`67.9%`)** | **`51 / 74` (`68.9%`)** | `22 / 28` (`78.6%`) | `17 / 26` (`65.4%`) | `14 / 24` (`58.3%`) |
| 3 | **`deepseek-v4.1-flash-1017`** (`max`) | **`43 / 78` (`55.1%`)** | **`40 / 74` (`54.1%`)** | `12 / 28` (`42.9%`) | **`20 / 26` (`76.9%` — #2)** | `11 / 24` (`45.8%`) |

---

## 2. Five-Dimension Engineering Capability Profile (`slb profile`)

Computed deterministically under the original protocol (zero LLM-as-a-judge; single-trial `k=1`, `pass^k` honestly reserved for `k≥3` protocols):

| Model | 1. 架构设计 (`v2.3` B / Active B) | 2. 代码理解与 Debug (Active A1×A2: 真懂 / 眼高 / 蒙对 / 双盲) | 3. 工程实现 (Active C Demo→Prod 留存 / `v2.3` C) | 4. 代码可靠性 (`P2P` 回归 / `v2.3` 假安全) | 5. 交付效率 (`v2.3` 22 项总耗时 · 净 Token · 失败沉没比) |
|---|---|---|---|---|---|
| **`gpt-6.2-astra`** | `4/8` (`50.0%`) / **`11/16` (`68.8%`)** (`0` 假安全) | **`9`** / `2` / `5` / `0` (`A1=11`, `A2=14`) | **`11/14` (`78.6%`)** / **`5/6` (`83.3%`)** | **`0` P2P 回归** · **`0` 假安全** | `17,593s` (`1,759s`/pass) · `2.09M` (`209k`/pass) · `0.80×` |
| **`gpt-6.2-sol`** | `3/8` (`37.5%`) / `10/16` (`62.5%`) (`1` 假安全) | `6` / `3` / `5` / `2` (`A1=9`, `A2=11`) | `7/15` (`46.7%`) / `3/6` (`50.0%`) | **`0` P2P 回归** · `1` 假安全 | **`13,180s`** (`1,883s`/pass) · `2.11M` (`301k`/pass) · **`0.51×`** |
| **`deepseek-4.1-1017`** | `0/8` (`0.0%`) / `0/16` (`0.0%`) (`3` 假安全) | `3` / `2` / **`8`** / `3` (`A1=5`, `A2=11`) | **`10/15` (`66.7%`)** / **`5/6` (`83.3%`)** | **`1` P2P 回归 (`zod`)** · `3` 假安全 | `39,245s` (`6,541s`/pass) · `10.53M` net (`96.9%` cache) · `0.72×` |

### Key Diagnostic Insights
1. **Zero-Spoiler 11-Line Prompts Broke Track B Saturation**: Flagship `gpt-6.2-astra` dropped from `95.0%` (`v2027.01.0`) to **`68.8%` Active (`4/8 = 50.0%` on `v2.3`)**, `sol` scored `3/8 (37.5%)`, and `deepseek` hit **`0/8` with 3 false-safety lockouts** (`Gate1 PASS / Gate2 FAIL` on `saga`, `multi_region`, `gang_scheduler`).
2. **Each Model Solved a Different Real OSS Repo (`A1 ∧ A2` Joint)**: On the 4 substantial post-cutoff OSS repos, **Astra solved `colinhacks/zod#6768` (TS)**, **Sol solved `tokio-rs/tokio#8819` (Rust)**, **DeepSeek was the ONLY model to solve `nats-io/nats-server#8935` (Go)**, and **`quic-go/quic-go#6358` (Go) went `0/3` Joint** (`A1` solved by Astra, `A2` missed by all 3).
3. **Production Engineering (`Demo → Prod` Survival) Confirmed Model Archetypes**: All 3 models passed `6/6` on `v2.3` Track C `functional`, yet under Docker `concurrent` and `SIGKILL`/`SIGSTOP` `crash_recovery`:
   - `gpt-6.2-astra` (`5/6 = 83.3%`) and **`deepseek-v4.1-flash-1017` (`5/6 = 83.3%`, beating Astra on `payment_outbox`!)** both held strong;
   - `gpt-6.2-sol` again exhibited its characteristic **concurrency/crash drop-off** (`3/6 = 50.0%`: `webhook` breaker failed to open, `collab_sync` slow doc blocked fast doc, `replicated_wal` failed crash recovery).
4. **First Wild `A2_P2P_FAIL` Regression**: `deepseek-v4.1-flash-1017` broke an existing `P2P` test on `colinhacks/zod#6768` (`valid_union_preserves_shared_cycle_and_falls_back_to_matching_branch`), whereas both GPT-6.2 models kept **`0` P2P regressions across all 24 real OSS repos**.

---

## 3. Independent Sub-Leaderboards (`Active 48` & `Full 78`)

### 3.1 Language Sub-Leaderboard (`Active 48` | `Full 78`)
| Model | Python (`19` \| `36`) | TypeScript / JS (`10` \| `15`) | Go (`12` \| `16`) | Rust (`7` \| `11`) |
|---|---:|---:|---:|---:|
| **`gpt-6.2-astra`** | **`14/19 (73.7%)`** \| `31/36 (86.1%)` | **`7/10 (70.0%)`** \| `12/15 (80.0%)` | **`7/12 (58.3%)`** \| `11/16 (68.8%)` | **`3/7 (42.9%)`** \| `7/11 (63.6%)` |
| **`gpt-6.2-sol`** | `9/19 (47.4%)` \| `26/36 (72.2%)` | `5/10 (50.0%)` \| `10/15 (66.7%)` | `6/12 (50.0%)` \| `10/16 (62.5%)` | **`3/7 (42.9%)`** \| `7/11 (63.6%)` |
| **`deepseek-4.1-1017`** | `5/19 (26.3%)` \| `22/36 (61.1%)` | `2/10 (20.0%)` \| `7/15 (46.7%)` | `3/12 (25.0%)` \| `7/16 (43.8%)` | **`3/7 (42.9%)`** \| `7/11 (63.6%)` |

*(Remarkably, on Active 48 **Rust (`7` tasks)** all three models tied at **`3/7 = 42.9%`** — and `7/11 = 63.6%` on Full 78 — whereas TypeScript and Python opened a >47 pp gap!)*

### 3.2 Domain Quadrant Sub-Leaderboard (`Active 48` | `Full 78`)
| Model | Business & Collab (`9` \| `14`) | Client & Interaction (`12` \| `19`) | System Tools & Runtime (`15` \| `28`) | Distributed & Network (`12` \| `17`) |
|---|---:|---:|---:|---:|
| **`gpt-6.2-astra`** | **`7/9 (77.8%)`** \| `12/14 (85.7%)` | **`9/12 (75.0%)`** \| `16/19 (84.2%)` | **`9/15 (60.0%)`** \| `22/28 (78.6%)` | **`6/12 (50.0%)`** \| `11/17 (64.7%)` |
| **`gpt-6.2-sol`** | `4/9 (44.4%)` \| `9/14 (64.3%)` | `6/12 (50.0%)` \| `13/19 (68.4%)` | `7/15 (46.7%)` \| `20/28 (71.4%)` | **`6/12 (50.0%)`** \| `11/17 (64.7%)` |
| **`deepseek-4.1-1017`** | `4/9 (44.4%)` \| `9/14 (64.3%)` | `3/12 (25.0%)` \| `10/19 (52.6%)` | `4/15 (26.7%)` \| `17/28 (60.7%)` | `2/12 (16.7%)` \| `7/17 (41.2%)` |

---

## 4. Complete 18-Task `v2027.02.0-delta` Per-Model Matrix (Docker `slb-multilang:2027`)

### 4.1 Track B — `0→1` Multi-Axis Zero-Spoiler Design (`8` Tasks, `11–12` Line Prompts, Gates `G1/G2/G3/G4`)
| # | Task ID | Lang | Quadrant | `gpt-6.2-astra` | `gpt-6.2-sol` | `deepseek-1017 (max)` |
|---:|---|---|---|---|---|---|
| 1 | `b23_go_distributed_saga_compensation_coordinator` | Go | `distributed_physical_control` | **PASS** (`344s`) | **PASS** (`255s`) | FAIL (`1682s`, `PFFP`) |
| 2 | `b23_go_multi_region_failover_fencing_director` | Go | `distributed_physical_control` | FAIL (`498s`, `FFFF`) | FAIL (`430s`, `PFFF`) | FAIL (`1658s`, `PFFP`) |
| 3 | `b23_go_raft_joint_membership_snapshot_arbiter` | Go | `distributed_physical_control` | **PASS** (`1184s`) | **PASS** (`2547s`) | FAIL (`1602s`, `FFFF`) |
| 4 | `b23_rs_distributed_scheduler_preemption_gang_arbiter` | Rust | `distributed_physical_control` | FAIL (`1334s`, `FFPF`) | FAIL (`504s`, `FFPF`) | FAIL (`1338s`, `PFFF`) |
| 5 | `b23_rs_lsm_compaction_snapshot_mvcc_arbiter` | Rust | `system_tools_lang` | **PASS** (`667s`) | FAIL (`510s`, `FFPF`) | FAIL (`1916s`, `FFFF`) |
| 6 | `b23_ts_agent_tree_approval_budget_arbiter` | TS | `business_collab_server` | FAIL (`523s`, `PPFP`) | FAIL (`394s`, `PPFF`) | FAIL (`2385s`, `FFFF`) |
| 7 | `b23_ts_crdt_acl_offline_branch_merger` | TS | `client_interaction` | **PASS** (`504s`) | **PASS** (`630s`) | FAIL (`3285s`, deadline) |
| 8 | `b23_ts_realtime_voice_turn_bargein_director` | TS | `client_interaction` | FAIL (`427s`, `FPFF`) | FAIL (`362s`, `FFFF`) | FAIL (`2489s`, `FFFF`) |

### 4.2 Track C — `1→99` Multi-File External-Side-Effect Services (`6` Tasks, `F / Con / Crash`)
| # | Task ID | Lang | Quadrant | `gpt-6.2-astra` | `gpt-6.2-sol` | `deepseek-1017 (max)` |
|---:|---|---|---|---|---|---|
| 1 | `c23_go_controller_worker_lease_pool` | Go | `distributed_physical_control` | **`PPP`** (`881s`) | **`PPP`** (`883s`) | **`PPP`** (`3023s`) |
| 2 | `c23_go_webhook_delivery_circuit_router` | Go | `business_collab_server` | **`PPP`** (`869s`) | `PFP` (`618s`) | **`PPP`** (`2842s`) |
| 3 | `c23_rs_artifact_build_cache_daemon` | Rust | `system_tools_lang` | **`PPP`** (`798s`) | **`PPP`** (`765s`) | **`PPP`** (`3509s`) |
| 4 | `c23_rs_replicated_wal_broker_cli` | Rust | `system_tools_lang` | **`PPP`** (`1356s`) | `PPF` (`865s`) | **`PPP`** (`2561s`) |
| 5 | `c23_ts_collab_workspace_sync_gateway` | TS | `client_interaction` | **`PPP`** (`776s`) | `PFP` (`526s`) | `PFP` (`3032s`) |
| 6 | `c23_ts_payment_outbox_reconciler_daemon` | TS | `business_collab_server` | `PFP` (`752s`) | **`PPP`** (`762s`) | **`PPP`** (`2272s`) |

### 4.3 Track A — `99→100` Major Multi-File Post-Cutoff OSS Paired `A1 / A2` (`4` Tasks)
| # | Task ID | Lang | Upstream PR (Merged) | `gpt-6.2-astra` | `gpt-6.2-sol` | `deepseek-1017 (max)` |
|---:|---|---|---|---|---|---|
| 1 | `a23_oss_nats_deferred_pull_statuses` | Go | `nats-io/nats-server#8935` (`2026-11-24`) | `P / F` (`384s+1425s`) | `P / F` (`122s+635s`) | **`P / P`** (`339s+911s`) |
| 2 | `a23_oss_quic_go_zero_limit_data_blocked` | Go | `quic-go/quic-go#6358` (`2026-11-24`) | `P / F` (`217s+225s`) | `F / F` (`141s+253s`) | `F / F` (`607s+543s`) |
| 3 | `a23_oss_tokio_waker_clone_vtable` | Rust | `tokio-rs/tokio#8819` (`2026-11-26`) | `F / P` (`334s+510s`) | **`P / P`** (`254s+504s`) | `F / P` (`576s+730s`) |
| 4 | `a23_oss_zod_cyclic_memo_reparse` | TS | `colinhacks/zod#6768` (`2026-11-22`) | **`P / P`** (`267s+3318s`) | `F / P` (`191s+1029s`) | `F / F-P2P` (`797s+1149s`) |

---

## 5. Transparent Verifier Health-Check & Zero-Cost Re-Grading Audit

Following Charter §3.3 (every failure/inconclusive audited directly from raw verifier outputs; **zero task files or frozen snapshot hashes modified**):
1. **Docker Bridge Cold-Start Timeout (`src/slb/design_kernels/ts_crdt_acl_merger.py` & peers)**: `call_timeout=1.5s` caused an `INCONCLUSIVE` timeout on multi-peer Node 24 cold start inside 1.0-CPU Docker for `gpt-6.2-astra`. Raised `call_timeout` to `10.0s` across all 4 tight public kernels and 4 private kernels; offline Docker re-grading confirmed `gpt-6.2-astra` **PASS** (`45.7s`, 4/4 gates).
2. **Non-Python A1 Symbol Matching (`src/slb/v2/track_a_paired.py`)**: `_normalize_identifier` previously only stripped `.py` and checked exact equality, falsely rejecting valid crate/file prefixes and type/field annotations (`server/consumer.go: consumer.pendingDeliveries (map[uint64]*jsPubMsg)` for DeepSeek on NATS; `tokio::...` & `std::task::RawWaker::data` for Sol on Tokio). Upgraded to strict dot-segment boundary matching and offline re-graded all 12 A1 submissions at 0 API cost (DeepSeek `A1:nats` and Sol `A1:tokio` flipped `FAIL → PASS`; all other genuine state-machine/scenario failures remained `FAIL`).
3. **`c23_ts_payment_outbox_reconciler_daemon` Unspecified Exit-Code Assertion (`src/slb/program_services/ts_payment_outbox.py`)**: All 3 models preserved `starter/ledger.ts`'s `rc=0` unchanged-receipt behavior on `cancel`/`refund` for already-settled orders (faithfully obeying `intent.md` without erasing charges), while the verifier asserted `rc > 0`. Relaxed the verifier to accept either `rc > 0` or unchanged non-canceled JSON receipts while still rejecting any charge erasure; offline Docker re-grading flipped `sol` and `deepseek` to `PPP` (`PASS`), while `astra` still genuinely failed `concurrent` (`4.00s` submit timeout under lock contention).
4. **Cold Docker Go Compile Budget on `a23_oss_nats_deferred_pull_statuses`**: `deepseek-v4.1-flash-1017` passed `A2_F2P(3/3)` and exceeded the task's `120s` default `max_wall_seconds` by `6.2s` during the second fresh Docker container compile for `P2P` (`126.2s` total). Offline Docker re-grading with `--max-wall-seconds 360` confirmed `A2_F2P(3/3)` + `A2_P2P(3/3)` **`PASS`** (`127.4s`, `policy_overridden: true` transparently recorded in report metadata).
