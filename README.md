# agent-config

基于 Python 标准库、SQLite 和 Git worktree 的 V1-alpha 多智能体调度 CLI。程序管理任务冻结、运行互斥、验收绑定、预算和停止；执行器与审查模型通过外部配置接入。

## 运行与自检

需要 Python **3.12+**、Git。无需 Bash、pip、第三方 Python 包或外部数据库。在本仓库根目录运行：

```sh
python -m unittest discover -s tests -v
python scripts/demo.py
python -m dispatcher --help
```

演示在系统临时目录创建独立 Git 仓库、worktree 和账本，真实完成检查、示例审查与快进合入，并输出 `state=done`、提交号和账本路径。演示目录保留供查看，演示审查使用固定空问题列表；实际项目需提供独立模型的审查结果。

自动化测试覆盖四项机制：两个 CLI 进程抢同一卡只能成功一个；超限吊销、进程树终止与旧结果隔离；脏工作区、提交变更和独立指纹变更拒绝合入；完整状态流转、真实 Git 合入及新进程恢复。另覆盖三层任务卡校验、预算、裁决、归档、依赖、幂等、路径约束和合入恢复。GitHub Actions 在 Linux/Windows、Python 3.12/3.13 运行同一测试和演示。系统不允许创建符号链接时，相应测试明确跳过。

## 目录与角色

- [DESIGN.md](DESIGN.md)：体系设计与 alpha/beta 边界。
- [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md)：账本结构与实现约定。
- `dispatcher/`：CLI、事务账本、任务卡、状态机、Git、监督进程与串行合入。
- [rules/base.md](rules/base.md)、[rules/brain.md](rules/brain.md)、[rules/executor.md](rules/executor.md)、[rules/reviewer.md](rules/reviewer.md)：通用、主脑、执行器、独立审查员规则。
- [templates/task-card.md](templates/task-card.md)：JSON 字段填写说明；[task-card.example.json](templates/task-card.example.json) 是唯一任务卡格式示例。
- `dispatcher/gitops.py`：内置所有 `test_configs` 的安全路径与普通文件校验，启动执行器前自动执行；原独立初始化 shell 脚本已删除。

调度器源码仓库与被管理的业务仓库分开。默认账本为 `~/.agent-hub/<project_id>/state.db`，快照、候选、验收证据、失败事件和裁决存 SQLite；日志、四项上下文和工作树残留归档放在同一共享目录。共享目录不能位于业务工作树内。

## 接入一个项目

复制 [project.example.json](templates/project.example.json) 到工作树之外，填写绝对路径、明确的测试配置、固定执行器和检查命令。业务主工作树须检出集成分支，测试配置须已经提交。`allowed_roots` 指定任务工作树的父目录；任务目录必须在白名单下，不能与业务仓库、账本或其他任务树重叠。

项目配置只能由可信部署者注册一次。`argv` 是固定参数数组，首项必须是现存的绝对可执行文件；调度 CLI 只接收配置中的标识，不提供任意 `--command`、shell 字符串或命令插值。所有已配置检查都会执行，包括编译、格式或单测检查。执行器通过 `AGENT_RUN_ID`、`AGENT_TASK_ID`、`AGENT_CONTEXT_PATH` 获取分配上下文；它必须在工作树中提交候选改动后退出。

以下命令在本仓库根目录执行；示例 `<...>` 需替换。全局参数放在子命令之前。需要自定义账本位置时，在每条命令中追加全局 `--state-root /absolute/shared/root`。

```sh
python -m dispatcher --project demo init-project --config /absolute/project.json
python -m dispatcher --project demo draft-card --task T1 --worktree /absolute/worktrees/T1 --input templates/task-card.example.json
python -m dispatcher --project demo freeze-card --task T1 --base <full-base-commit>
python -m dispatcher --project demo checkpoint --task T1 --phase dispatch --input templates/dispatch-checkpoint.example.json
python -m dispatcher --project demo start-run --task T1 --executor implement
python -m dispatcher --project demo status --task T1
```

`start-run` 返回唯一 `run_id` 并启动独立监督进程，调用 CLI 退出不影响监督。先归档残留，再复位到上次候选提交；没有候选则复位到冻结基准。Python 调度层检查项目配置 `test_configs` 中的所有文件：路径必须在工作树内，不能经由软链或 junction，文件必须存在且为普通文件；复位目标缺少任一声明文件，或复位后校验失败，均在启动执行器前直接拒绝，绝不回退默认或生产配置。执行器成功退出、`executor_done=1` 后记录候选：

```sh
python -m dispatcher --project demo record-candidate --run <run_id>
python -m dispatcher --project demo record-verify --run <run_id> --key verify-1
```

`record-verify` 请求监督进程执行预置检查，不能通过传入 `passed=true` 自报通过。超过 30 秒返回 `pending=true`，检查继续受超时控制；用相同 key 重取结果，或读取 status。成功后进入审查中。

复制 [review.example.json](templates/review.example.json)，填入候选 ID、完整提交号、卡版本及独立审查员问题。输入不得包含执行器推理过程：

```sh
python -m dispatcher --project demo record-review --run <run_id> --key review-1 --input /absolute/review.json
python -m dispatcher --project demo checkpoint --task T1 --phase collect --run <run_id> --input templates/collect-checkpoint.example.json
python -m dispatcher --project demo integrate --task T1
python -m dispatcher --project demo events --task T1
python -m dispatcher --project demo show-card --task T1
```

每条审查意见必须有 `severity: high|medium|low` 和布尔 `blocks_acceptance`。阻断项另需 `scope: acceptance|regression|security|data`、`file`、正整数 `line`、`trigger`、`evidence`；证据字段缺失或范围不符只列 `pending_validation`，不打回。复查阻断项还需 `origin: original|introduced_by_fix|previously_missed`。风格问题列为非阻断意见。程序校验结构和范围，证据推理是否成立由只读审查员负责。

