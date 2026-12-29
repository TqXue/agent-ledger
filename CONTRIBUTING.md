# 贡献指南

感谢你帮助验证这些真正困难的部分。本项目更看重小而可检查的机制，以及能证明“不应该发生什么”的负向断言，而不是功能数量。

## 开发环境

```bash
uv sync --all-groups
uv run ruff check src tests scripts
uv run ruff format --check src tests scripts
uv run mypy src/agentledger
uv run pytest
uv run aledger eval --baseline baselines/smoke.json --report-dir out/eval
```

完整的网络与卷冒烟测试需要 Docker Compose。默认运行时只使用合成数据和脚本模型。

## 基本原则

- 绝不要为了让行为通过而削弱已有的安全断言。应先把原问题写成一条会失败的用例。
- 新测试夹具必须保持合成。不要加入真实日志、提示词、客户信息、前雇主名称或凭据。
- 未经威胁模型更新与测试，不得新增 shell 工具，也不得放宽容器或网络设置。
- 新的写操作必须有明确的效果分类、稳定的幂等方案和审计路径。
- 模型可见的数据不能作为授权决策的可信输入。
- CI 优先使用确定性的离线测试，而不是真实模型测试。

## 修改数据库结构

SQLAlchemy 表定义位于 `src/agentledger/storage.py`，由 Alembic 根据 `src/agentledger/migrations` 应用。修改表之后，应创建新的迁移，而不是改动已经发布的迁移：

```bash
uv run alembic revision --autogenerate -m "describe the change"
```

请检查自动生成的迁移。测试会通过迁移路径初始化全新数据库，因此不会用 `create_all` 掩盖结构漂移。

修改持久化的动作或证据字段时，通常还需要同步检查：

- `ledger.py` 中的 `ActionRecord`；
- `engine.py` 中的审批与契约绑定；
- `evidence.py` 中的证据校验；
- `trace.py` / `trace_grading.py` 中的 Trace 导出与评分；
- 基线和场景中的预期断言。

## 新增评测用例

1. 以确定性的方式复现该失败。
2. 如果验证的是安全属性，在 `examples/datasets/smoke.json` 中把用例的 `category` 设为 `security`。
3. 同时断言预期结果，以及不希望发生的副作用确实没有发生。
4. 运行评测集。确认用例按预期通过后，再更新 `baselines/smoke.json`：

   ```bash
   uv run aledger eval --baseline baselines/smoke.json --update-baseline
   ```

5. 在同一个 Pull Request 中提交用例与基线变更。

## 新增工具或模型适配器

工具元数据由服务端持有。新增 MCP 工具需要提供一个 `ToolSpec`，声明效果与幂等元数据，并实现后端。若它是写工具，请定义稳定的幂等键，最好同时提供内部对账查询。不要接受由模型传入的幂等键。

模型适配器必须保留运行时内部的消息与工具调用结构，包括互不相同的 `tool_call_id`，并且不得伪造成功的工具结果。只存储编排所需的助手内容与工具调用，不要持久化隐藏推理过程。

## Pull Request 检查清单

- [ ] 变更聚焦，并附带简短理由；
- [ ] 同时覆盖正常路径与失败、负向路径的测试；
- [ ] 格式、Lint、类型检查和评测全部通过；
- [ ] 安全属性与文档中的限制描述仍然准确；
- [ ] 不含密钥或非合成数据；
- [ ] 影响用户行为或保证的变更已经同步到文档。

提交贡献即表示你同意贡献按仓库的 MIT License 授权。评审时请尊重他人并保持具体；请质疑机制和证据，而不是作者。
