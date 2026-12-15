# Codex Subagent MCP（Antigravity 插件）交接与使用手册

本压缩包为 **Antigravity + 本地 Codex CLI + Magpie** 深度定制的「小弟模式」多智能体插件源码包（已去敏、不含个人缓存与数据库，内置预构建前端 UI，开箱即用）。

---

## 一、核心特性一览

1. **右侧独立监控面板（零框架原生 ESM，已预构建）**：
   - 实时查看运行中/历史子代理、思考过程、命令执行与文件变更；
   - **6 套一键角色预设**：后端排错、前端改造、只读架构梳理、批量补单测、Git Diff 审查、**Grill Me 深度拷问**；
   - **可搜索分组模型选择器**：支持 `Magpie 路由组（auto/ 与 group/）` / GPT / Claude / 其他分组、最近使用置顶、Magpie 配额健康灯；
   - **行级 Diff 批注一键打回**：在文件变更列表展开单文件 Diff，悬停行点 `+` 跨文件批注，点「一键发回修复」直接原地续跑，不打扰主对话；
   - **换模型续跑 & 一键切异构模型**：保留完整上下文在 GPT ↔ Claude 之间切换。
2. **Grill Me 交互式需求拷问 + `worker_done` 结构化交付**：
   - 先只读核实本地代码/论文事实，逐轮抛 1 个关键决策分叉，对齐后一键切入实施；
   - 统一 **Short View 4 要素电报回执**（状态 / 1~3 句摘要 / 变更文件统计 / 下一步建议），不把长日志塞回主对话。
3. **自动「写 → 自检 → 异构审 → 修」闭环（`codex_write_review_loop`）**：
   - 支持可选 `verify_cmd` 本地编译/单测门禁（自动剥离宿主凭据环境变量，简单命令优先无 Shell 执行，失败先打回原写手省去高价 Review）；
   - 通过后自动派异构模型只读审查 `git diff`（GPT 写 ↔ Claude 审），采用 **Fail-Closed 门禁**（审查员未输出严格 `worker_done` 报告时状态置为 `review_incomplete`，绝不误判通过），存在 P0/P1 自动打回（最多 2 轮熔断）。
4. **Windows 与并发工程加固（v0.3.0）**：
   - SQLite `BEGIN IMMEDIATE` **原子工作区写锁**（拦截同目录、父子目录及 `add_dirs` 重叠写入，自动回收已死 PID 残留锁）；
   - Worktree 安全合并补齐 **`git-common-dir` 同仓校验**（拦截跨仓库误合并）；
   - Windows 进程树级联清理（`CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F`）、`stderr` 凭据脱敏、`NO_PROXY` 本地回环防代理劫持、Magpie 路由轨迹追踪（`/v1/magpie/route`）与上游故障中文诊断；
   - `install.ps1` 支持 `repo.next` 暂存校验后再切换并保留 `repo.prev` 失败自动回滚。

---

## 二、环境要求

- **操作系统**：Windows 10 / 11（PowerShell 5.1+）
- **Antigravity IDE**
- **本地 Codex CLI**：已安装官方 Codex Desktop / `@openai/codex`（建议 `codex-cli >= 0.177`）并完成登录或配置 `config.toml`
- **Python**：`>= 3.10`（已安装 `uv` 时速度更快，无 `uv` 会自动降级使用 `python -m venv`）
- **可选**：本地 [Magpie](https://usemagpie.ai) 网关（`http://127.0.0.1:3425`），用于多模型与多账号统一路由；**没有 Magpie 也能用**，见下方第 4 节说明。

---

## 三、Windows 一键安装（1 分钟）

1. 将本压缩包完整解压到任意目录（例如 `D:\temp\codex-subagent-handoff`）。
2. 在解压目录打开 **PowerShell**，执行：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```
   - 如需指定安装位置或自定义 `CODEX_HOME`（例如 Codex 数据放在 D 盘）：
     ```powershell
     powershell -ExecutionPolicy Bypass -File .\install.ps1 -InstallDir "D:\antigravity-plugins\codex-subagent" -CodexHome "D:\CodexData\home"
     ```
   - 如需顺带运行全量 45 条离线回归测试：
     ```powershell
     powershell -ExecutionPolicy Bypass -File .\install.ps1 -RunFullTests
     ```
3. 重启 **Antigravity**（或在 Plugins Manager 中确认启用 `codex-subagent`），在对话中输入「打开 Codex Subagents 面板」即可。

---

## 四、模型配置适配（有无 Magpie 的区别）

### 情况 A：你也在用本地 Magpie（推荐）
- 保持默认即可；插件会自动从本地 `http://127.0.0.1:3425/v1/models` 和 `/v1/magpie/quotas?kept=1` 同步实时模型与配额灯。
- **强烈建议**：在 Magpie 里为子代理建专用路由组（如 `group/subagent-gpt63`），只勾选兼容非交互 `codex exec` 的渠道（如官方 `codex/` 订阅或支持 `codex exec` 的中转），避免混入仅限交互客户端的渠道白白消耗重连次数。

### 情况 B：不用 Magpie（直接连官方 Codex 或自定义 OpenAI 兼容网关）
只需修改两处的默认模型名（例如把 `auto/gpt-6.3-astra` / `auto/claude-opus-5-5` 改成你本地 `codex` 支持的模型名，如 `gpt-5.4` 或留空跟随 CLI 默认）：
1. `%USERPROFILE%\.gemini\config\plugins\codex-subagent\rules\AGENTS.md` 中的模型路由表；
2. `<安装目录>\repo\ui\src\role-presets.mjs`（若修改了前端源码，需安装 Node.js 并执行 `node <安装目录>\repo\ui\build.cjs` 重新生成 `ui\dist\monitor.html`）。

---

## 五、二次开发与常用命令

- **重构建前端 UI**（需 Node.js >= 18，无需额外 npm 依赖）：
  ```powershell
  node <安装目录>\repo\ui\build.cjs
  node <安装目录>\repo\ui\src\check-build.mjs
  ```
- **修改后端 Python 代码后同步到 `.venv`**：
  将 `repo\*.py` 复制覆盖到 `.venv\Lib\site-packages\`，然后重启 Antigravity 或刷新 MCP 服务即可。
- **运行全量离线测试**（使用假 CLI，不消耗任何 API 额度）：
  ```powershell
  <安装目录>\.venv\Scripts\python.exe -B <安装目录>\repo\test_mcp.py
  ```

---

## 六、压缩包目录结构

```text
codex-subagent-handoff/
├── HANDOFF_GUIDE.md             # 本交接手册
├── install.ps1                  # Windows 一键安装脚本
├── plugin/                      # Antigravity 插件清单、规范与配置模板
│   ├── plugin.json
│   ├── mcp_config.template.json
│   ├── README.md
│   ├── assets/logo.svg
│   └── rules/AGENTS.md
└── repo/                        # 完整后端 + 前端源码 + 预构建 monitor.html
    ├── pyproject.toml
    ├── server.py / codex_runner.py / contracts.py / git_ops.py / state_store.py / mcp_app_bridge.py
    ├── test_mcp.py
    └── ui/
        ├── build.cjs
        ├── dist/monitor.html    # 预构建单文件面板 UI
        └── src/                 # 原生 ESM 源码
```
