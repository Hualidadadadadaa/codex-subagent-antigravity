# Codex Subagents（本地 D 盘定制版）使用与二次开发文档

本目录（`D:\antigravity-plugins\codex-subagent\`）承载 `codex-subagent` Antigravity 插件的全部运行时、源码、前端构建工具与会话持久化数据；C 盘仅在 `%USERPROFILE%\.gemini\config\plugins\codex-subagent\` 保留轻量的插件清单、规则与 MCP 入口配置。

---

## 一、目录布局

```text
D:\antigravity-plugins\codex-subagent\
├── repo\                         # 插件完整源码（后端 Python + 前端 ESM UI）
│   ├── server.py                 # MCP 工具调度（工作区同步、并发写防呆、429 熔断换模型、write_review_loop 状态机）
│   ├── contracts.py              # worker_done（含两层降级解析与 needs_decision 决策门）与 grill_me 契约
│   ├── git_ops.py                # 脏工作区检测、--no-commit --no-ff 冲突预检合并、孤儿 Worktree 清理
│   ├── codex_runner.py           # Codex CLI 调用、Magpie 实时模型与配额健康度聚合、故障切换选型
│   ├── state_store.py            # SQLite WAL 持久化 + 超过 50 条历史任务的自动日志瘦身
│   ├── mcp_app_bridge.py         # Antigravity MCP App 协议桥接与 UI HTML 热加载
│   ├── rules\AGENTS.md           # 调度与异构「写-审-修」规范（镜像）
│   └── ui\
│       ├── build.cjs             # 单文件前端构建脚本
│       ├── dist\monitor.html     # 预构建单文件监视器（已配置热加载）
│       └── src\
│           ├── model-picker.mjs  # 可搜索、按渠道分组、最近使用置顶的模型选择器
│           ├── role-presets.mjs  # 5 类角色预设模板 + 异构模型配对工具
│           ├── spawn-dialog.mjs  # 新建子代理弹窗（角色预设栏、防误覆盖、按项目记忆参数）
│           ├── resume-panel.mjs  # 底部续跑栏（分组模型选择器 + 一键「切异构」按钮）
│           ├── monitor.mjs       # 面板主状态流与快照同步
│           ├── monitor.html      # HTML 模板
│           └── monitor.css       # 面板与组件样式
├── .venv\                        # Python 3.12.16 独立虚拟环境
├── python\                       # uv 管理的独立 Python 运行时
├── tools\
│   ├── uv\                       # uv / uvx 独立二进制
│   └── node\                     # Node.js v22 LTS 便携版（供 ui/build.cjs 构建使用）
├── state\                        # SQLite 持久化目录（registry.db）
├── uv-cache\                     # uv 下载缓存
├── npm-cache\                    # npm 构建缓存
└── PLUGIN_GUIDE.md               # 本文档
```

Antigravity 插件注册清单位置：`%USERPROFILE%\.gemini\config\plugins\codex-subagent\`
- `plugin.json`：插件元数据与推荐提示词
- `mcp_config.json`：指向 D 盘虚拟环境可执行文件、D 盘状态目录、D 盘 `CODEX_HOME` 与热加载 HTML 路径
- `rules\AGENTS.md`：启用插件时自动生效的自动化调度与异构「写-审-修」审查规范

---

## 二、已增强的核心特性

1. **66+ Magpie 模型秒开 + 实时合并**
   - `codex_open_monitor` 首次返回即携带完整模型目录（无需等待 6 秒轮询）；
   - `codex_runner.py` 在读取 `%CODEX_HOME%\magpie-models.json` 的基础上，自动合并本地 Magpie 网关（`http://127.0.0.1:3425/v1/models`）实时在线模型。
2. **可搜索、分组、记忆的模型选择器（`model-picker.mjs`）**
   - 自动按 **最近使用（前 3） / Magpie 路由组 / GPT 系列 / Claude 系列 / Gemini 及其他** 分组；
   - 支持关键词实时过滤、`↑ / ↓` 选择、`Enter` 确认、`Esc` 收起，并高亮当前会话正在使用的模型。
