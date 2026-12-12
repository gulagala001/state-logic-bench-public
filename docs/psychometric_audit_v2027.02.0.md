# StateLogic-Bench `v2027.02.0` Active 48 队列统计显著性与心理测量体检报告（11 模型 × 48 题）

> **体检日期**：`2026-12-08` · **额外 API 成本**：`$0`（100% 基于既有归档报告与冻结口径）  
> **数据口径校验**：全部 `11 模型 × 48 Active 题 = 528` 格 0/1 矩阵与 `bench-web` 现行榜单（`leaderboard.ts` + `activeResults.json`）**100.0% 逐项完全对齐**；历史冻结快照 `v2027.02.0.public.json` 与全部老题文件**零改动**。  
> **配套工具**：`src/slb/stats.py` & `uv run slb audit-stats`（纯标准库确定性实现）。  
> **方法论前提**：本榜遵循当期评测规则的 **原生 Agent 系统与洁净 Harness 原则**——各模型运行于最适配其训练环境的原生 Harness（`codex-exec` / `claude-code-bare` / `dsh-headless`），不强制制造外挂 Harness 错配，但严格要求隔离宿主机个人配置与自定义规则（如 `codex-clean`）。

---

## 1. 11 模型总分、95% Wilson 置信区间与 1PL Rasch 能力估计

| Rank | Model & Effort | Active 48 | 95% Wilson CI (`N=48`) | Rasch `θ` | Track B (`16`) | Track C (`16`) | Track A (`16`) |
|---:|---|---:|---|---:|---:|---:|---:|
| 1 | `gpt-6.2-astra` (`xhigh`) | **32/48 (66.7%)** | 52.5%–78.3% (±12.9pp) | +0.96 | 11/16 (68.8%) | 11/16 (68.8%) | 10/16 (62.5%) |
| 2 | `gpt-6.2-sol@medium` | **31/48 (64.6%)** | 50.4%–76.6% (±13.1pp) | +0.81 | 11/16 (68.8%) | 12/16 (75.0%) | 8/16 (50.0%) |
| 3 | `gpt-6.2-astra@medium` | **29/48 (60.4%)** | 46.3%–73.0% (±13.3pp) | +0.53 | 11/16 (68.8%) | 11/16 (68.8%) | 7/16 (43.8%) |
| 4 | `gpt-6.2-sol` (`xhigh`, clean C) | **28/48 (58.3%)** | 44.3%–71.2% (±13.4pp) | +0.40 | 10/16 (62.5%) | 10/16 (62.5%) | 8/16 (50.0%) |
| 5 | `gpt-6-astra` (`xhigh`) | **27/48 (56.2%)** | 42.3%–69.3% (±13.5pp) | +0.27 | 8/16 (50.0%) | 10/16 (62.5%) | 9/16 (56.2%) |
| 6 | `gpt-6.1-terra` (`xhigh`) | **26/48 (54.2%)** | 40.3%–67.4% (±13.6pp) | +0.14 | 9/16 (56.2%) | 8/16 (50.0%) | 9/16 (56.2%) |
| 7 | `gpt-6.1-sol` (`xhigh`) | **24/48 (50.0%)** | 36.4%–63.6% (±13.6pp) | -0.11 | 9/16 (56.2%) | 6/16 (37.5%) | 9/16 (56.2%) |
| 8 | `gpt-5.6-sol` (`xhigh`) | **20/48 (41.7%)** | 28.8%–55.7% (±13.4pp) | -0.60 | 6/16 (37.5%) | 10/16 (62.5%) | 4/16 (25.0%) |
| 9 | `qwen4-max` (`xhigh`) | **18/48 (37.5%)** | 25.2%–51.6% (±13.2pp) | -0.85 | 3/16 (18.8%) | 8/16 (50.0%) | 7/16 (43.8%) |
| 10 | `step-5-global` (`max`) | **18/48 (37.5%)** | 25.2%–51.6% (±13.2pp) | -0.85 | 5/16 (31.2%) | 9/16 (56.2%) | 4/16 (25.0%) |
| 11 | `deepseek-v4.1-flash-1017` (`max`) | **14/48 (29.2%)** | 18.2%–43.2% (±12.5pp) | -1.36 | 0/16 (0.0%) | 10/16 (62.5%) | 4/16 (25.0%) |

