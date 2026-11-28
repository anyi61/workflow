# V1-alpha 实施设计

此设计已获批准并实施。实际运行方式见 README.md。为让状态机与证据在同一事务中处理，原计划的 evidence.py 合并进 lifecycle.py；监督进程位于 processes.py，未单独拆 worker 模块。以下目录列出实际模块。

## 目录结构

```text
DESIGN.md
IMPLEMENTATION_PLAN.md
README.md
rules/
  base.md
  brain.md
  executor.md
  reviewer.md
  tips/
    README.md
templates/
  task-card.md
  task-card.example.json
scripts/
  demo.py
dispatcher/
  __init__.py
  __main__.py
  cli.py          # argparse；JSON 输出与稳定退出码
  db.py           # schema、事务、迁移与账本读取
  cards.py        # 草稿、格式校验、版本冻结
  context.py      # 只读四段上下文，CLI 与监督进程共用
  lifecycle.py    # 状态机、计数、检查点、裁决
  gitops.py       # 白名单路径、worktree、归档与版本绑定
  processes.py    # 固定执行配置、进程组、超时与清理
  integration.py # 串行合入与失败恢复
tests/
  helpers.py
  test_cards.py
  test_context.py
  test_lifecycle.py
  test_processes.py
  test_integration.py
  test_cli.py
```

运行入口：`python -m dispatcher`。测试入口：`python -m unittest discover -s tests -v`。

目标部署环境为 Linux，并支持 Windows；进程树终止分别使用 POSIX 进程组和 Windows kill-on-close Job Object。Windows 子进程挂起创建，加入 Job 后恢复，避免子进程抢先生成未受管后代。所有测试配置的路径、存在性和普通文件校验统一由 Python 调度层在启动执行器前执行，无需独立 Bash 脚本。

## 共享状态目录

默认 `~/.agent-hub/<project_id>/`，测试支持显式临时状态根目录。状态目录必须位于项目主工作树及所有任务工作树之外。

```text
state.db
archives/<task_id>/<run_id>/<archive_id>/
logs/<run_id>/
```

快照、事件和结构化证据以数据库为准；大型日志和残留文件放目录中，数据库保存相对路径和 SHA-256。归档失败则拒绝清理工作树。归档包括已跟踪文件差异、未跟踪文件和将被清理的忽略文件；不跟随指向工作树外部的符号链接。

## 数据库表设计

所有写入口使用 `BEGIN IMMEDIATE`、外键约束和有限的锁等待。初始化设置 WAL。时间保存为 UTC Unix 时间戳。每个项目独立数据库，实际表共 14 张；项目配置 JSON 包含目标、分支、白名单、执行配置、指纹清单和里程碑。下表为逻辑字段，实际短字段名以 dispatcher/db.py 为准。

| 表 | 关键字段 | 约束与用途 |
| :-- | :-- | :-- |
| `projects` | `project_id`、`config_json`、`created_at` | 注册规范化项目路径、固定执行配置和配置文件清单；不接收临时任意命令 |
| `milestones` | `milestone_id`、`description` | 项目里程碑；任务在卡内容中记录关联 |
| `requirements` | `requirement_id`、`text`、`approval_ref` | 人批准的需求及其来源 |
| `tasks` | `task_id`、`state`、`current_version`、`worktree_path`、`last_candidate_id`、三个计数及上限、`deadline_at`、`integration_id` | 跨版本保留预算；默认修复上限 2、审查上限 3、基础设施重试上限 2；总时限由项目明确配置 |
| `card_drafts` | `task_id`、`draft_json`、`updated_at` | 可变草稿，不覆盖已冻结版本 |
| `card_snapshots` | `task_id`、`version`、`content_json`、`content_sha256`、`base_commit`、`approval_ref`、`created_at` | 联合主键；触发器拒绝 UPDATE/DELETE；验收项内含稳定 ID 和需求映射 |
| `task_dependencies` | `task_id`、`depends_on_task_id` | 联合主键；拒绝自依赖、跨项目依赖及循环依赖；派活前依赖必须已完成 |
| `checkpoints` | `checkpoint_id`、`task_id`、`card_version`、`run_id`、`phase`、`content_json`、`created_at` | 派活与回收检查点，追加保存；检查点必须绑定相应阶段和版本 |
| `runs` | `run_id`、`task_id`、`card_version`、`active`、`cleanup`、`ready`、`executor_done`、`verify_requested`、`verify_key`、`token`、`pid`、`child_pid`、`started_at`、`deadline_at`、`revoked_at`、`reason` | 部分唯一索引限制每卡一条 active 记录；随机 token 只授权一次监督进程启动，永不按可复用 PID 随意杀进程；先吊销再强杀，清理未确认前禁止新派活 |
| `candidates` | `candidate_id`、`run_id`、`commit_sha`、`fingerprint_json`、`fingerprint_sha256`、`created_at` | 候选提交与精简环境指纹不可变绑定；验收后不自动更新指纹 |
| `evidence` | `evidence_id`、`task_id`、`run_id`、`candidate_id`、`kind`、`payload_json`、`payload_sha256`、`late`、`idempotency_key`、`created_at` | 检查与审查结果追加保存；幂等键防止重报累加；晚到结果只归档 |
| `events` | `event_id`、`task_id`、`run_id`、`category`、`is_failure`、`payload_json`、`created_at` | 状态变迁、失败分类、归档、超限与清理过程留痕 |
| `decisions` | `decision_id`、`task_id`、`option`、`reason`、`actor`、`changes_json`、`created_at` | 六类裁决及明确生效的预算/版本变动；不隐式放行 |
| `integrations` | `integration_id`、`task_id`、`candidate_id`、`target_before`、`target_after`、`phase`、`created_at` | 记录合入意图和 Git 结果；每项目仅一条进行中的合入；进程崩溃后先核对引用再恢复，禁止直接删除锁 |

