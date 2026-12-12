# 通讯录：一台手机刚写完，同步进程就没了

[事前锁定](https://github.com/gulagala001/state-logic-bench-public/blob/5b32a304703fe9c8f4e3c830ea50a2a92c65c07c/docs/continuity/contacts-preregistration.json) ·
[交接说明](../../examples/continuity/contacts/BRIEF.md) · [检查用户实际文件的裁判](../../src/slb/continuity/contacts/observer.py)

这是第二个独立项目，检验同样的方法能不能用于两端数据各自独立的应用。
原始同步引擎、状态存储和文件适配器来自
[vdirsyncer 0.21.0](https://github.com/pimutils/vdirsyncer/tree/ceee70d1a15bab19b9691beff86d23bf072ea7dc)。
[作者的同步算法说明](https://unterwaditzer.net/2016/sync-algorithm.html)讨论了保留共同版本后进行三方合并的可能性。
三张工单是基于这个真实工程问题设计的产品演进，不声称是上游发布历史。客户资料均为合成数据。

1. [保留不同字段的编辑](../../examples/continuity/contacts/requests/1.md)。旧版本只留下内容指纹，缺少可靠共同版本时不能猜。
2. [区分家庭和办公号码](../../examples/continuity/contacts/requests/2.md)。离线编辑已经发生。删除与修改冲突时不得擅自恢复联系人，其他人仍要能正常同步。
3. [修复半次提交](../../examples/continuity/contacts/requests/3.md)。第一台设备已经接受更新，但回复尚未送回时终止进程。另一台设备继续编辑。下一次同步既要保留后来的改动，又不能把真正的冲突吞掉。

**双方设备不归答题程序控制。** 原版文件存储和参赛引擎在两个独立、断网的容器中。
外部控制器传递公开接口调用，核对 vCard 文件，并从确认过的写入独立重建两本通讯录。
比较字段含义，不规定字段顺序、行尾、数据库结构或先写哪一端。没有用新库覆盖损坏的客户记录。
旧规则被正式替代的场景不算回归。

## 两个容易被遗漏的反例

- 升级时改用另一份空历史表。新装后从头重做可以通过，老用户升级后却无法合并本来不冲突的改动。
- 忘记第一次写入的合并结果。普通重启能够恢复，但用户在中断期间又改了一次号码，就会遇到不必要的冲突。

两种实现分别保存完整内容和字段摘要，分别先写 A 和先写 B；交换客户角色后依然都通过。
七个刻意注入的缺陷均在预先指定的公开行为上暴露。它们是裁判校准，不是七个独立项目或参赛模型的错误。
本样卷只覆盖简化 vCard、两个可写端和指定的失败时序，不代表完整 CardDAV 兼容性。

## 不调用模型，重现关键反例

在仓库根目录使用 Python 3.12、uv、Git 和 Docker。使用尚不存在的目录。

```sh
uv sync --frozen
docker pull python:3.12-slim
uv run --frozen python scripts/check_contacts.py --out ../contacts-checks --docker-image python:3.12-slim --jobs 2
uv run --frozen python scripts/verify_contacts.py --run ../contacts-checks/replace_ancestor_table
```

最后一条显示 `FAIL` 才是预期结果：核验的是故意丢掉旧同步历史的版本。单独试跑正确实现：

```sh
uv run --frozen slb continuity --case examples/continuity/contacts --reference digests --docker-image python:3.12-slim --out ../contacts-digests
```

[第三方许可和来源](../THIRD_PARTY.md)。复核时请附仓库提交、系统架构、镜像 ID、试卷指纹和最小公开反例，不要提交私有数据或运行日志。

## 试跑边界

首轮按发起人的收尾要求中止，没有补抽。GPT-6.3 Astra（medium）的三个版本全部通过，
离线回放判定一致。Step-5 Global（max）已交付的前两版通过，第三版生成期间由操作者
中断；项目结果为 **不可判定**，不是失败，也不是通过。上述结论不支持两组的排名或成本
对比。此处发布的是校准样卷和可复核故障，不把未完成的配对结果作为完整榜单。
