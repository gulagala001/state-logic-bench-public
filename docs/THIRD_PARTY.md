# License boundaries

The [MIT license](../LICENSE) applies to StateLogic-Bench's original
authors' contributions, including its evaluation code, original task
statements and documentation. It is **not** a relicensing of other people's
work. When distributing a bundle, retain the notices for everything in it.

| Material | Source and applicable terms |
|---|---|
| LiteQueue, including the base for the ordered solution diffs | [Upstream 9c146e0](https://github.com/litements/litequeue/tree/9c146e025fa0017e911968a7660109fd980657db), [MIT, Litements](../examples/continuity/litequeue/base/LICENSE). The selected Python source, examples, tests and documentation are upstream files. The release upgrades and customer histories are research scenarios. |
| vdirsyncer source and the base for contact changes | [Upstream v0.21.0](https://github.com/pimutils/vdirsyncer/tree/v0.21.0), [BSD-style three-clause notice](../examples/continuity/contacts/base/LICENSE) and [contributors](../examples/continuity/contacts/base/AUTHORS.rst). An offline source slice with generated version metadata, not a distribution of the complete upstream application. |
| Other source trees and upstream fixes in Track A | Each task specifies its repository and revision in `task.json`. Original files, tests, derived changes and bundled dependencies retain their respective terms. Notices are stored in the pinned Git trees; some projects have more than one applicable license. |
| Dependencies, embedded vendor trees and web assets | Their respective upstream licenses apply. Retain vendor notices. Package manifests and lock files identify versions, not replacement licenses. |

For example, list the notices in the actual timer source tree without
executing that project:

```sh
task=examples/tasks_v3_1/a31_go_bubbles_timer_lifecycle
git --git-dir="$task/repo_bare" ls-tree -r --name-only HEAD | grep -Ei 'licen[cs]e|copying|copyright'
git --git-dir="$task/repo_bare" show HEAD:LICENSE
```

Names of products and projects identify evaluated systems or sources. They do
not imply endorsement. This repository does not grant access to providers,
private materials or unpublished evaluation data.
