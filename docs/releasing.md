# 发布清单

本清单适用于首次公开仓库以及后续版本发布。公开源码、让 CI 与安全设置可见都是需要人工确认的决定。

当前公开仓库：https://github.com/TqXue/agent-ledger

## 创建公开仓库之前

1. 确认仓库所有者/名称（暂定名 `agent-ledger`）、可见性、许可证（默认 MIT）以及提交者身份。
2. 确认你拥有发布仓库中每一行代码、提示词、夹具和名称的权利，并且没有违反保密义务或发明归属约定。仓库中附带的数据是合成的，请保持这一点。
3. 在干净检出上验证：

   ```bash
   git status
   uv sync --frozen --all-groups
   uv run ruff check src tests scripts
   uv run ruff format --check src tests scripts
   uv run mypy src/agentledger
   uv run pytest
   uv run aledger eval --baseline baselines/smoke.json --report-dir out/eval
   ```

4. 检查没有被跟踪的 `.env`、SQLite 文件、含真实数据的 Trace 或凭据：

   ```bash
   git ls-files | grep -E '(^|/)(\.env|data/|out/)' || true
   git grep -nE 'sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|BEGIN (RSA |EC )?PRIVATE KEY'
   ```

   `.env.example` / Compose 中的开发用 MCP Token 有意不当作生产密钥。不要在公开演示中把它换成真实凭据。

## 创建并推送

开发环境中没有 `gh`；请安装它（Windows 上使用 `winget install GitHub.cli`），完成认证，或者用已有凭据配置 SSH/HTTPS 远端。

```bash
gh auth login
gh repo create <owner>/agent-ledger --public --source=. --remote=origin --push
```

或者在 GitHub 网页界面创建空仓库后执行：

```bash
git remote add origin git@github.com:<owner>/agent-ledger.git
git push -u origin main
```

等待 `CI` 工作流完成。它会运行 Lint、类型检查、测试、离线评测、断网评测容器，以及完整的 Compose API/MCP 冒烟测试。只要有任务失败，就不要打发布标签。

## 仓库设置

- 保护 `main`，要求合并前通过 CI 检查；
- 保持 Dependabot 告警启用（`.github/dependabot.yml` 请求每周检查）；
- 为公开仓库启用密钥扫描与推送保护；
- 启用私密漏洞报告，并指向 `SECURITY.md`；
- 检查 Actions 权限：提供的工作流只请求 `contents: read`；
- 确认默认分支是 `main`，且生成的 README 链接可以访问。

## 打标签并发布

CI 通过且仓库设置经过检查后：

```bash
git tag -a v0.1.0 -m "AgentLedger v0.1.0"
git push origin v0.1.0
gh release create v0.1.0 --title "AgentLedger v0.1.0" --notes-file CHANGELOG.md --verify-tag
```

首个版本有意发布源码与部署文件，而不是预构建镜像。后续版本可以加入签名的多架构镜像，或在保持所述保证不变的前提下增加可选存储适配器。

## 不得作出的声称

公开仓库展示的是合成数据下的机制。它不复现前雇主的生产指标，不包含其代码或数据，也不提供语义真值验证、多租户隔离或任意外部系统的 exactly-once 副作用。请让简历中的声称与仓库中的声称保持分离，并且都可验证。