每次验收及合入都重查工作区（包括未跟踪文件）、完整提交号、卡版本和环境指纹。指纹覆盖有序的指定测试配置和锁文件字节，记录可选锁文件的缺失状态。合入采用 `git merge --ff-only`：目标分支前移导致不能快进时拒绝合入，需重新生成候选并验收。

Git 与 SQLite 无跨系统事务。合入先持久化独占意图，再修改 Git，最后登记完成。进程中断时保持合入锁；运行 `recover-integration` 根据实际目标提交恢复完成，或退回待裁决。目标偏离已登记的前后提交时保持锁供人工检查。不会仅修改账本冒充代码已合入。

## 构建执行器上下文

```sh
python -m dispatcher --project demo build-context --task T1
python -m dispatcher --project demo build-context --task T1 --run <run_id>
```

返回标准 JSON 包装，`result.sections` 是顺序固定的四段数组：

1. `rules`：调度器仓库内 `rules/base.md` 与 `rules/executor.md` 原文。
2. `task_card`：当前冻结 JSON 快照、版本、基准提交和哈希；`related_files` 是卡内引用，不额外读取业务文件。
3. `tips`：项目配置中与 `task_type` 匹配的提醒。
4. `previous_blockers`：首次实现为 `[]`；修复时保留上一轮有效审查阻断项的全部原字段与原文，程序检查失败则附原始检查结果。建议、证据不足的待验证项和晚到结果不注入。

省略 `--run` 时，优先选择当前活跃运行；没有活跃运行则预览下一轮。指定运行时仅查询其之前的有效反馈，且要求任务、当前卡版本匹配；历史首次实现不会混入之后产生的阻断。新的通过审查会停止传播已解决的旧阻断。

命令使用 SQLite 只读连接，不调用会更新超时状态的 `status`，不写事件、日志或工作树。监督进程复用同一入口生成 `AGENT_CONTEXT_PATH` 指向的 `context.json`，Orca 或外部脚本可直接使用相同四段结构。

## 任务卡、预算与裁决

任务卡 JSON 必须包含 `acceptance` 内非空的 `main_path`、`boundaries`、`non_goals` 三栏。每项必须有稳定 `id`、`text`、已注册 `requirement_ids`、`verification.method` 和非空 `verification.details`；方法为 `program|ai_review|human`，程序验证另引用固定 `check_id`。ai_review 和 human 在 details 写清具体检查动作与预期现象。程序只校验结构和非空字段，不使用模糊词黑名单。主脑先逐条识别泛化或纯定性效果，提出量化或现象化改写，经用户确认后填入 JSON 草稿；主观体验明确交给 human 验证。

冻结快照不可原地修改。改卡先 `draft-card` 再 `freeze-card`；删改已批准条件须 `--approval-ref`，计数与任务截止时间保留。每轮派活和收回结果必须使用当前版本检查点；上一轮派活检查点不能重用。

默认首次实现加最多两轮修复、最多三轮审查、首次基础设施执行加最多两次重试。一次程序失败或有证据的审查打回，合并记一次修复；第三次失败进入待裁决。审查和基础设施单独计数；相同 key 重报不重复计数，旧 run 的结果只归档。`total_timeout` 跨轮次和版本计算，不因重新派活延期。每完成五个任务或同类失败两次输出复盘提示。

进入待裁决或取消后立即吊销运行，监督进程终止整棵进程树，确认清理后才允许新运行。Linux 使用独立会话进程组；Windows 使用创建时挂起、分配后恢复的 kill-on-close Job Object，避免子进程抢先脱离清理。执行器是可信工具，此机制不充当恶意代码沙箱。监督进程异常死亡或清理无法确认时保持阻塞，不能凭可复用 PID 随意杀进程、手动清除运行记录来放行。

人工裁决示例：

```sh
python -m dispatcher --project demo decide --task T1 --option add-repair --actor <human-id> --reason "批准再修复一次"
python -m dispatcher --project demo decide --task T1 --option continue --actor <human-id> --reason "已补充信息" --changes /absolute/changes.json
python -m dispatcher --project demo cancel --task T1 --reason "终止任务"
python -m dispatcher --project demo recover-integration
```

六个选项：`add-repair` 只追加一次修复额度；`continue` 补信息后继续；`split` 关联已登记子卡并取消原卡；`revise` 在审批冻结新版本后继续；`abandon` 取消；`other` 只留痕，除非显式指定恢复。`changes.json` 可含 `extend_seconds`、`extra_reviews`、`extra_infra` 的正数增量，或 `children` 列表、`resume` 布尔值。计数永不清零；恢复后必须新派活，旧 run 永远无效。

CLI 成功写入或读取返回 UTF-8 JSON `{"ok":true,"result":...}`；拒绝操作返回退出码 2 和 `{"ok":false,"error":...}`。一次操作被记录成功不代表验收通过，必须检查 `passed`、`accepted`、`late`、`pending` 和任务状态。

## 部署权限与范围

主脑的工具白名单仅开放账本读取与所需调度接口，禁止通用 shell 和业务文件写入。`init-project`、`decide`、审批引用及配置由人或可信部署入口管理。`actor` 与 `approval_ref` 是审计字段，不是身份认证；同账号可写数据库或调用全部 CLI 时，无法实现对抗性权限隔离。规则文件本身不会改变 Orca 或操作系统权限。干活机不得存生产凭据。

本次不包含模型供应商 SDK、Orca 自动接线、心跳续租、MCP、独立顾问、自动复盘代理、完整四维环境指纹或 `patch-id` / `range-diff` 分层复验。
