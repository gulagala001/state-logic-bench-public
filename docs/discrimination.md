# SLB 能区分什么？ / What does SLB distinguish?

**跨期共同题能看出这批配置中的大差距。没有足够证据把当前前沿模型稳定排出先后。**
A large configuration gap on a historical intersection is not evidence of a stable ordering among frontier models.

## 不同的问题，要看不同的同卷结果

| 同一分母上的观察 | 有分差的题 | 两两比较 | 经 Holm 校正后 p < 0.05 |
|---|---:|---:|---:|
| 本期五组共同题 | 3 / 9 | 10 | 0 / 10 |
| 有上期记录的四组配置，跨期共同题 | 29 / 43 | 6 | 4 / 6 |

这里的「有分差」仅指同一道题有人通过、有人未通过。不是每一种分差都能用来排序。比如第一行，五题全部通过、一题全部未过。即便某个配置包揽剩余三题的独胜，双侧精确 McNemar 检验的 p 值也至少是 0.25。不能把每题的三个检查档或所有模型组合当成独立试题来扩大样本。

第二行有 34 道留用题、9 道新题，不含 GPT-6.3 Astra。两组 GPT-6.2 配置分别与 Step 和 1017 的四个差距为 27.9–44.2 个百分点；Astra 与 Sol、Step 与 1017 这两对的差异不足以排除偶然波动。去掉设计、交付或维护中的任意一轨，四个大差距的方向不变，但分别只有 1、4、3 对在对应子集的校正后仍低于 0.05。结果对试卷结构敏感。

每个比较集内部用原始精确 p 值做 Holm 逐步校正；没有跨多个探索性子集校正。题目不是随机抽取，题目间可能相关，模型、工具、算力和运行环境也不同。结果仅描述这几组配置，不证明两个模型等效，不是重复稳定性结论，也不用于选题、加难或退役。

## 自己核对，不需要模型或私有数据

从仓库根目录执行：

```sh
uv sync --frozen
uv run --frozen python scripts/audit_discrimination.py --release
uv run --frozen pytest tests/test_discrimination.py tests/test_v30_release_results.py
```

第一条分析命令从[逐题数据](../web/src/data/v3Results.json)与[冻结快照](../examples/snapshots/v2027.03.0.public.json)重新求交集，不读取报告中预先算好的 p 值。输出包括每对独胜题数、原始和校正后 p 值，以及分别移除一条赛道的结果。原始分数、缺项和运行条件见[发布报告](release_report_v2027.03.0.md)。

## 新试卷：区分「这次不同」和「反复不同」

候选题与主榜分开。先检查每一份程序有没有给用户不同的结果，再分别核实：

- **裁判是否稳定**：同一份程序重新判分，不能当成模型又作答了一次。
- **模型是否稳定**：不同轮次要全新作答。相同题目只投一票。若甲在两轮都独过而乙两轮都不过，记为持续分差；两者交替独过是反转，不是持续分差。
- **整卷是否可区分**：按每题跨轮通过次数做双侧精确符号检验，次数相同的题不进入符号检验。任一轮任一配置缺判的题从整组比较中排除。报告每轮总分与逐题翻转，不把未显著解释为等效。

下面以两组配置各两次为例。每个目录是一次完整的原始运行，或装有同配置独立任务子目录的目录。每组按命令中出现的顺序配对，各轮须保持配置指纹、试卷、判分版本及隔离条件一致。

```sh
uv run --frozen python scripts/audit_discrimination.py --repeated \
  --snapshot examples/snapshots/v3.1-candidate-r2.public.json \
  --run alpha=../bench-eval-vault/alpha1 --run beta=../bench-eval-vault/beta1 \
  --run alpha=../bench-eval-vault/alpha2 --run beta=../bench-eval-vault/beta2
```

校验器拒绝缓存复判、缺少原始作答日志或同题同环节重复日志。短日志可能碰巧完全相同，这时需要人工核查，不能靠修改日志绕过检查。不同日志不自动保证独立。公开的分项矩阵只能重算统计，不能代替原始运行证据。

## 外部复现 / Independent replication

Use a fresh clone, note the commit with `git rev-parse HEAD`, and run the [quick start and full-roster preview](../README.md#quick-start) plus the two checks above. Expected: one reference passes, 64 calls are scheduled, and the contrasts are 3/9 and 29/43. To test actual grading, build the grader image and run the [reference and negative controls](v31_candidates.md#复现不调用模型).

[Report a replication or discrepancy](https://github.com/gulagala001/state-logic-bench-public/issues/new) with the commit, platform, command, checks actually run, observed results and deviations. A reference check, an independent reanalysis and a fresh model run are different kinds of evidence. Do not post private tasks, prompts, raw sessions, local paths or credentials.
