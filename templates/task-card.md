# JSON 任务卡字段填写说明

任务卡唯一输入格式为 **JSON**。主脑按 [task-card.example.json](task-card.example.json) 输出 JSON 草稿，由 `draft-card --input` 接收，`dispatcher/cards.py` 在冻结时校验。本文件是逐字段说明，不是另一种可提交的 Markdown 模板。

| JSON 字段 | 类型与要求 | 填写说明 |
| :-- | :-- | :-- |
| `title` | 必填，非空字符串 | 本任务要交付的结果 |
| `task_type` | 必填，非空字符串 | 任务类型；用于匹配项目配置 `tips[task_type]` |
| `dependencies` | 可选，字符串数组，默认 `[]` | 已登记的前置任务编号，派活时须已完成 |
| `related_files` | 可选，示例采用路径字符串数组 | 执行器需要参考的相关文件；仅提供引用，不自动加载文件内容 |
| `acceptance` | 必填，对象 | 包含以下三个非空数组 |
| `acceptance.main_path` | 必填，非空条件数组 | 主路径结果，描述外部可观察输入输出 |
| `acceptance.boundaries` | 必填，非空条件数组 | 边界与底线，包括异常、安全和防回归条件 |
| `acceptance.non_goals` | 必填，非空条件数组 | 明确不做，约束本任务范围 |

三个数组中的每个对象使用相同字段：

| 条件对象字段 | 类型与要求 | 填写说明 |
| :-- | :-- | :-- |
| `id` | 必填，非空字符串；整张卡内唯一 | 稳定条件编号，如 `A1`；改卡时保留对应关系 |
| `text` | 必填，非空字符串 | 具体条件；主脑先将泛化效果改写为量化指标或可观察现象，经用户确认后填入 |
| `requirement_ids` | 必填，非空字符串数组 | 对应项目中已注册、已批准的需求编号 |
| `verification` | 必填，对象 | 指定验证方式与操作 |
| `verification.method` | 必填，`program` / `ai_review` / `human` | 仅使用这三个 JSON 枚举值 |
| `verification.details` | 必填，非空字符串 | 具体检查动作、场景与预期现象；不能只填 method 空壳 |
| `verification.check_id` | method 为 `program` 时必填 | 必须引用项目配置 `checks` 内的标识；不在任务卡中写任意执行命令 |

`ai_review` 说明审查哪些代码、对照哪些条件、应观察到什么；`human` 说明人在何种场景下执行什么操作并观察什么。确属主观体验的条件用 `human`。程序只校验结构和非空字段，定性描述是否足够具体由主脑与用户判断，不使用词语黑名单。

任务编号通过 `draft-card --task` 传入，工作树路径通过 `--worktree` 传入，基准提交通过 `freeze-card --base` 传入，审批记录通过 `--approval-ref` 传入；这些不是另一套任务卡字段。派活与回收检查点使用单独 `checkpoint` 命令及对应 JSON 示例，不嵌入任务卡。

冻结快照不能原地修改。改卡生成新版本，不清零计数；删改既有已批准验收条件须附人工批准记录。
