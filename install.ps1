<#
.SYNOPSIS
    Codex Subagent MCP (Antigravity Plugin) Windows 一键安装脚本
.DESCRIPTION
    1. 将源码复制到目标安装目录（默认优先 D:\antigravity-plugins\codex-subagent，若无 D 盘则装到用户目录）
    2. 创建独立 Python 虚拟环境并安装 codex-subagent-mcp（优先使用 uv，无 uv 自动降级 python -m venv + pip）
    3. 自动安装插件清单与 AGENTS.md 规范到 %USERPROFILE%\.gemini\config\plugins\codex-subagent
    4. 生成适配本机路径的 mcp_config.json（支持自定义 CODEX_HOME）
    5. 运行冒烟校验（可选跳过全量离线测试）
.EXAMPLE
    .\install.ps1
    .\install.ps1 -InstallDir "D:\tools\codex-subagent" -CodexHome "D:\CodexData\home"
    .\install.ps1 -RunFullTests
#>
param(
    [string]$InstallDir = "",
    [string]$CodexHome = "",
    [switch]$RunFullTests
)

$ErrorActionPreference = "Stop"

$ScriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$SrcRepo = Join-Path $ScriptRoot "repo"
$SrcPlugin = Join-Path $ScriptRoot "plugin"

if (-not (Test-Path $SrcRepo) -or -not (Test-Path $SrcPlugin)) {
    throw "未找到 repo/ 或 plugin/ 目录，请先完整解压压缩包后再运行 install.ps1。"
}

if (-not $InstallDir) {
    if (Test-Path "D:\") {
        $InstallDir = "D:\antigravity-plugins\codex-subagent"
    } else {
        $InstallDir = Join-Path $env:USERPROFILE ".local\codex-subagent"
    }
}

if (-not $CodexHome) {
    if ($env:CODEX_HOME -and (Test-Path $env:CODEX_HOME)) {
        $CodexHome = $env:CODEX_HOME
    } else {
        $CodexHome = Join-Path $env:USERPROFILE ".codex"
    }
}

$TargetRepo = Join-Path $InstallDir "repo"
$TargetVenv = Join-Path $InstallDir ".venv"
$TargetState = Join-Path $InstallDir "state"
$PluginTarget = Join-Path $env:USERPROFILE ".gemini\config\plugins\codex-subagent"

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host " Codex Subagent MCP for Antigravity — 一键安装" -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "安装目录   : $InstallDir"
Write-Host "CODEX_HOME : $CodexHome"
Write-Host "插件目录   : $PluginTarget"
Write-Host ""

# 1. 复制源码到安装目录
New-Item -ItemType Directory -Force -Path $InstallDir, $TargetState | Out-Null
if (Test-Path $TargetRepo) {
    Remove-Item -Recurse -Force $TargetRepo
}
Copy-Item -Recurse -Force $SrcRepo $TargetRepo
Write-Host "[1/5] 已复制源码与预构建 UI 到 $TargetRepo" -ForegroundColor Green

# 2. 创建虚拟环境并安装依赖
$UvCmd = Get-Command uv -ErrorAction SilentlyContinue
if ($UvCmd) {
    Write-Host "[2/5] 检测到 uv，正在创建虚拟环境并安装依赖..." -ForegroundColor Yellow
    & $UvCmd.Source venv $TargetVenv --clear
    if ($LASTEXITCODE -ne 0) { throw "uv venv 失败" }
    & $UvCmd.Source pip install --python (Join-Path $TargetVenv "Scripts\python.exe") $TargetRepo
    if ($LASTEXITCODE -ne 0) { throw "uv pip install 失败" }
} else {
    $PyCmd = Get-Command python -ErrorAction SilentlyContinue
    if (-not $PyCmd) {
        throw "未检测到 uv 或 Python（需要 Python >= 3.10）。请先安装 Python 或 uv 后重试。"
    }
    Write-Host "[2/5] 使用系统 Python 创建虚拟环境并安装依赖..." -ForegroundColor Yellow
    & $PyCmd.Source -m venv $TargetVenv
    if ($LASTEXITCODE -ne 0) { throw "python -m venv 失败" }
    $VenvPy = Join-Path $TargetVenv "Scripts\python.exe"
    & $VenvPy -m pip install --upgrade pip
    & $VenvPy -m pip install $TargetRepo
    if ($LASTEXITCODE -ne 0) { throw "pip install 失败" }
}
Write-Host "[2/5] 虚拟环境与依赖安装完成" -ForegroundColor Green