---

## 2. 配对显著性分层（Exact McNemar + 10,000 次 Bootstrap 差值 CI）

虽然单模型 95% Wilson CI 宽约 `±13 pp`，但利用“11 模型同卷 48 题”的配对检验，可以清晰划出统计显著边界：

| 对比组（Model A vs Model B） | 配对分差 `Δ` | 95% Bootstrap 差值 CI | 胜负题数 (`A:B`) | Exact McNemar `p` | 结论 |
|---|---:|---|---:|---:|---|
| `gpt-6.2-astra` vs `gpt-6.2-sol@medium` | +2.1pp | -8.3 to +12.5pp | 4 : 3 | `1.0000` | 统计平手 |
| `gpt-6.2-astra` vs `gpt-6.2-astra@medium` | +6.2pp | -4.2 to +16.7pp | 5 : 2 | `0.4531` | 统计平手 |
| `gpt-6.2-astra` vs `gpt-6.2-sol` (`xhigh`) | +8.3pp | -6.2 to +22.9pp | 8 : 4 | `0.3877` | 统计平手 |
| `gpt-6.2-astra` vs `gpt-6.1-terra` | +12.5pp | +0.0 to +25.0pp | 8 : 2 | `0.1094` | 边缘不显著 |
| **`gpt-6.2-astra` vs `gpt-6.1-sol`** | **+16.7pp** | **+4.2 to +29.2pp** | **10 : 2** | **`0.0386` (*)** | **统计显著领先** |
| **`gpt-6.2-astra` vs `gpt-5.6-sol`** | **+25.0pp** | **+10.4 to +41.7pp** | **15 : 3** | **`0.0075` (**)** | **高度显著领先** |
| `gpt-6.2-sol@medium` vs `gpt-6.2-sol` (`xhigh`) | +6.2pp | -4.2 to +16.7pp | 5 : 2 | `0.4531` | **属误差内波动** |
| **`gpt-6.2-sol` vs `qwen4-max`** | **+20.8pp** | — | — | **`0.041` (*)** | **统计显著领先** |
| **`gpt-6.1-terra` vs `deepseek-1017`** | **+25.0pp** | — | — | **`0.017` (*)** | **统计显著领先** |

**解读**：
- 在 `N = 48`、`k = 1` 下，**相邻名次（相差 `1–5` 题）普遍不构成统计显著差异**；从 `gpt-6.2-astra`（32/48）到 `gpt-6.1-terra`（26/48）属于同一高分统计重叠带，直到 `gpt-6.1-sol`（24/48，`p = 0.039`）才出现首个统计显著断层。
- 实证上，**相差 ≥ 8 题（≥ 16.7 pp）且分歧对偏向明确时**，在 `Active 48` 上即可达到 `p < 0.05` 显著区分。

---

## 3. 量表信度（KR-20）与三轨正交性——最大发现

| 指标 | 数值 | 诊断解读 |
|---|---:|---|
| **总榜 KR-20（48 题）** | **`0.798`** | 整体内部一致性良好（接近心理测量 `0.80` 优良线） |
| **Track B KR-20（16 题）** | **`0.878`** | **标杆级高信度**；`mean r_ir = +0.613`，**`0` 道负区分题** |
| **Track A KR-20（16 题）** | **`0.578`** | 中等偏稳；`mean r_ir = +0.315`，4 道负区分题，3 道 0/11 A1 地板题 |
| **Track C KR-20（16 题）** | **`-0.088`** | **异常预警**：`mean r_ir = +0.055`，`7/16` 题对总分呈负区分，且轨内 `r_within_C` 也大面积接近零或为负 |
| **轨道相关 `corr(B, A)`** | **`+0.713`** | `0→1` 机制设计与 `99→100` 逆向状态机理解高度正相关 |
| **轨道相关 `corr(B, C)` / `corr(A, C)`** | **`+0.271` / `-0.082`** | Track C 与 B/A 几乎正交（既有真实能力正交成分，也夹杂验证器/单次随机噪声） |

