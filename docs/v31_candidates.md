# v3.1 候选题：会做，还是能交付？

[12 道候选题](../examples/tasks_v3_1/)使用[独立快照](../examples/snapshots/v3.1-candidate-r2.public.json)，不改变正式榜。每种语言各有三道题。一次完整试跑需要 **16 份作答、24 份判分报告**：B 每题一份，C 每题同一份代码判三档，A 每题独立作答两次。

| 语言 | B：从零设计 | C：补全原型 | A：先理解，再独立修复 |
|---|---|---|---|
| Python | 代理交接后，谁还有权签收回复？ | 撤销一次跨文件重构，保留后来的编辑 | FastAPI 依赖清理中断 |
| TypeScript | 画板重组后，只撤销自己的那次拖动 | 离线书签同步，兼顾回收站与相互移动 | TanStack Query 取消后仍收到更新 |
| Go | 不同版本并行构建，取消一方不误伤另一方 | 日志轮转、旧文件续写和断点续读 | Bubbles 倒计时加速 |
| Rust | 切歌、预加载和迟到回调相撞 | 多设备改重复日程，重启后仍能识别冲突 | Ratatui 跨帧残影 |

每道 B、C 题附有选题依据（`sources.md`）和两种参考实现。A 的上游来源、基准版本、修复和回归检查见各题的 `task.json`。盲测请用 `slb export` 或 `slb run`，不要把题库目录交给答题者。

## 倒计时裁判勘误（候选 R2，非正式榜）

[A2 工单](../examples/tasks_v3_1/a31_go_bubbles_timer_lifecycle/a2_prompt.md)要求到期后不能重启。冻结库的 `Start` 注释也只承诺没有效果，原库没有要求调用方观察特定返回值的测试。返回值可以被程序观察，但它不是这份工单承诺的用户效果。[A1](../examples/tasks_v3_1/a31_go_bubbles_timer_lifecycle/a1_scenarios.json)明确问了命令本身，A2 独立导出看不到这条要求。不能把 A1 的契约借给 A2。

原 `TestExpiredStart` 把返回非空命令一律判错，反而会漏掉直接修改剩余时间后返回空值的错误。R2 经由公开的命令、消息和 `Update` 检查倒计时、调度、报警及相邻计时器。[判例](../tests/test_v31_a_go_bubbles_timer_lifecycle.py)包含两种无害命令、四种有害行为和上游补丁；原库仍须失败。修复并不宣布其他题已经消除误判。

[原快照](../examples/snapshots/v3.1-candidate.public.json)与[原始题包](https://github.com/gulagala001/state-logic-bench-public/tree/d683b074cd8f7934ed173e62d32001048cad60d5/examples/tasks_v3_1)保留，旧报告不覆盖、不与 R2 混排。复判旧提交不是新的盲测。

## 首轮试答：没有拉开差距

2026-12-12，早期 C 轨试卷 `v3.1-c-pilot`，每题每配置只答一次。每份代码分别检查基本功能、并发和重启恢复，三项全过才算一道题通过。

| 配置 | 工作区 | 书签 | 日志 | 日历 | 联合通过 | 95% Wilson 区间 |
|---|---|---|---|---|---|---|
| GPT-6.2 Astra · xhigh | 通过 | 通过 | 通过 | 通过 | 4/4 | 51%–100% |
| GPT-6.2 Sol · xhigh | 通过 | 通过 | 通过 | 通过 | 4/4 | 51%–100% |

24 份判分报告对应 8 份答卷，不能当成 24 次独立答题。四道题都没有出现分差（配对 McNemar 双侧 p=1），因此无法估计题目与其余题总分的相关性。两组配置来自同一家族，区间只反映题量有限，不代表反复答题的稳定性。**目前没有证据表明新版解决了区分度问题，不建议据此换榜。**

试答使用 Codex CLI 0.177.1、本机生成答案、Docker 判分，标记为 `local_host_runner`、`official_eligible: false`。原试卷摘要为 `c76819ee9e94f7ec7e7e74a5069fb59907b37cadda2e9323c7bd656b0105e934`。之后日志题修复了零等待查询漏读，日历题明确了旧版本编辑的接受条件并修订原型。两题的四份原答卷按当时修订版三档复判仍全过；这不是重新盲答。其余两题内容摘要未变。A、B 尚无本轮模型成绩。

## 复现，不调用模型

从仓库根目录按 [Quick Start](../README.md#quick-start) 安装工具链。以下命令使用本机 Docker；单独验证参考答案不代表参赛端也已隔离。

```sh
uv sync --frozen
docker build -f docker/Dockerfile.multilang -t slb-multilang:2027 .
uv run --frozen pytest tests/test_v31_candidate.py
task=examples/tasks_v3_1/c31_py_workspace_change_review
for profile in functional concurrent crash_recovery; do
  uv run --frozen slb grade --task "$task" --track C --profile "$profile" \
    --candidate "$task/reference_a" --sandbox docker
done
```

完整验证覆盖参考解、反例、导出边界、快照与调度。最后一组命令逐题核查 A 的原仓、复现和修复结果。

```sh
SLB_REQUIRE_DOCKER_E2E=1 uv run --frozen pytest tests/test_v31_*.py tests/test_discrimination.py
for task in examples/tasks_v3_1/a31_*; do
  uv run --frozen slb verify-a-gt --task "$task" --sandbox docker --docker-image slb-multilang:2027
done
```

要预览整套调度，在 [README](../README.md) 的 `slb run --dry-run` 示例中将题库改为 `examples/tasks_v3_1`、快照改为 `examples/snapshots/v3.1-candidate-r2.public.json`，使用新的输出目录。保留两个联合计分开关。

## 结果的适用范围

工作区题的功能判据现为修订 2。原判会放过只应用首组、只应用末组和拒绝合法多选的实现。[回归测试](../tests/test_v31_c_py_workspace_change_review.py)现在检查首次成功、重试与撤销后的磁盘、快照和评审状态。上表不是这版判据的成绩。题包摘要未变不等于判据相同。

旧版 v3 的[离线复判](../scripts/regrade_v3_delta.py)不属于候选数据。修订 3 两次各 45 项仅 Go 租约题不一致，串行对照 10/10 通过，原因未定，未覆盖原判。历史 135 份报告重建与发布数据一致。

Go 租约题现记录实际心跳间隔。对照实验在未注入故障时延迟心跳，复现了同一场景的误判。新判据在无法排除环境影响时给出不可判定，不直接计通过。五份原答卷各串行复判两次，十次均通过；旧日志缺少间隔，不能据此追认原判的具体原因。

## 比较两组不同配置的完整作答

同一配置多轮作答请用[重复验证流程](discrimination.md)，不要把不同轮次当作不同模型。

只比较同一试卷、判据、超时与隔离环境下两组不同配置的独立作答。相同配置指纹会被拒绝；本工具不估计同一配置的重复稳定性。下列路径分别指向含 `summary.json` 和 `reports/` 的跑次目录。

```sh
uv run --frozen python scripts/audit_discrimination.py \
  --snapshot examples/snapshots/v3.1-candidate-r2.public.json \
  --run first=../bench-eval-vault/first --run second=../bench-eval-vault/second
```

`different` 列出有分差的题；`?` 表示缺失或不可判定，整题不进入共同分母；`I` 表示无效提交，计为未通过。
