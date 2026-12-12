# 四次上线，不清空客户的订单 · The live-upgrade trial

**结论：同一份软件在空库里能做对，不代表它能安全接手旧用户。** 两组配置都交付了
这一个项目，未观察到交付差距。试验真正区分出来的是工程故障，不是模型名次。

[事前规则](https://github.com/gulagala001/state-logic-bench-public/blob/a67aed91f0e89a89f629aaba1b90c5153e325d99/docs/continuity/preregistration.json) ·
[Method & limitations](method.md) · [Inputs](../../examples/continuity/litequeue/BRIEF.md) ·
[Observed results](observations.json) · [Replayable answers](../../examples/continuity/answers/litequeue/)

[另一个业务场景：两台设备同步通讯录](contacts.md) · [公开答卷跨机回放](https://github.com/gulagala001/state-logic-bench-public/actions/runs/48957045657)

## 看一张订单跨越四次上线

| 时间 | 工单 | 客户手里留下什么 |
|---|---|---|
| 接手 | 原版 LiteQueue 先营业 | 已完成、失败、待处理、在途订单和一台已满的终端 |
| [第一次上线](../../examples/continuity/litequeue/requests/1.md) | 没收到回执，再按一次打印不能出两单 | 重试凭据、还在打印的订单、丢失的回复 |
| [第二次上线](../../examples/continuity/litequeue/requests/2.md) | 接替旧员工后，迟到的员工不能替他完工 | 旧领取凭据、新归属、尚未完成的活 |
| [第三次上线](../../examples/continuity/litequeue/requests/3.md) | 完成打印和派送交接必须一起生效 | 派送单、历史领取凭据、进程中断后的数据 |
| [第四次上线](../../examples/continuity/litequeue/requests/4.md) | 清理旧单后，迟到的重试不能复印；解禁只对指定代生效 | 活跃订单继续可用，旧请求不能影响新一代 |

每次交付前只有当时已知的工单，保留上一轮代码、测试和笔记。每次交付后先部署，
再发下一张工单。主库从未重建。另起一个隔离容器，用同一版代码从空库重建相同业务，
观察差异。外部客户保管真实返回的凭据。原项目来自
[LiteQueue](https://github.com/litements/litequeue/tree/9c146e025fa0017e911968a7660109fd980657db)，
前两张工单改编自[真实改动](https://github.com/litements/litequeue/commit/44225b1143da12038243a0628c15f5c813481e34)，
后两张是新增业务情境。客户与订单均为合成数据。

## Why not just test the final build?

**Two independent storage designs passed. All nine authored faults failed at
their specified witness.** During release 2, a migration that deletes locked
jobs and one that discards old producer keys each passed both the isolated
clean-install checks and the rebuilt workload. The real installation exposed
both. Four of the nine faulty histories ended with a passing last release.
These are controlled faults, not observations of competitor failure rates.

| Deliberate change | Decisive observation |
|---|---|
| Delete in-flight work during migration | An acknowledged ID is no longer retrievable. |
| Forget old keys during migration | An existing receipt changes; retry can duplicate work. |
| Drop claim validation | An older worker can settle a replacement's job. |
| Accept a second settlement | Two operations both report ownership of the same transition. |
| Reject replay at capacity, then repair it | One release regresses. The eventual fix does not undo the outage. |
| Commit a caller's tentative work | A second client sees an uncommitted order. |
| Omit rollback of a failed handoff | The original claim changes even though the successor was rejected. |
| Forget a purged reservation | A replay can print an already deleted order. |
| Release by key alone | A previous generation can release a different reservation. |

## 事前锁定的盲测 · 2026-12-12

| 配置 | 严格交付 | 历史回放 | 实测作答用时 | 未缓存输入 / 缓存输入 / 输出 tokens |
|---|---|---|---:|---:|
| GPT-6.3 Astra · medium | 通过 | 一致 | 8 分 29 秒 | 109,379 / 925,696 / 14,498 |
| Step-5 Global · max | 通过 | 一致 | 13 分 33 秒 | 166,296 / 2,511,808 / 44,089 |

一个项目、每组一条作答历史，不是四道独立题。四次都按合同交付才算通过。
两组在覆盖范围内都未观察到回归。相同源码再次从原版运行，逐项判定和严重故障类别
均一致；每条完整历史的 18 次竞争都观测到调用重叠，31 次进程终止得到确认。
这些数描述故障施加情况，**不扩充样本量**。回放验证裁判，不验证模型下次仍会这样答。

用时为四次客户端墙钟时间之和，不含评分。缓存口径和客户端配置可能影响结果；
不是账单，不据此推断普遍速度或经济性。Codex CLI 0.177.1，本地独立目录作答，
禁用搜索和子代理，断网 Docker 判分。通过新会话记录核对提供方、型号及推理设置。
StepFun Global 的接口型号为 `step-5`；客户端使用通用模型元数据并发出提示，
不是服务端推理强度的独立证明。生成端不属于官方双容器隔离。这是公开研究样卷，
不进入 Active 48，公布后不能再次声称它是未见题。

**额外交叉检查，不计分：** 上游项目现有的 15 个共同契约用例原封不动运行在
上游版本、两套参考实现和两组第二版交付上，均通过。选择依据与差异见
[裁判审计](method.md)。这是外部来源的检查，不是外部团队接受或复现。

## Reproduce in a clean checkout

Requires Docker, Git, Python 3.12 and uv. No API credentials or models. Review
the code before running. The first command reconstructs only the published
source diffs; the second independently applies calibration faults. Pick fresh
output paths outside this checkout.

```sh
uv sync --frozen
docker pull python:3.12-slim
uv run --frozen python scripts/replay_continuity.py --docker-image python:3.12-slim --out ../slb-replay
uv run --frozen python scripts/check_continuity.py --docker-image python:3.12-slim --out ../slb-checks
uv run --frozen python scripts/verify_continuity.py --run ../slb-checks/drop_in_flight
```

The grader resolves the local image ID before starting. Expect both archived
chains to match, both references to pass twice, and a verified **FAIL** for
the lost-work injection. A different image is a portability check, not a
byte-identical installation. For the project images, use the build commands
in the [root README](../../README.md). A single trusted reference:

```sh
uv run --frozen slb continuity --reference ledger --docker-image python:3.12-slim --out ../slb-ledger
uv run --frozen slb continuity --submissions ../slb-ledger/releases --docker-image python:3.12-slim --out ../slb-ledger-again
uv run --frozen python scripts/verify_continuity.py --run ../slb-ledger --replay ../slb-ledger-again
```

To check the upstream overlap use the project image with pytest:

```sh
git clone https://github.com/litements/litequeue ../litequeue
uv run --frozen python scripts/continuity_upstream.py --repo ../litequeue --out ../slb-upstream --run astra=../slb-replay/astra --run step=../slb-replay/step
```

For new sequential trials, `slb continuity --contestant-cmd` takes trusted
adapter JSON argv, not participant code. The adapter runs in the currently
revealed project and receives `SLB_TICKET` and `SLB_USAGE_PATH`. The operator
must isolate the agent from the repo, other candidates, logs, production data
and future tickets. See [example adapter](../../examples/harnesses/continuity_codex.py).
A fresh trial on this public paper is only a demonstration.

Report an independent reproduction with the commit, platform/architecture,
runtime, Docker image ID and the smallest failing public action. Do not post
raw generations, private data or credentials. An agreement on one history
does not establish validity on other projects.