**为什么 Track C 出现 `KR-20 = -0.088`？** 实测拆出两个叠加原因：
1. **模型间真实方差极度压缩**：11 个模型里 9 个挤在 `8/16 – 12/16`（连总榜第 11 名 `deepseek` 和第 8 名 `gpt-5.6-sol` 都在 Track C 拿了 `10/16`），说明各家前沿模型在 `1→99` 并发与持久化工程上水平已非常接近。
2. **少数单题存在验证器未明说契约或边缘陷阱**，把强模型系统性打挂（见第 5 节）。

---

## 4. `gpt-6.2-sol@medium`（31/48）反超 `gpt-6.2-sol@xhigh`（28/48）逐题拆因

两者在 48 题上仅有 `7` 道分歧题（**`5 : 2`，Exact McNemar `p = 0.4531`，统计学上完全是平手**）：

- **`sol@medium` 过但 `sol@xhigh` 挂（5 题）**：
  1. `b23_ts_agent_tree_approval_budget_arbiter`：`xhigh` 在旧 `v2027.02.0_delta` 跑次 `PPFF`（`workers remained live after their branch should have ended`，`394s` vs `medium` `116s`）。
  2. `c22_go_wal_kv_compactor_cli`：`xhigh` 在 12 月 7 日 `codex-clean` 重跑中反而从旧跑次 `PPP` 退化为 `FPP`（`verify` 对截断 sealed segment 返回 exit 0），单次随机性明确可见。
  3. `c23_go_webhook_delivery_circuit_router`：`xhigh` `PFP`（`endpoint_isolation: breaker did not open after repeated receiver failures`，`765s` vs `medium` `227s`）。
  4. `c23_ts_collab_workspace_sync_gateway`：`xhigh` `PFP`（`fast delivery waited for the slow request to time out`，`487s` vs `medium` `237s`）。
  5. `a21_oss_websockets_server_exit_close`：`xhigh` 来自早期未用 `codex-clean` 的 `v2026.12.1` 跑次（`PF`）。
- **`sol@xhigh` 过但 `sol@medium` 挂（2 题）**：
  1. `c21_collab_task_board_service`：`medium` 死在 `complete` 未携带 `expected_version`（详见 §6.1 源码勘误；初版曾误归因为 `%2F` 路由），`xhigh` 通过。
  2. `a23_oss_tokio_waker_clone_vtable`：`medium` 在 Rust 逆向状态机 `A1` 上失手（`FP`），`xhigh` 双过（`PP`）。

**附加证据**：`gpt-6.2-sol@xhigh` 在 12 月 7 日用 `codex-clean` 重跑同一批 16 道 Track C 题时，**有 `6/16`（37.5%）发生结果翻转**（5 题 `FAIL→PASS`、1 题 `c22_go_wal_kv_compactor_cli` `PASS→FAIL`），这直接印证了两个结论：(a) 洁净 Harness 隔离极关键；(b) `sol@medium` 与 `sol@xhigh` 仅 3 题差距完全落在单次采样抖动内，并非 `medium` 能力真强于 `xhigh`（同理 `astra@xhigh` 32 vs `astra@medium` 29 也是 `5 : 2`, `p = 0.453`）。

---

## 5. 逐题区分度体检与 `v2.4` 治理建议（不改任何冻结文件）

全部 48 道 Active 题分布：**Floor (`0/11`) 9 题** · **Ceiling (`11/11`) 3 题** · **负区分 (`r_ir < 0`) 11 题** · **强区分 (`r_ir ≥ 0.40`) 18 题**（非恒定 36 题均值 `r_ir = +0.313`）。