SQLite 是调度层的一致性边界。模型只读权限和人工裁决身份必须由部署时的工具白名单、操作系统账号及独立人工 CLI 权限实现；同一账号能直接写数据库时，数据库无法提供对抗性权限隔离。

## 任务卡与 CLI

任务卡唯一格式为 JSON，Markdown 仅逐字段说明 JSON 示例，不作为另一种输入模板。`acceptance` 必须有 `main_path`、`boundaries`、`non_goals` 三个非空数组；每项必须包含 `id`、`text`、`requirement_ids`、`verification.method` 和非空的 `verification.details`。方法枚举为 `program`、`ai_review`、`human`；程序验证引用固定 `check_id`，不把任务卡字符串作为 shell 命令执行。

V1-alpha 仅硬校验结构、字段类型、枚举、非空内容与已注册编号，不使用模糊词黑名单。泛化或纯定性效果由主脑提出改写建议，经用户确认后填入 JSON；主观体验写明 human 检查动作。需求覆盖的语义判断仍需人审；删改既有已批准验收项必须记录人工批准，新版本不得重置计数。

核心命令：

- `init-project`：登记总目标、需求、里程碑、路径白名单和预设执行配置。
- `draft-card` / `freeze-card`：接收 JSON 草稿、校验、冻结版本和基准提交。
- `checkpoint`：写派活或回收检查点。
- `start-run`：校验依赖、版本、检查点、预算和清理状态；原子获取运行锁；归档复位；由监督进程运行预设执行器，负责超时强杀。
- `record-candidate`：仅接受当前活跃运行在干净工作树上的候选提交，冻结提交号和环境指纹。
- `record-verify`：先运行或读取受监督的固定程序检查结果，校验候选绑定后推进；不接受模型无证据自报通过。
- `record-review`：检查程序验证已通过、审查轮次、证据格式及候选绑定；记录阻断、待验证项和建议。
- `decide`：六个固定选项，记录原因和人工身份；恢复必须使用新 `run_id`。
- `integrate`：要求回收检查点完整，在串行锁内重新校验候选，执行 Git 合入并确认目标引用后再标记完成。
- `status` / `show-card` / `events`：只读恢复与追踪入口。
- `build-context`：只读连接拼出 rules、task_card、tips、previous_blockers 四段；支持指定当前卡版本的 run_id，过滤晚到结果、建议及待验证项，监督进程复用该入口。

执行器与检查器配置由部署者预置，CLI 只选择已注册标识，不提供 `--command` 或 shell 字符串入口。不在本次实现具体模型供应商 SDK 或 Orca 自动接线。

## 状态、计数和停止语义

正常路径为待执行、执行中、检查中、审查中、待集成、已完成。程序检查失败或有证据的审查阻断，吊销本轮运行后退回待执行；新运行先归档并复位工作树。原始阻断证据保留供修复轮次注入。

首次实现不占修复额度。第一次检查失败或审查打回记 1，允许第一轮修复；第二次记 2，允许第二轮修复；第三次记 3，进入待裁决。计数更新与状态变化在同一事务中完成，同一结果重复提交不重复扣减。审查次数按被准入的独立轮次累计，基础设施重试独立计数；开始下一轮将超上限时拒绝启动并进入待裁决。晚到结果不增加有效计数。

任务总截止时间跨运行和改卡保留；运行截止时间不得晚于任务截止时间。吊销操作、停止请求和清理确认分开留痕。监督进程维护超时，重启调度器首先恢复未完成的停止操作；不能证实旧进程已停止时保持阻塞，不能仅凭 PID 复用就杀其他进程。无心跳续租。

固定裁决的具体效果：追加修复额度只加 1；补充信息保留预算，确需增加时间或其他预算必须显式记录；拆卡保留原历史并登记子卡；修改标准生成审批后的新快照；放弃进入已取消并终止进程；其他必须显式描述处理，不自动恢复或通过。

## 合入边界

精简指纹保存有序的文件路径、存在性和文件内容哈希；指定测试配置缺失必须失败。工作区检查包括未跟踪文件。候选必须由当前任务基准派生；验收证据同时绑定运行、卡版本、提交号及指纹。

V1-alpha 采用快进合入：检查目标集成工作树干净、其 HEAD 仍与登记分支一致，候选包含当前目标提交后执行固定 `git merge --ff-only`。并行任务因目标前移而不能快进时，拒绝合入并记录冲突，后续重做候选和验收；不只改数据库状态冒充合入完成。自动 rebase/cherry-pick 及分层复验不在本次范围内。

## 自动化验证

四项必测机制均使用真实临时 Git 仓库、独立 worktree 和临时 SQLite：

1. 两个 CLI 进程竞争同一卡，只能有一个活跃运行；重复派活同样拒绝。
2. 达到熔断阈值进入待裁决，旧运行被吊销且进程树退出；晚到旧结果归档后状态不变。
3. 验收后分别修改工作区一个空格、修改测试配置后重新提交，合入都拒绝；后者同时验证指纹比对，不只依赖脏工作区检查。
4. 正常程序检查、审查、真实 Git 合入后任务已完成，目标分支包含候选；新进程打开数据库能恢复全部状态和证据。

必要边界覆盖：三栏缺失/空值/验证方式错误、不可变快照、新版本不重置预算、幂等结果、三个计数独立超限、任务总超时、缺测试配置、路径越界与符号链接、残留归档失败时不清理、合入互斥、合入中断恢复、无证据意见不阻断、复盘阈值提示。

测试使用标准库 unittest，运行命令见 README.md。四项机制及额外边界已有自动化测试；具体执行结果与平台范围以本次交付说明及 GitHub Actions 为准。
