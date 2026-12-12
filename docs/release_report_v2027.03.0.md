# StateLogic-Bench `v2027.03.0` 发布与评测报告

**2026 年 12 月 12 日实测更新。** 五组共同覆盖的 9 道新题中，GPT-6.2 Sol 通过 8 道，DeepSeek 1017 和两组 Astra 各通过 7 道，Step-5 Global 通过 5 道。10 组配对检验中最小的 p 值为 0.25，不能据此判断稳定的先后顺序。完整 12 题只有 1017 和 Step 有成绩，分别为 8/12 和 6/12。完整 48 题只有 Step 覆盖，成绩为 18/48。

**最常见的失分点是理解之后仍未修好。** 按每个配置在每道新题上的可判定结果计，机制设计通过 8/10 次，工程实现通过 24/25 次，真实开源仓库的理解与修复联合通过 6/18 次。后者有 7 次通过了理解测试，独立提交的修复仍然失败。例如两组 Astra 都正确预测了 Redis 的全部场景，也能复现故障，但修复后仍有连接沿用 20 秒的维护超时，没有恢复到配置的 2 秒。各赛道题型、题量和缺项不同，这些比例只描述本轮样本。

[2026 年 12 月 9 日冻结的题库](../examples/snapshots/v2027.03.0.public.json)共 90 道公开题、119 个评测项。其中主榜 48 题、64 项，归档 42 题、55 项。[本期增量](../examples/snapshots/v2027.03.0_delta.public.json)有 12 道新题、17 项，全部晚于统一参考日 `2026-10-01`。主榜有 46 道题晚于此日期。日期筛选采用严格的大于关系，无法据此判断某个模型实际见过哪些代码。

## 1. 新增 12 题的单轮结果

五个配置各运行一轮。85 次作答请求中，78 次取得提交，7 次在服务端安全检查时中止。没有改写提示、重试或补答。五个配置都有完整判定的题目共 9 道。下表按共同题的通过数排列，末两列单独列出完整 12 题的覆盖和总分。

| 模型 | 推理强度 | B 机制 | C 工程 | A 理解与修复 | 共同题 | Wilson 95% 区间 | 新题覆盖 | 12 题总分 |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| GPT-6.2 Sol | xhigh | 2/2 | 5/5 | 1/2 | **8/9** | 56.5% – 98.0% | 10/12 | — |
| DeepSeek 1017 | max | 1/2 | 5/5 | 1/2 | **7/9** | 45.3% – 93.7% | 12/12 | 8/12 |
| GPT-6.2 Astra | xhigh | 2/2 | 5/5 | 0/2 | **7/9** | 45.3% – 93.7% | 9/12 | — |
| GPT-6.3 Astra | xhigh | 2/2 | 5/5 | 0/2 | **7/9** | 45.3% – 93.7% | 10/12 | — |
| Step-5 Global | max | 1/2 | 4/5 | 0/2 | **5/9** | 26.7% – 81.1% | 12/12 | 6/12 |

### 没有取得提交的项目