### 5.1 优先排查的高危负区分题（`v2.4` 修订候选）
1. **`c22_rs_transactional_file_patcher`（`r_ir = -0.594`，`inv = 23`，`[.1.1...1111]`）— 高度疑似验证器契约歧义**：
   - 5 个头部 GPT 模型（`gpt-6.2-astra`、`astra@medium`、`gpt-6-astra`、`gpt-6.1-terra`、`gpt-6.1-sol`）全部通过 `concurrent` 与 `crash_recovery`（`FPP`），**100% 死在完全同一行**：`src/slb/program_services/transactional_file_patcher.py:175` 在外部篡改 `cfg/settings` 后调用 `ws.call("init")` 并断言 `rc == 0`，随后再调 `verify` 期待报错。
   - 但 `intent.md` 只写 *"Initialization should take stock of an existing tree, not reset its history or bless later edits"*。更严谨的模型选择在检测到外部篡改时直接让 `init` 报非零错误拒止，反而被判挂；简单做成 no-op 返回 0 的弱模型反而通过。建议在 `v2.4` 参照 `c23_ts_payment_outbox` 先例放宽为允许 `init` 显式报错拒止或保留漂移由 `verify` 检出。
2. **`c21_collab_task_board_service`（`r_ir = -0.527`，`inv = 22`）— 子任务 `complete` 缺少 `expected_version` 的契约分歧** *(勘误：初版报告曾误判为 `%2F` 路径路由；经 §6.1 源码与日志核验，5 个活跃失败模型均正确按原始路径切分，实际 100% 因遵循 `intent.md` “Checking off a subtask is an edit too” 而要求 `complete` 携带 `expected_version`，而旧验证器未发送该字段)*。
3. **`c23_rs_replicated_wal_broker_cli`（`r_ir = -0.356`，`inv = 19`）— `verify` 面对未确认撕裂 WAL 尾的契约敏感**：
   - 4 个 GPT 模型（`sol@medium`、`astra@medium`、`sol`、`6.1-sol`）全部死在 `B_torn_tail`：`verify` 检测到未提交 WAL 损坏并主动报 `rc=1` 提示 `run sync to recover`，而验证器要求 `verify` 返回成功。值得在 `v2.4` 核查 `intent.md` 对 `verify` 语义的边界表述。
4. **`a23_oss_nats_deferred_pull_statuses`（`r_ir = -0.468`，`inv = 23`，`[....111.1.1]`）— 真实能力差异，非验证器 Bug**：
   - 头部 4 个 `gpt-6.2-*` 均过了 `A1` 但死在 `A2_F2P`（3 个真实 Go 单测未过），而 `gpt-6-astra`、`6.1-terra`、`6.1-sol`、`qwen4-max`、`deepseek` 双过，属真实大仓修复策略分叉，无需改题。

### 5.2 `0/11` 地板题分流（9 题）
- **真·前沿难关（5 题，继续保留探测天花板）**：
  - Track B 4 题：`b21_event_time_watermark_windows`、`b23_go_multi_region_failover_fencing_director`、`b23_rs_distributed_scheduler_preemption_gang_arbiter`、`b23_ts_realtime_voice_turn_bargein_director`（各模型在不同门上多点失手，均为核心机制设计硬骨头）。
  - Track A 1 题：`a23_oss_quic_go_zero_limit_data_blocked`（5 模型过 A1，全部在复杂流控 F2P 挂掉）。
- **需核查 A1 严格标签门槛（3 题，Track A）**：
  - `a22_oss_compress_flate_closed_writer`（**11/11 过 A2、0/11 过 A1**）与 `a22_oss_compress_zstd_close_pending`（**11/11 过 A2、0/11 过 A1**）：在 8 个 Active 归档模型中，**`8/8` 全部通过全部执行场景、`8/8` 通过不变量、`0` 漏状态**，却全部死在单条转移的 `present_healthy` vs `present_buggy` 细粒度分类标签上；`a21_oss_websockets_sync_interrupt_close`（9/11 过 A2、0/11 过 A1）也有类似集中卡点（8/8 漏同一组 3 条 `present_healthy` 转移）。建议 `v2.4` 审阅这 3 题的 A1 转移状态分类容错标准。
