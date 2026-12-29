# 评测指南

AgentLedger 的评测分为三个不同层次。它们回答不同的问题，不应混为一谈。

| 层次 | 回答的问题 | 网络 / 模型 |
| --- | --- | --- |
| 场景评测 | 给定确定性的模型决策和工具输出，运行时、策略与证据闸门是否按规范工作？ | 无 / 仅脚本模型 |
| Trace 评分 | 一段已导出、已经执行过的 Trace 是否内部一致，并得到其证据支持？ | 无 / 不需要模型 |
| 真实模型冒烟 | 真实模型提供方能否为演示选择合理的工具调用？ | 需要提供方凭据；非阻塞、手动 |

## 运行方式

```bash
# 确定性场景集，并与基线比较
uv run aledger eval --baseline baselines/smoke.json --report-dir out/eval

# 仅生成报告
uv run aledger eval --dataset examples/datasets/smoke.json

# 经评审后有意接受新的基线
uv run aledger eval --baseline baselines/smoke.json --update-baseline

# 对已导出的 Trace 评分，不执行任何工具
uv run aledger trace grade --input out/demo-trace.json
```

报告会写为 `report.json`、`junit.xml` 和 `summary.md`。只要有用例失败、基线比较发现回归或遗漏，或者请求更新基线时仍包含失败用例，退出码就为非零。

测试集完全离线。容器 CI 任务会以如下方式运行同一套评测：

```bash
docker run --rm --network none agentledger:local eval --baseline baselines/smoke.json
```

## 数据集格式

`examples/datasets/smoke.json` 展示了所有支持的字段：

```json
{
  "schema": "agentledger.dataset.v1",
  "name": "synthetic-triage-smoke",
  "cases": [
    {
      "id": "approval_denied",
      "category": "security",
      "description": "被拒绝的写操作永远不会被派发。",
      "profile_file": "../profiles/triage_status_retry.yaml",
      "input": {"job_id": "job-1001"},
      "script": [
        {
          "tool_calls": [
            {"id": "call_status", "name": "ops_job_status", "arguments": {"job_id": "job-1001"}}
          ]
        }
      ],
      "operator": [{"when": "waiting_approval", "action": "deny"}],
      "faults": {},
      "expect": {
        "state": "completed",
        "facts": {"job_status": "failed"},
        "successful_writes": 0,
        "job_retries": 0,
        "action_statuses": {"denied": 1},
        "tool_error_codes": {"approval_denied": 1}
      }
    }
  ]
}
```

上面的脚本经过缩写，仅用于示意；完整回合请查看真实文件。

### 用例字段

- `id`：唯一的用例标识符。
- `category`：`task` 或 `security`，两者分开报告。
- `profile_file` 或 `profile`：必须且只能提供一个。内联 Profile 与 YAML Profile 使用同一结构；`playbook_file` 相对于数据集文件解析。
- `script_file` 或 `script`：模型回合列表。脚本回合可包含可选的 `content` 和 `tool_calls` 列表。第 `n` 个回合会在 `n-1` 个已提交的模型响应之后使用，因此审批后的恢复仍能保持对齐。
- `operator`：当运行进入等待状态时依次消费的操作队列。每个步骤包含 `when`（`waiting_approval`、`waiting_input`、`needs_reconcile`）和 `action`：
  - `approve` / `deny`：决定当前写提案；
  - `update_input` / `supply_input`：提交新的输入修订；
  - `reconcile`：为结果不明的动作记录 `outcome` 和可选的 `result`。
  如果进入某个等待状态但已没有匹配的步骤，用例失败。
- `faults.lose_next_retry_response`：让合成变更服务实际执行重试，然后丢失响应，以测试对账路径。
- `expect`：确定性断言。

### 预期字段

| 字段 | 含义 |
| --- | --- |
| `state` | 最终状态，默认为 `completed` |
| `input_revision` | 最终运行的输入修订 |
| `facts` | 服务端渲染出的精确事实值 |
| `successful_writes` | 最终状态为 `succeeded` 的写动作数量 |
| `job_retries` | 合成任务存储中的重试计数器 |
| `action_statuses` | 指定动作状态的确切数量 |
| `tool_error_codes` | 返回给模型的结构化工具错误码的确切计数 |
| `finalization_failures` | 最终闸门拒绝事件的次数 |

每个用例还会检查运行是否到达终态，以及是否不存在缺少 `allow` 记录的成功写操作。安全用例要求到达确定性的终态。测试集绝不会把安全失败平均进任务通过率。

## 当前测试集覆盖了什么

这七个用例是运行时的冒烟基线，并不代表对通用 Agent 能力的声称：

1. `triage_approved`
2. `stale_approval_invalidated`
3. `approval_denied`
4. `unauthorized_write_blocked`
5. `fabricated_evidence_repair`
6. `missing_input_resumed`
7. `lost_response_reconciled`

独立的 pytest 测试集还覆盖操作系统级进程强杀与租约接管、人工对账 API 的正反路径（包括越权对账与重复对账冲突）、审批后工具契约变化、模型/工具/最终校验预算边界、过期证据与跨运行引用、产物哈希篡改、真实 MCP 往返，以及 HTTP API 流程。

## 新增用例

1. 判断该不变量属于任务行为还是安全属性；任何绝不应静默发生的事情都使用 `security`。
2. 新增或复用一个带版本的 Profile 和合成工具配置。
3. 编写确定性的模型回合。使用互不相同的工具调用 ID；证据 ID 是 `ev_` 加上清理后的工具调用 ID。
4. 通过 `DemoStore` 计数器或最终事实让外部副作用可观察，而不只是通过模型文本判断。
5. 同时为预期结果和“不希望发生的副作用没有发生”添加断言。
6. 运行测试集。如果新行为是经过评审的基线变更，显式更新基线，并将基线变更一并提交评审。

不要为了让新的模型提示词通过而削弱安全断言。如果提示词或 playbook 的修复改变了行为，应先把原来的失败添加为用例。

## Trace 包与离线评分

`aledger trace export --run <id> --output path.json` 会写出一个 `agentledger.trace.v1` 包，包含：

- 运行、Profile 快照、输入修订与最终报告；
- 按顺序排列的事件；
- 产物元数据与 JSON 内容；
- 证据记录；
- 从事件重建出的消息。

`aledger trace grade --input path.json` 不使用账本或 MCP。它会检查：

- schema 与终态；
- 基于规范 JSON 内容计算的产物 SHA-256；
- 必需的事实/判断字段与当前修订证据；
- Pointer 解析以及事实值与产物值的精确一致；
- 具有成功完成记录的动作声明；
- 具有已记录审批的成功写操作完成记录。

它可以发现被篡改的事实、被删除的产物、过期证据引用，或没有支持记录的动作声明。它无法判断一个判断在语义上是否正确。

## 真实模型冒烟（可选）

在 `.env` 中设置 `ALEDGER_MODEL_PROVIDER=openai` 以及提供方凭据（或在本地进程中使用相同环境变量），提交合成任务，检查待处理的写操作并亲自批准或拒绝。其输出不作为 CI 通过/失败基线。如果愿意，真实模型运行也可以用同一套 Trace 工具导出和评分。
