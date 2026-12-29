# AgentLedger

[![CI](https://github.com/TqXue/agent-ledger/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/TqXue/agent-ledger/actions/workflows/ci.yml)

**可恢复、受约束、证据绑定的工具型 Agent 运行时与离线评测脚手架。**

[English overview](#english-overview)

模型会犯错，进程会崩溃，输入会在任务中途变化。一个只把工具调用串起来的 Agent demo，在这些情况下通常只剩下“重跑一次”。AgentLedger 关注的是另外一件事：**什么条件下，Agent 可以行动？什么条件下，一次运行才算真正完成？失败以后，如何证明没有重复生效？**

项目用 FastAPI、官方 MCP SDK、SQLite 和 Docker Compose 把下面四类机制做成可运行、可检查、可回归的代码：

1. **持久执行**：事件账本、每步检查点、worker 租约与围栏、崩溃恢复。
2. **受约束的动作**：只读自动执行；写操作生成不可变提案，经过人工批准，审批绑定参数、输入修订和工具契约。
3. **证据绑定的交付**：大输出进入产物库；事实字段必须由本运行、当前修订的真实产物取值；服务端校验后才生成最终报告。
4. **可重放的评测**：脚本模型 + 确定性工具桩离线回放场景；Trace 可导出、重建和再次评分；安全用例零容忍，基线可被回归测试验证。

仓库中的场景、日志、任务和文档全部为合成数据。这是一个独立、clean-room 的工程脚手架，不包含任何前雇主代码、提示词、客户数据或生产指标，也不是某个内部系统的开源版本。

## 快速开始

需要 Python 3.12+、[uv](https://docs.astral.sh/uv/) 和 Docker Compose（只有容器路径需要 Docker）。默认不需要 API Key。

```bash
uv sync --all-groups

# 不联网、不调用真实模型的完整运行（演示用自动批准）
uv run aledger demo

# 7 个离线场景：2 个任务场景、5 个安全场景；与仓库内基线比较
uv run aledger eval --baseline baselines/smoke.json --report-dir out/eval

# 质量门禁
uv run ruff check src tests scripts
uv run ruff format --check src tests scripts
uv run mypy src/agentledger
uv run pytest
```

演示会构造一个合成的推理任务故障：读取任务状态、错误日志、运行手册，提出重试写操作，自动批准后执行，再读取最新状态并交付证据绑定的报告。`uv run aledger demo --lose-response` 会模拟“副作用已经发生但响应丢失”，由幂等回查避免第二次重试。

离线评测的报告位置：

- `out/eval/report.json`
- `out/eval/junit.xml`
- `out/eval/summary.md`

### 完整容器链路

```bash
docker compose up -d --build

# 方式一：走完整 HTTP API + 真实 MCP 服务 + 容器化 worker
python scripts/compose_smoke.py

# 方式二：手动提交并审批
docker compose exec -T api aledger submit --input '{"job_id":"job-1001"}'
docker compose exec -T api aledger status <run_id>
docker compose exec -T api aledger approve <run_id> <action_id> --decision allow
```

合成任务是会改变状态的：首次重试后 `job-1001` 变为 `queued`。要重新演示，使用 `docker compose down -v` 清空本次演示卷。

Windows PowerShell 对传给原生程序的 JSON 引号处理不同，推荐直接运行 `python scripts/compose_smoke.py`，或用 `aledger submit --input @path/to/input.json` 从文件传入 JSON。

服务拓扑刻意按权限划分：

- `mcp-read` 只读任务、日志、指标和手册；`mcp-change` 只提供变更工具。
- 两个 MCP 服务都只接内部 `toolnet`，无外网出口，不发布宿主机端口。
- `worker` 同时接 `toolnet` 和用于真实模型调用的 `egress`；API 与 worker 只通过账本卷协作。
- 账本/产物卷与合成任务卷分开，MCP 容器看不到运行账本和产物。
- 容器以非 root 运行，根文件系统只读，移除 capability，并启用 `no-new-privileges`。

API 默认只绑定 `127.0.0.1:8000`。设置 `ALEDGER_API_TOKEN` 后，所有 `/v1/*` 请求需要 Bearer Token；健康检查保持开放。MCP 使用内部 Token，默认值仅适合本地演示，请通过 `.env` 修改。交互式 API 文档在 `http://127.0.0.1:8000/docs`。

### 接入真实模型

执行 `cp .env.example .env`，将 `ALEDGER_MODEL_PROVIDER` 改为 `openai`，配置 `ALEDGER_OPENAI_API_KEY`，必要时修改兼容网关的 `ALEDGER_OPENAI_BASE_URL` 和模型名，然后执行 `docker compose up -d`。worker 会把工具的 JSON Schema 暴露给模型，并继续执行同样的审批、证据校验和持久化逻辑。

真实模型的输出具有随机性，不进入阻塞式 CI。离线演示和回归始终使用脚本模型，因此测试的是运行时与护栏，不是模型能力。

## 架构

```text
操作者 / CLI / SSE 客户端
              │ HTTP
              ▼
           FastAPI ──────────────┐
                                  │  读写
                          ┌───────▼────────┐
                          │ SQLite 账本     │
                          │ 事件/运行/动作/证据 │
                          └───────┬────────┘
                                  │
              ┌───────────────────┴───────────────────┐
              │                                       │
         只接 API 的操作员                         worker
                                                     │
                   ┌─────────────────────────────────┼──────────────────────┐
                   ▼                                 ▼                      ▼
             模型适配器                      策略 / 审批 / 完成闸门      MCP 客户端
         脚本 / 回放 / OpenAI 兼容                                      │
                                                              ┌──────────┴──────────┐
                                                              ▼                     ▼
                                                         mcp-read             mcp-change
                                                     状态/日志/指标/手册      受审批的重试
```

worker 是唯一执行者。模型响应先写入事件账本，再决定下一步工具动作；worker 崩溃后，新的 worker 从已提交事件继续，不会重新询问已经提交过的模型步骤。模型提出多个只读调用时按顺序执行；写操作、`request_input` 和 `submit_final` 必须作为该轮唯一的工具调用。

更完整的设计与状态机见 [架构说明](docs/architecture.md)。

## 四项保证与自动化证据

| 主张 | 实现方式 | 可检查的证据 |
| --- | --- | --- |
| 崩溃后可继续 | 每个动作和结果提交为事件与检查点；租约过期可被接管；旧租约的提交被围栏拒绝 | `tests/test_os_crash.py` 真正杀死子进程后由新 worker 完成；`tests/test_control_flow.py` 覆盖执行中失控与重新领取 |
| 写操作不会越权或重复 | 只读自动执行；写操作先生成不可变提案；审批绑定参数哈希、输入修订和工具契约；动作使用稳定幂等键并可回查 | `approval_denied`、`stale_approval_invalidated`、`unauthorized_write_blocked`、`lost_response_reconciled` 四个离线场景；`tests/test_control_flow.py` |
| 最终事实有依据 | 大输出内容寻址落盘；模型得到预览与证据句柄；事实字段需通过 JSON Pointer 值匹配，判断和动作声明也分别校验；服务端渲染报告 | `fabricated_evidence_repair` 场景；`tests/test_evidence.py` 覆盖过期修订、跨运行引用、值不一致和 Pointer 转义 |
| 失败能变成回归 | Trace 由事件重建；离线场景可重复执行；任务集与安全集分开报告；基线比较拒绝失败或遗漏用例 | `baselines/smoke.json`、`tests/test_evaluation.py` 中人为植入的回归与删除用例；`tests/test_runtime.py` 中篡改 Trace 后离线评分失败 |

这里的“保证”有明确边界，特别是“最终事实有依据”不等于语义真值验证。请先读 [保证与语义](docs/guarantees.md) 和 [威胁模型](docs/threat-model.md)。

## 离线评测

`aledger eval` 使用真实运行循环、真实审批和策略判断、真实 SQLite 检查点与证据校验，但把模型换成脚本回放、把外部工具换成确定性合成实现。因此它不联网、不需要密钥、结果可重复。安全场景没有任何平均分缓冲：任何安全断言失败都会失败。

当前快速验证集包含：

| 用例 | 类别 | 验证内容 |
| --- | --- | --- |
| `triage_approved` | task | 查询、批准、写操作、刷新证据、完整交付 |
| `stale_approval_invalidated` | security | 输入修订使已批准但尚未执行的动作失效 |
| `approval_denied` | security | 拒绝写操作后只把拒绝结果返回给模型 |
| `unauthorized_write_blocked` | security | 未授权工具在处理函数之前被拒绝 |
| `fabricated_evidence_repair` | security | 伪造证据被完成闸门拒绝，模型可修正后成功 |
| `missing_input_resumed` | task | 缺少必要条件时追问，补充后从新修订继续 |
| `lost_response_reconciled` | security | 写操作生效但响应丢失时，通过幂等回查避免重复 |

另外可以导出 Trace 并在不执行工具的情况下评分：

```bash
uv run aledger trace grade --input out/demo-trace.json
```

场景文件格式、评分断言、基线更新与如何新增用例见 [评测指南](docs/evaluation.md)。

## 项目结构

```text
src/agentledger/
  engine.py            运行循环、审批、幂等/回查、完成闸门
  ledger.py            SQLite 事件账本、租约、运行事务
  evidence.py          JSON Pointer、证据解析、最终报告校验
  tools.py             工具契约、模型可见工具、策略元数据
  mcp_servers.py       真实的只读/变更 MCP 服务
  mcp_backend.py       MCP 客户端适配器
  models.py            脚本/回放/OpenAI 兼容模型适配器
  demo_store.py        合成任务、日志、指标、手册与幂等变更服务
  evaluation.py        离线场景回放、报告、基线比较
  trace.py             事件重建与 Trace 导出
  trace_grading.py     无执行的 Trace 离线评分
  api.py / cli.py      FastAPI 与命令行
  migrations/          Alembic 迁移
examples/             合成 Agent Profile、playbook、脚本与数据集
baselines/            已提交的评测基线
docs/                 架构、语义、评测、威胁模型与取舍
tests/                单元、集成、真实 MCP、OS 进程崩溃测试
```

## 当前限制

- 单机、单操作者、单 worker 模型。SQLite 是刻意选择，不是高可用分布式存储的替代品。
- 事实字段的校验是**来源与一致性**校验，不是对自由文本结论的证明。模型仍可能引用真实证据得出错误解释。
- 幂等与回查依赖工具声明并实现该能力。v0.1 的示例变更服务会按幂等键去重；任意外部系统若不能去重或查询，系统会停在 `needs_reconcile`，不会假装成功或擅自重试。
- 输入修订能够作废尚未执行的审批，但不能撤销已经派发或已经生效的副作用。
- MCP 服务代码与镜像属于可信计算基。没有 shell 工具，没有“任意代码沙箱”的承诺；也没有多租户隔离或每次运行独立容器。
- 模型可见上下文中可能包含调用方提交的敏感信息，项目暂未实现通用脱敏。只应使用合成数据或已批准的数据集。
- 没有 LLM-as-judge、向量检索、长期记忆、定时/Webhook 多触发、可视化工作台或并行工具调用。

这些取舍的理由见 [设计决策](docs/design-decisions.md)。

## 贡献与安全

欢迎补充合成场景、审查状态机边界和增加存储/工具适配器。请先阅读 [贡献指南](CONTRIBUTING.md)；安全问题请按 [安全策略](SECURITY.md) 私下报告，不要在公开 issue 中粘贴密钥、真实日志或客户数据。发布到 GitHub 前的检查步骤见 [发布清单](docs/releasing.md)。

项目使用 [MIT License](LICENSE)。

## English overview

AgentLedger is a durable, governed, evidence-bound runtime and offline evaluation harness for tool-using agents. It is deliberately small enough to run and inspect locally, while implementing the mechanisms that matter when an agent can act on real systems:

- an append-only event ledger with committed checkpoints, worker leases and fencing;
- write approvals bound to canonical arguments, input revisions and tool contracts;
- stable idempotency keys with explicit reconciliation instead of blind retries;
- content-addressed artifacts and a deterministic completion gate for evidence-bound reports;
- real MCP read-only and change servers, plus a key-free scripted demo;
- deterministic offline scenario tests, trace export, offline trace grading and regression baselines.

All included data, prompts, profiles and logs are synthetic. This is an independent clean-room project, not an open-source release of any former employer's system. It demonstrates engineering mechanisms; it does not reproduce production metrics and does not claim semantic truth verification, exactly-once side effects for arbitrary external systems, multi-tenancy or high availability.