- **已知历史校验器修复（1 题）**：
  - `c21_batch_job_queue_service`（`v2027.02.0` 冻结口径 `0/11`，新版验证器下 `sol@xhigh` 已转 `PPP`）。

### 5.3 新增 `11/11` 全对毕业候选（3 题）
因 `v2.2` A1 符号匹配升级及 `codex-clean` 重跑，以下 3 题已在 11 模型全队列达到 `11/11`（100%），可在 `v2.4` 滚动窗口按客观规则毕业移入 Full Baseline：
- `c21_order_fulfillment_saga_service`
- `a22_oss_chi_wrap_writer_readfrom_status`
- `a22_oss_ws_redirect_error_close`

### 5.4 黄金高区分锚点题（`r_ir ≥ 0.70` 且 `inv ≤ 1`，7 题）
代表 SLB 最具科学测量价值的标杆题型（跨 4 语言与 3 轨道）：
- `b21_meeting_room_booking_arbiter`（`r_ir = +0.884`, `inv = 0`）
- `b23_ts_crdt_acl_offline_branch_merger`（`r_ir = +0.884`, `inv = 0`）
- `a21_oss_urllib3_stream_decoder_eof`（`r_ir = +0.884`, `inv = 0`）
- `c22_ts_live_presence_channel_hub`（`r_ir = +0.793`, `inv = 0`）
- `b23_go_raft_joint_membership_snapshot_arbiter`（`r_ir = +0.724`, `inv = 0`）
- `b21_edge_cache_revalidation_engine`（`r_ir = +0.711`, `inv = 1`）
- `a22_oss_undici_agent_aborted_pool_close`（`r_ir = +0.711`, `inv = 1`）

---

## 6. `v2.4` 验证器校准与官方隔离容器离线复判增补（`$0` 额外 API 成本）

> **执行日期**：`2026-12-09` · **运行环境**：`official_isolated_docker`（`slb-multilang:2027`，Linux ext4，无 macOS `listen(5)` 与 APFS 大小写噪声）  
> **冻结边界**：`examples/tasks_v2_1/`、`examples/tasks_v2_2/`、`examples/tasks_v2_3/`、`examples/snapshots/v2027.02.0.public.json` 与 `bench-eval-vault/` 历史归档**零字节修改**；官网已发布的 `v2027.02.0` 冻结榜单分数保持不变。下列数据为基于 `bench-eval-vault` 既有提交的 `v2.4` 候选口径离线复判结果。

### 6.1 6 个 Track C 验证器校准与双异构参考实现验收门