# 3. 安装 Antigravity 插件目录
New-Item -ItemType Directory -Force -Path $PluginTarget | Out-Null
Copy-Item -Force (Join-Path $SrcPlugin "plugin.json") (Join-Path $PluginTarget "plugin.json")
Copy-Item -Force (Join-Path $SrcPlugin "README.md") (Join-Path $PluginTarget "README.md")
if (Test-Path (Join-Path $SrcPlugin "assets")) {
    Copy-Item -Recurse -Force (Join-Path $SrcPlugin "assets") $PluginTarget
}
if (Test-Path (Join-Path $SrcPlugin "rules")) {
    Copy-Item -Recurse -Force (Join-Path $SrcPlugin "rules") $PluginTarget
}
Write-Host "[3/5] 已写入插件清单与 AGENTS.md 到 $PluginTarget" -ForegroundColor Green

# 4. 生成适配本机路径的 mcp_config.json
$VenvExe = Join-Path $TargetVenv "Scripts\codex-subagent-mcp.exe"
$UiHtml = Join-Path $TargetRepo "ui\dist\monitor.html"
$ConfigObj = [ordered]@{
    mcpServers = [ordered]@{
        "codex-subagent" = [ordered]@{
            command = $VenvExe
            args = @()
            env = [ordered]@{
                CODEX_HOME = $CodexHome
                CODEX_SUBAGENT_STATE_DIR = $TargetState
                CODEX_SUBAGENT_UI_HTML = $UiHtml
                PYTHONUNBUFFERED = "1"
                PYTHONUTF8 = "1"
            }
        }
    }
}
$ConfigJson = $ConfigObj | ConvertTo-Json -Depth 6
[System.IO.File]::WriteAllText((Join-Path $PluginTarget "mcp_config.json"), $ConfigJson + "`n", [System.Text.UTF8Encoding]::new($false))
Write-Host "[4/5] 已生成本机 mcp_config.json" -ForegroundColor Green

# 5. 导入冒烟校验（可选全量离线测试）
$VenvPy = Join-Path $TargetVenv "Scripts\python.exe"
& $VenvPy -B -c "import server, codex_runner, contracts, git_ops, state_store; print('IMPORT_SMOKE_OK')"
if ($LASTEXITCODE -ne 0) { throw "Python 模块导入校验失败" }

if ($RunFullTests) {
    Write-Host "[5/5] 正在运行全量离线回归测试（test_mcp.py）..." -ForegroundColor Yellow
    & $VenvPy -B (Join-Path $TargetRepo "test_mcp.py")
    if ($LASTEXITCODE -ne 0) { throw "离线回归测试未通过" }
} else {
    Write-Host "[5/5] 模块导入冒烟校验通过（如需跑全量 45 条离线测试，可加 -RunFullTests 参数）" -ForegroundColor Green
}

Write-Host ""
Write-Host "安装完成！下一步：" -ForegroundColor Cyan
Write-Host "  1. 重启 Antigravity（或在 Plugins Manager 中启用 codex-subagent 插件）"
Write-Host "  2. 如未使用本地 Magpie，请按 HANDOFF_GUIDE.md 调整 AGENTS.md 与 role-presets.mjs 中的默认模型名"
Write-Host "  3. 在 Antigravity 中说「打开 Codex Subagents 监控面板」即可开始使用"