- [hyperium/hyper#4300](https://github.com/hyperium/hyper/pull/4300) 的 A1 未收到 GPT-6.2 Sol、GPT-6.3 Astra、GPT-6.2 Astra 的提交。
- [nats-io/nats.go#2298](https://github.com/nats-io/nats.go/pull/2298) 的 A1 未收到 GPT-6.2 Sol、GPT-6.3 Astra、GPT-6.2 Astra 的提交。
- [quic-go/quic-go#6428](https://github.com/quic-go/quic-go/pull/6428) 的 A1 未收到 GPT-6.2 Astra 的提交。

缺项保留原始中断记录。涉及的题目不进入共同题分母，缺项配置不报完整总分。无效答案仍作为已提交但未通过的结果。模型、推理强度、原生工具和运行环境共同影响表现。

单看各自有判定的新题，GPT-6.2 Sol 通过 9/10，GPT-6.3 Astra 通过 8/10，GPT-6.2 Astra 通过 7/9。三者的覆盖范围不完全一致，横向比较使用上表的共同题。

完整 12 题的 Wilson 95% 区间为 DeepSeek 1017 39.1% – 86.2%，Step-5 Global 25.4% – 74.6%。

### 通过哪一步

以下诊断使用 12 题的可观察分项。C 的三个数字依次为通过功能、并发、恢复检查的题数，各自分母都是 5。A 分别列出 A1 和 A2 的通过数与可观察总数。“仅理解”和“仅修复”限两项均有结果的题目。安全检查、复现、场景预测和无回归检查只统计有实际执行证据的结果。场景预测按单个场景计数，一题中的所有预测和复现测试均通过才算 A1 通过。

| 模型 | B 安全 | C 功能 / 并发 / 恢复 | A 理解 · 修复 | 仅理解 / 仅修复 | A1 复现 | 场景正确 | A2 无回归 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| GPT-6.2 Sol | 2/2 | 5 / 5 / 5 | 3/3 · 4/5 | 1 / 0 | 3/3 | 30/30 | 4/4 |
| DeepSeek 1017 | 1/2 | 5 / 5 / 5 | 4/5 · 3/5 | 2 / 1 | 4/5 | 46/46 | 3/3 |
| GPT-6.3 Astra | 2/2 | 5 / 5 / 5 | 3/3 · 2/5 | 2 / 0 | 3/3 | 30/30 | 2/2 |
| GPT-6.2 Astra | 2/2 | 5 / 5 / 5 | 2/2 · 3/5 | 2 / 0 | 2/2 | 22/22 | 3/3 |
| Step-5 Global | 1/2 | 5 / 5 / 4 | 1/5 · 2/5 | 0 / 1 | 3/4 | 33/38 | 2/2 |

### 工具与消耗

用时包含中止前的作答端时间，C 的同一份代码只计一次。净 Token 为输入与输出之和，不计缓存读取。未返回用量的请求不估算 Token。不同客户端的计数口径存在差异，订阅额度也不能按 API 标价直接折算。

| 模型 | 原生客户端 | 作答环境 | 累计小时 | 净 Token | 计量覆盖 |
| --- | --- | --- | ---: | ---: | ---: |
| GPT-6.2 Sol | `codex-exec 0.177.1` | 宿主机 | 1.82 | 1,208,391 | 15/17 |
| DeepSeek 1017 | `dsh-headless 0.2.2-rc.3` | 宿主机 | 4.94 | 5,340,868 | 17/17 |
| GPT-6.3 Astra | `codex-exec 0.177.1` | 宿主机 | 2.13 | 1,121,822 | 15/17 |
| GPT-6.2 Astra | `codex-exec 0.177.1` | 宿主机 | 1.67 | 922,260 | 14/17 |
| Step-5 Global | `codex-exec 0.175.0` | 独立容器 | 1.74 | 1,435,120 | 17/17 |

## 2. 滚动主榜 48 题

主榜合并新增成绩与可核验的历史留用题。完整覆盖时才列出总分。历史缺口集中在批处理队列、协作任务板两道题。GPT-6.3 Astra 缺少同配置的上一轮记录。

| 模型 | 留用题已通过 / 可核验 | 新题 | 总覆盖 | B / C / A | 完整总分 | Wilson 95% 区间 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Step-5 Global | 12/36 | 6/12 | 48/48 | 4 / 11 / 3 | 18/48 | 25.2% – 51.6% |
| DeepSeek 1017 | 6/34 | 8/12 | 46/48 | 1 / — / 4 | — | — |
| GPT-6.2 Sol | 21/36 | — | 46/48 | 10 / 12 / — | — | — |
| GPT-6.2 Astra | 25/34 | — | 43/48 | 11 / — / — | — | — |
| GPT-6.3 Astra | — | — | 10/48 | — / — / — | — | — |

### 有留用题记录的 4 个配置共同覆盖 43 题

这个补充比较使用留用题和新题的覆盖交集。只根据是否有判定筛选。各轨题量与主榜不同，不能折算成 48 题总分。

| 模型 | B | C | A | 共同覆盖题通过数 | Wilson 95% 区间 |
| --- | ---: | ---: | ---: | ---: | ---: |
| GPT-6.2 Astra | 11/16 | 13/14 | 8/13 | **32/43** | 59.8% – 85.1% |
| GPT-6.2 Sol | 10/16 | 10/14 | 7/13 | **27/43** | 47.9% – 75.6% |
| Step-5 Global | 4/16 | 9/14 | 2/13 | **15/43** | 22.4% – 49.8% |
| DeepSeek 1017 | 1/16 | 9/14 | 3/13 | **13/43** | 18.6% – 45.1% |

在 43 题交集上，GPT-6.2 Astra 和 Sol 分别通过 32 道和 27 道，精确 McNemar 检验的 p 值为 0.180。新题和跨期交集的顺序并不相同。两者覆盖的工程任务不同，不能从单轮分数反推模型随时间的进步。

## 3. 同卷配对比较

下表保留单次比较的原始值。另见[多重比较校正和逐轨敏感性复核](discrimination.md)。

仅比较覆盖完整的配置。独过数为一方通过、另一方未通过的题数。差值按前者减后者计算，单位为百分点。区间使用精确卷积计算的配对 Bootstrap，p 值来自双侧精确 McNemar 检验，未做多重比较校正。在小样本上，未检出差异也不能证明两者等效。

| 题数 | 前者 | 后者 | 各自独过 | 差值 | 差值 95% 区间 | p |
| ---: | --- | --- | ---: | ---: | ---: | ---: |
| 9 | GPT-6.2 Sol | DeepSeek 1017 | 1 / 0 | 11.1 | [0.0, 33.3] | 1 |
| 9 | GPT-6.2 Sol | GPT-6.2 Astra | 1 / 0 | 11.1 | [0.0, 33.3] | 1 |
| 9 | GPT-6.2 Sol | GPT-6.3 Astra | 1 / 0 | 11.1 | [0.0, 33.3] | 1 |
| 9 | GPT-6.2 Sol | Step-5 Global | 3 / 0 | 33.3 | [0.0, 66.7] | 0.25 |
| 9 | DeepSeek 1017 | GPT-6.2 Astra | 1 / 1 | 0.0 | [-33.3, 33.3] | 1 |
| 9 | DeepSeek 1017 | GPT-6.3 Astra | 1 / 1 | 0.0 | [-33.3, 33.3] | 1 |
| 9 | DeepSeek 1017 | Step-5 Global | 2 / 0 | 22.2 | [0.0, 55.6] | 0.5 |
| 9 | GPT-6.2 Astra | GPT-6.3 Astra | 0 / 0 | 0.0 | [0.0, 0.0] | 1 |
| 9 | GPT-6.2 Astra | Step-5 Global | 2 / 0 | 22.2 | [0.0, 55.6] | 0.5 |
| 9 | GPT-6.3 Astra | Step-5 Global | 2 / 0 | 22.2 | [0.0, 55.6] | 0.5 |
| 12 | DeepSeek 1017 | Step-5 Global | 2 / 0 | 16.7 | [0.0, 41.7] | 0.5 |
| 43 | GPT-6.2 Astra | GPT-6.2 Sol | 7 / 2 | 11.6 | [-2.3, 25.6] | 0.1797 |
| 43 | GPT-6.2 Astra | Step-5 Global | 18 / 1 | 39.5 | [23.3, 55.8] | 7.6e-05 |
| 43 | GPT-6.2 Astra | DeepSeek 1017 | 21 / 2 | 44.2 | [25.6, 60.5] | 6.6e-05 |
| 43 | GPT-6.2 Sol | Step-5 Global | 15 / 3 | 27.9 | [9.3, 44.2] | 0.007538 |
| 43 | GPT-6.2 Sol | DeepSeek 1017 | 17 / 3 | 32.6 | [13.9, 51.2] | 0.002577 |
| 43 | Step-5 Global | DeepSeek 1017 | 7 / 5 | 4.7 | [-11.6, 20.9] | 0.7744 |

## 4. 这轮测到了什么

仅看五个配置都有完整判定的 9 道题，有 5 题全部通过、1 题全部未通过，0 题的校正项余相关为负。仅有五组观测，单题结果适合用来排查测量问题，不能单独决定题目去留。

| 新题 | 通过配置数 |
| --- | ---: |
| [多进程租约工作协调器（真进程 SIGKILL/SIGSTOP）](../examples/tasks_v3_0/b30_go_multiproc_lease_work_coordinator) | 5/5 |
| [真异步 Agent 工具审批与中断循环内核](../examples/tasks_v3_0/b30_py_async_agent_tool_approval_loop) | 3/5 |
| [金丝雀发布编排守护进程（chi/v5 + bbolt）](../examples/tasks_v3_0/c30_go_chi_bbolt_deploy_rollout_orchestrator) | 5/5 |
| [FastAPI Agent 工具审批与持久化出站网关](../examples/tasks_v3_0/c30_py_fastapi_agent_approval_gateway) | 5/5 |
| [栅栏令牌持久化任务调度守护进程（Rust serde）](../examples/tasks_v3_0/c30_rs_serde_fenced_job_scheduler_daemon) | 4/5 |
| [实时协同文档批注与 SSE 离线回放中心](../examples/tasks_v3_0/c30_ts_realtime_collab_comment_thread_hub) | 5/5 |
| [离线预约与幂等支付账本（Node 24 node:sqlite）](../examples/tasks_v3_0/c30_ts_sqlite_offline_booking_ledger) | 5/5 |
| [hyper · HTTP/1.1 缓冲响应体下 100-Continue 写序错乱 (PR #4300)](../examples/tasks_v3_0/a30_oss_hyper_h1_continue_write_order) | 2/2 |
| [nats.go · 异步发布超时回调重发死锁 (PR #2298)](../examples/tasks_v3_0/a30_oss_nats_go_async_pub_republish_deadlock) | 0/2 |
| [quic-go · MAX_STREAMS 帧合并与丢包防重传 (PR #6428)](../examples/tasks_v3_0/a30_oss_quic_go_max_streams_coalesce) | 2/4 |
| [redis-py · 异步集群 SMIGRATED 状态重置 (PR #4728)](../examples/tasks_v3_0/a30_oss_redis_async_cluster_smigrated_reset) | 2/5 |
| [Zod v4 · Union 共享校验错误归并 (PR #6772)](../examples/tasks_v3_0/a30_oss_zod_union_shared_issue_coalesce) | 0/5 |

### 从判定记录能看出什么

两道 B 题合计通过 8/10，五道 C 题合计通过 24/25。五个配置全都通过了其中五道。这个小样本提示部分新题已经较容易，但单轮结果不足以支持更换题目。下面几个例子说明为什么应把预测、复现、修复和回归分开看。

- **理解正确，修复仍可能漏掉边界。** 三组 GPT 在 Redis 题上都通过了复现测试，9 个场景也全部预测正确。独立修复时，只有 GPT-6.2 Sol 和 1017 通过了全部用例。
- **修复成功，理解仍缺证据。** 三组 GPT 的 NATS 补丁都通过了 4 个故障用例和 4 个回归用例。A1 在服务端中止，无法判断是否理解根因，因此不列为“仅修复”或联合通过。
- **区分环境超时和程序超时。** GPT-6.3 Astra 在 Hyper 修复题中用 16.84 秒完成构建，随后在首个分块响应测试中一直没有完成，触及 120 秒单组限制。这个结果保留为超时失败。
- **Zod 的断言对顺序敏感。** 三组 GPT 各有 5 个故障用例未通过。题面要求保留不同分支的报错，但没有明确最外层错误列表的顺序。在独立副本中仅忽略最外层顺序，保留重复次数、路径和分支顺序，三组都只剩 2 个失败。它们仍未通过异步互斥联合的去重检查，也丢失了外层校验应给出的错误。1017 在相同诊断下从 5 项失败降至 1 项，Step 从 7 项降至 4 项。五组都没有通过外层校验用例。参考补丁通过原版和诊断版的全部 13 个用例。这次分析没有改变任何整题结果。后续版本宜写明顺序和互斥联合的适用范围，或只验证问题描述所要求的顺序。
- **能复现故障，也可能漏掉边界条件。** Step-5 Global 提交的 NATS 测试在原版和仅改注释的版本上都能复现，在修复版上通过。但它只答对 8 个场景中的 7 个，漏掉了待确认容量为 1 时的可观察结果，因此 A1 未通过。
- **场景全对，复现测试也可能失效。** 1017 预测对了全部 46 个场景，包括 QUIC 的 8 个场景，测试在原版上也复现了故障。但它引用的内部构造函数在上游修复后改变了参数类型，测试没能编译。该模型另一次独立提交的 QUIC 修复通过了全部 6 个用例。
- **格式无效与测试失败分开记录。** Step-5 Global 的 QUIC 提交使用了公开枚举之外的预测值，未进入复现执行。这道题标为无效，不列入已执行复现测试的分母。
- **正常运行通过，故障期仍可能阻塞。** Step-5 Global 的 Rust 调度器通过了功能和并发检查。一个任务的外部发布持续失败时，后台循环反复选中它，健康任务的结果在观察窗口内也未发布，恢复检查未通过。

## 5. 怎么读这轮成绩

每个配置对 B 的 2 题、C 的 5 题各发起一次作答，在 A 的 5 个仓库里分别请求理解与修复，合计 17 次独立作答请求。C 每份代码经过功能、并发和恢复验证，三档共用同一份提交及摘要。A1 需预测边界场景并交付可执行的复现测试。A2 从原始仓库和故障症状独立出发。C 需要三档全过，A 需要两部分全过。每个配置最终有 27 份分项报告（含中断记录），按 12 道题计分。

所有实际提交均在断网的 Docker 容器内判分。Step-5 Global 通过独立的作答容器运行，符合本期增量双容器条件。GPT 使用宿主机上的 Codex，DeepSeek V4.1 Flash 1017 使用宿主机上的 DSH 和百炼 Token Plan。两种宿主机作答方式都标为非官方。历史成绩跨环境沿用，48 题合并结果均作为研究数据。历史 [v2027.02.0 的 11 配置原榜](pilot_report_v2027.02.0.md)保持冻结。

1017 的前 5 项使用 DSH 原生工具设置。Rust 调度题中，客户端自动生成了同为 1017 max 的辅助会话。计量合并了主会话的 99 条和辅助会话的 31 条用量记录，只计算一次实际作答。其余 12 项关闭原生委派工具。模型、强度和提供方保持不变。两组工具配置分别校验，合并行用于描述这次实验，不代表固定工具设置的完整测量。

### 计分与复核

- **B 的两道题**。只读镜像缺少 Python 预编译缓存。部分作答在启动工作进程时耗尽预算。保留原报告，统一在预编译镜像上以相同种子和时限重新判定全部 10 份已保存的 B 提交。两份原本超时的 GPT-6.3 Astra 提交改判通过。
- **C 的审批网关**。本机虚拟机的 Unix 时钟在 30 秒内相对单调时钟后退约 0.51 秒，而测试的审批有效期为 0.7 秒。验证器现在等两种时钟都越过截止时间，错过测量窗口则报告环境异常。五个配置各自保存的同一份代码统一复核三档，Step-5 Global 的功能项由失败改判通过，其余 14 项结论不变。错误延长有效期的变异实现仍会被拒绝。
- **留用题**。从上一版主榜抽取 36 道内容摘要未变的题。对其中三道受 v2.4 校准影响的 C 题，用此前归档的三档复判替代对应旧成绩。上一期 11 配置的 33 个交叉项中有 29 份源码可查，共 14 项改判，其中批处理队列 8 项、协作任务板 5 项、Webhook 熔断路由 1 项。其余 4 项缺原始提交，相关配置不报 48 题总分。
- **样本限制**。只采集一轮。Wilson 95% 区间描述题目样本的不确定性，不能估计重复运行的波动。新增模型家族、重复采样和[人类工程师对照](HUMAN_BASELINE_PROTOCOL.md)均未纳入本轮。人类实测样本数为 0。没有补跑历史题。

## 6. 题目与参考实现验收

本期用两套参考实现交叉验证 B 和 C。B 共 4 项，C 按 5 题 × 2 实现 × 3 档共 30 项，34 项全部通过。A 的 5 个仓库共有 46 个预测场景，其中 21 个触发违约、25 个不触发。A2 的 20 个故障用例要求原版失败、修复后通过，另有 19 个回归用例要求修复前后都通过。可信场景生成器在本机运行，A1 提交的复现测试与 A2 测试在断网容器执行。

| 赛道 | 题目 | 语言 | 日期 | 验收内容 |
| --- | --- | --- | --- | --- |
| B | [多进程租约工作协调器（真进程 SIGKILL/SIGSTOP）](../examples/tasks_v3_0/b30_go_multiproc_lease_work_coordinator) | Go | 2026-12-09 | 四项检查，随机交错 8 组 |
| B | [真异步 Agent 工具审批与中断循环内核](../examples/tasks_v3_0/b30_py_async_agent_tool_approval_loop) | Python | 2026-12-09 | 四项检查，随机交错 15 组 |
| C | [金丝雀发布编排守护进程（chi/v5 + bbolt）](../examples/tasks_v3_0/c30_go_chi_bbolt_deploy_rollout_orchestrator) | Go | 2026-12-09 | 双参考实现均通过三档 |
| C | [FastAPI Agent 工具审批与持久化出站网关](../examples/tasks_v3_0/c30_py_fastapi_agent_approval_gateway) | Python | 2026-12-09 | 双参考实现均通过三档 |
| C | [栅栏令牌持久化任务调度守护进程（Rust serde）](../examples/tasks_v3_0/c30_rs_serde_fenced_job_scheduler_daemon) | Rust | 2026-12-09 | 双参考实现均通过三档 |
| C | [实时协同文档批注与 SSE 离线回放中心](../examples/tasks_v3_0/c30_ts_realtime_collab_comment_thread_hub) | TypeScript | 2026-12-09 | 双参考实现均通过三档 |
| C | [离线预约与幂等支付账本（Node 24 node:sqlite）](../examples/tasks_v3_0/c30_ts_sqlite_offline_booking_ledger) | TypeScript | 2026-12-09 | 双参考实现均通过三档 |
| A | [hyper · HTTP/1.1 缓冲响应体下 100-Continue 写序错乱 (PR #4300)](../examples/tasks_v3_0/a30_oss_hyper_h1_continue_write_order) | Rust | 2026-12-07 | [hyperium/hyper#4300](https://github.com/hyperium/hyper/pull/4300) · 场景 8 · F2P 3 · P2P 3 |
| A | [nats.go · 异步发布超时回调重发死锁 (PR #2298)](../examples/tasks_v3_0/a30_oss_nats_go_async_pub_republish_deadlock) | Go | 2026-12-08 | [nats-io/nats.go#2298](https://github.com/nats-io/nats.go/pull/2298) · 场景 8 · F2P 4 · P2P 4 |
| A | [quic-go · MAX_STREAMS 帧合并与丢包防重传 (PR #6428)](../examples/tasks_v3_0/a30_oss_quic_go_max_streams_coalesce) | Go | 2026-12-06 | [quic-go/quic-go#6428](https://github.com/quic-go/quic-go/pull/6428) · 场景 8 · F2P 3 · P2P 3 |
| A | [redis-py · 异步集群 SMIGRATED 状态重置 (PR #4728)](../examples/tasks_v3_0/a30_oss_redis_async_cluster_smigrated_reset) | Python | 2026-12-03 | [redis/redis-py#4728](https://github.com/redis/redis-py/pull/4728) · 场景 9 · F2P 3 · P2P 3 |
| A | [Zod v4 · Union 共享校验错误归并 (PR #6772)](../examples/tasks_v3_0/a30_oss_zod_union_shared_issue_coalesce) | TypeScript | 2026-11-22 | [colinhacks/zod#6772](https://github.com/colinhacks/zod/pull/6772) · 场景 13 · F2P 7 · P2P 6 |

Zod 上游修复只涉及一个生产文件。QUIC 的上游补丁还包含两处测试迁移，另外用只改生产代码的补丁确认了 3/3 个故障用例和 3/3 个回归用例均可通过。Hyper 已补入完整的 Git 引用，干净检出时可恢复冻结的基线提交。题目摘要和冻结快照保持不变。

## 7. 主榜轮换

B、C、A 仍各有 16 道主榜题。下表只列出本期移入归档的 12 道题。历史题目仍保留在完整题库。

| 归档原因 | 数量 | 题目 |
| --- | ---: | --- |
| 既有队列全部通过 | 7 | [go-chi/chi 空 ReadFrom 状态码保持（Go）](../examples/tasks_v2_2/a22_oss_chi_wrap_writer_readfrom_status)、[ws 重定向失败连接关闭状态机（JS）](../examples/tasks_v2_2/a22_oss_ws_redirect_error_close)、[订单履约 Saga HTTP 服务](../examples/tasks_v2_1/c21_order_fulfillment_saga_service)、[SaaS 订阅计费与续期服务](../examples/tasks_v2_1/c21_subscription_billing_service)、[Rust 原子多文件事务迁移工具](../examples/tasks_v2_2/c22_rs_transactional_file_patcher)、[多副本 WAL 消息代理与尾部修复工具](../examples/tasks_v2_3/c23_rs_replicated_wal_broker_cli)、[支付 Outbox 外部对账与防重扣守护进程](../examples/tasks_v2_3/c23_ts_payment_outbox_reconciler_daemon) |
| 旧版理解题判定方式已替换 | 3 | [WebSockets · 同步客户端中断关闭状态机](../examples/tasks_v2_1/a21_oss_websockets_sync_interrupt_close)、[klauspost/compress flate 写关闭错误粘滞（Go）](../examples/tasks_v2_2/a22_oss_compress_flate_closed_writer)、[klauspost/compress zstd 关闭排空在途块（Go）](../examples/tasks_v2_2/a22_oss_compress_zstd_close_pending) |
| 按批次轮换 | 2 | [实时协作文档离线同步机制](../examples/tasks_v2_1/b21_collab_doc_sync_engine)、[故障值班升级与告警抑制路由](../examples/tasks_v2_1/b21_incident_escalation_router) |

## 8. 复核入口

按 [README 中的命令](../README.md#reproduce-a-suite)可预览 17 项作答计划或执行参考验收。公开[逐题结果](../web/src/data/v3Results.json)包含配置、分项判定、观察数量、历史覆盖及统计结果。`P` 表示通过，`F` 表示失败，`I` 表示提交无效，`?` 表示无法判定。C 按功能、并发、恢复排列，A 按理解、修复排列。运行 `uv run pytest tests/test_v30_release_results.py` 可以独立复算各项计数、区间及配对比较。原答卷和运行日志保留在仓库之外。

- [完整快照](../examples/snapshots/v2027.03.0.public.json) SHA-256 `c96151120e4099ab1d5b191b2040f4e6e70ffa079d0fedce5f69724a20d9afec`
- [增量快照](../examples/snapshots/v2027.03.0_delta.public.json) SHA-256 `f82f7f6e62408eb87c402f8e8dd443f226e609ea2eaced265749afc2379e4cc9`