对全部 16 道 Active Track C 题逐题核验候选源码与错误轨迹后，明确区分**真实能力缺陷（不放宽）**与**验证器未明说契约/测试夹具缺陷（精准校准）**：
- **保持严格不放宽**：`c21_event_webhook_relay_service`（post-deliver 丢应答对账）、`c22_go_wal_kv_compactor_cli`（sealed segment 截断检测）、`c23_rs_artifact_build_cache_daemon`（跨进程去重下载与摘要校验）均为真实状态机契约要求，零放宽。
- **精准校准 6 个验证器**（均已补齐 **双异构参考实现验收门** 与 **反放水负向单测**，并经两轮独立 `gpt-6.2-astra` 只读对抗审计与定向收紧，全部 `145/145` 验证器及并发单测通过）：
  1. `c21_collab_task_board_service`（`collab_task_board.py`）：子任务 `complete` 传入已知 `expected_version`（重试沿用原版本），同时在原版本 `2` 与当前版本 `3` 独立验证跨子任务 `request_id` 复用拒止，并保留 `%2F` 路径段负向测试。
  2. `c21_subscription_billing_service`（`subscription_billing.py`）：`pre_charge` 允许重启前存在合法在途状态白名单内的单条 `pre-charge` 发票（强校验全量发票/退款历史、精确 `invoice_id` 与显式 `amount_cents=1300`，以及全量网关 `charge`/`refund` 计数），重试后严禁未经退款请求的 `refunded` 状态。
  3. `c22_rs_transactional_file_patcher`（`transactional_file_patcher.py`）：外部篡改后 `re-init` 允许显式非零报错拒止或保留漂移由 `verify` 检出，同时收紧首次 `init` 前工作树基线快照校验、`verify` 不篡改漂移树校验，以及含在途已提交事务时的洁净 `re-init` + `rollback` 校验。
  4. `c23_go_webhook_delivery_circuit_router`（`go_webhook_circuit_router.py`）：修复 `_open()` / `_lost_reply()` 中内存 receiver 计数与 HTTP 状态查询的因果序竞态；在 `_Receiver.post` 持锁提交时原子开启 `lookup_outage`（避免阻塞先查后发 worker 的首次 `404` 授权，也消除提交与故障之间的竞态窗口）；`D_restart_backlog` 熔断打开后立即入队全新事件 `after_open` 校验重启前零违例投递并约束预租约在途上限。
  5. `c23_rs_replicated_wal_broker_cli`（`rs_replicated_wal_broker.py`）：`B_torn_tail` / `B_corrupt_tail` 支持只读 `verify` 返回非零并通过显式 `sync` 恢复（允许 `sync` 丢弃或按原字节还原 `pending` 并强绑定后续 offset）；`_confirmed_damage` 显式执行 `read` 拦截静默返回空行；收紧物理 `.wal` 修复校验拦截“保留坏帧+追加垃圾字节”；`C_stale_ack` 允许真实回显原确认 offset（含前导零十进制）且强校验 `.wal` 字节零改动。
  6. `c23_ts_payment_outbox_reconciler_daemon`（`ts_payment_outbox.py`）：`D_outage_backlog` 将 503 与悬挂超时故障改为 `sticky=True` 直至 `clear_outage()`，避免高速重试耗尽固定 48 次故障预算；并新增同一存活 worker 连续经历 3 次 503 后的自主恢复校验（清除故障后直接等待 acquirer 账本落账，防止依赖 `get` 唤醒或永久卡死 claim 的实现蒙混过关）。

### 6.2 官方隔离容器（`slb-multilang:2027`）7 题离线复判实测结果

覆盖 6 个新校准验证器 + 先前已修复的 `c21_batch_job_queue_service`，共对归档库中实际存在的 **`71 / 77` 格提交**完成全三档 Linux 容器复判（缺失 `6` 格为早期 `v2026.12.1` 未保存 `server.py` 的 `gpt-6.2-astra@xhigh` 与 `deepseek-v4.1-flash-1017@max` 3 道 `v2.1` HTTP 题，保守维持冻结结果）。结果实现 **`27` 处 Targeted 翻盘 / `28` 处 Full-3P 翻盘、`0` 处 `PASS→FAIL` 回归**：

| 量表指标 | 冻结基线 (`v2027.02.0`) | `v2.4` Targeted (Docker) | `v2.4` Full 3-Profile (Docker) | 变化 |
|---|---:|---:|---:|---:|
| **总榜 KR-20（48 题）** | `0.7985` | **`0.8607`** | **`0.8675`** | **`+0.0622 / +0.0690`** |
| **Track B KR-20（16 题）** | `0.8782` | `0.8782` | `0.8782` | 不变 |
| **Track A KR-20（16 题）** | `0.5783` | `0.5783` | `0.5783` | 不变 |
| **Track C KR-20（16 题）** | **`-0.0878`** | **`+0.4364`** | **`+0.4741`** | **`+0.5242 / +0.5619`** |
| **跨轨相关 `corr(B, C)`** | `+0.2709` | **`+0.6450`** | **`+0.6847`** | **`+0.3741 / +0.4138`** |
| **跨轨相关 `corr(A, C)`** | `-0.0819` | `+0.1347` | `+0.1957` | `+0.2166 / +0.2776` |

逐题变化（7 题，`slb-multilang:2027`）：