3. **6 类一键角色预设与交付契约（`role-presets.mjs` & `spawn-dialog.mjs`）**
   - 顶部一键切换「Grill Me 需求拷问」「后端 / 算法排错」「前端 / 交互改造」「只读架构梳理」「批量补单测」「Git Diff 审查」；
   - 自动联动模型、思考强度、沙箱权限与交付契约（`普通文本` / `worker_done` / `grill_me`），内置防误覆盖保护；
   - 项目目录默认同步当前聊天窗口（支持 MCP `roots/list` + `workspace.json` + 一键恢复），按项目目录自动记忆参数。
4. **Orca 风格 `worker_done` 交付卡片 + Gemini 风格 `Grill Me` 交互拷问（`contracts.py` & `detail-view.mjs`）**
   - `contract="worker_done"`：自动注入严格 JSON Schema，返回机器可读的 `handoff_card`（精准统计 `P0/P1/P2` 与 `needs_rework`），并对主对话裁减冗长日志，侧边栏渲染为带可点文件、测试结果和「一键注入 P0/P1 定点修复」按钮的卡片；
   - `contract="grill_me"`：先只读查代码核实事实，再逐轮抛出 1 个带权衡与 `(推荐)` 标记的决策选项卡片，点击选项直接回填续跑，方案对齐（`phase="aligned"`）后可一键切 `workspace-write + worker_done` 开始实施。
4. **一键切换异构模型（`resume-panel.mjs`）**
   - 底部续跑栏提供 **「切异构」** 快捷按钮：当前为 GPT/其他系列一键切 `auto/claude-opus-5-5`，当前为 Claude 系列一键切 `auto/gpt-6.3-astra`，配合 `AGENTS.md` 跨家族「写-审-修」闭环。
5. **自动化调度与审查规范（`rules/AGENTS.md`）**
   - 插件启用后自动生效，约束主控 Antigravity 的权限最小化、Magpie 模型路由、异构模型自动审查（P0/P1 打回，最多 2 轮熔断）和断点恢复策略。

---

## 三、二次开发与热加载验证

### 1. 修改前端 UI（改完重开面板秒生效，无需重启 MCP）

修改 `D:\antigravity-plugins\codex-subagent\repo\ui\src\` 下任意文件后，在 PowerShell 执行构建与校验：

```powershell
$nodeDir = (Get-ChildItem 'D:\antigravity-plugins\codex-subagent\tools\node' -Directory -Filter 'node-*' | Select-Object -First 1).FullName
& "$nodeDir\node.exe" D:\antigravity-plugins\codex-subagent\repo\ui\build.cjs
& "$nodeDir\node.exe" D:\antigravity-plugins\codex-subagent\repo\ui\src\check-build.mjs
```

由于 `mcp_config.json` 已配置 `CODEX_SUBAGENT_UI_HTML=D:\antigravity-plugins\codex-subagent\repo\ui\dist\monitor.html`，**关闭再重新打开右侧 Codex Subagents 面板**即可立刻看到新界面。

### 2. 修改后端 Python 并运行离线回归测试

离线回归测试使用假 CLI 替身，不消耗任何模型额度：

```powershell
D:\antigravity-plugins\codex-subagent\.venv\Scripts\python.exe -B D:\antigravity-plugins\codex-subagent\repo\test_mcp.py
```

同步修改后的后端代码到虚拟环境（避免 Windows 运行时锁定 `.exe`）：

```powershell
Copy-Item D:\antigravity-plugins\codex-subagent\repo\server.py D:\antigravity-plugins\codex-subagent\.venv\Lib\site-packages\server.py -Force
Copy-Item D:\antigravity-plugins\codex-subagent\repo\codex_runner.py D:\antigravity-plugins\codex-subagent\.venv\Lib\site-packages\codex_runner.py -Force
```

然后在 Antigravity 设置中刷新 `codex-subagent` MCP 服务即可生效。