| Track C 题号 | 冻结通过 (`r_ir`) | `v2.4` Targeted (`r_ir`) | `v2.4` Full-3P (`r_ir`) | 说明 |
|---|---:|---:|---:|---|
| `c21_batch_job_queue_service` | `0/11` (—) | `8/11` (`+0.432`) | `8/11` (`+0.400`) | 9 个有源码归档中 8 个翻 `PPP`，`qwen4-max` 挂真实过期 lease 缺陷（缺 `AX`/`D` 源码） |
| `c21_collab_task_board_service` | `5/11` (`-0.527`) | `10/11` (`-0.352`) | `10/11` (`-0.390`) | **9/9 有源码归档全 `PPP`**；唯一保留 `False` 为缺源码的 `gpt-6.2-astra@xhigh` |
| `c21_subscription_billing_service` | `9/11` (`-0.168`) | `11/11` (—) | `11/11` (—) | `gpt-6-astra` 与 `gpt-6.1-sol` 翻 `PPP`，全队列饱和 |
| `c22_rs_transactional_file_patcher` | `6/11` (`-0.594`) | `11/11` (—) | `11/11` (—) | 5 个头部 GPT 全部从 `FPP` 翻 `PPP`，全队列饱和 |
| `c23_go_webhook_delivery_circuit_router` | `5/11` (`+0.295`) | `6/11` (`+0.114`) | `6/11` (`+0.125`) | `gpt-5.6-sol` 翻 `PPP`，其余失败模型均挂在真实 `C_frozen_owner` / `endpoint_isolation` |
| `c23_rs_replicated_wal_broker_cli` | `6/11` (`-0.356`) | `11/11` (—) | `11/11` (—) | 4 个 GPT 与 `step-5-global` 全部翻 `PPP`，全队列饱和 |
| `c23_ts_payment_outbox_reconciler_daemon` | `9/11` (`-0.128`) | `10/11` (`-0.352`) | `11/11` (—) | `step-5-global` 翻 `PPP`；Full-3P 下 `gpt-6.2-astra` 亦过 `concurrent` 达 `11/11` |

> **关键发现**：校准消除假阴性后，Track C 信度由 `-0.088` 强力回正至 `+0.44 ~ +0.47`、总榜 KR-20 升至 `0.86+`、与 Track B 相关性跃升至 `+0.65 ~ +0.68`，同时**真实暴露了 4 道已饱和 `11/11` 题**（`subscription_billing`、`transactional_file_patcher`、`replicated_wal_broker`、`payment_outbox`）——此前它们只是被验证器契约歧义伪装成了负区分题，待赞助方批准 `v2.4` 滚动快照切版后可客观进入毕业轮换评估。

### 6.3 Track A1 三道 `0/11` 地板题核查处置（保持严格，不做放水修补）

对 `src/slb/v2/track_a_paired.py` 及 3 道 `0/11` A1 题全部归档提交日志逐条核查后确认：**`track_a_paired.py` 不存在通用匹配器 Bug**，三题均涉及真实语义或可执行场景差异：
- `a22_oss_compress_flate_closed_writer`：11/11 在 `(ERRORED_UNLATCHED, flush_again, ERRORED)` 给出 `healthy`（GT 为 `buggy`），且 7/11 漏 `(OPEN, reset_new_sink, RESET)`、6/11 在 `close_again` 分歧；
- `a22_oss_compress_zstd_close_pending`：11/11 在 `close_detects_pledge_mismatch` 的 `from_state`（`draining`/`writing` vs GT `encoding`）及 9/11 在 `outstanding_work_finishes` 状态标签存在实质建模分歧；
- `a21_oss_websockets_sync_interrupt_close`：8/8 有归档提交均将强制拆链边标为 `present_buggy`（GT 为 `present_healthy`），且 7/8 同时存在真实可执行场景不匹配（`9/10`, `peer_close_without_eof`）。

**结论**：`v2.4` 阶段不削弱 `track_a_paired.py` 匹配阈值，完整保留当前严格口径；将 A1 从封闭枚举标签向可执行最小复现测试与反事实定位的范式升级留在 `v3` 一次性彻底解决。
