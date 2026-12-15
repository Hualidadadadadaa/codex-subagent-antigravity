<#
.SYNOPSIS
    Codex Subagent MCP (Antigravity Plugin) Windows 一键安装/升级脚本（支持分阶段校验与失败自动回滚）
.DESCRIPTION
    1. 将源码暂存到 repo.next，保留现有 repo 不破坏
    2. 创建/更新独立 Python 虚拟环境并从 repo.next 安装依赖（优先 uv，无 uv 自动降级 python -m venv + pip）
    3. 先跑通模块导入冒烟校验（可选全量 48 条离线测试），校验通过后再原子切换 repo <-> repo.prev
    4. 若安装或校验失败，自动恢复旧版并清理 repo.next
    5. 写入 Antigravity 插件清单、AGENTS.md 与适配本机路径的 mcp_config.json
.EXAMPLE
    .\install.ps1
    .\install.ps1 -InstallDir "D:\antigravity-plugins\codex-subagent" -CodexHome "D:\CodexData\home"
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
$StageRepo = Join-Path $InstallDir "repo.next"
$PrevRepo = Join-Path $InstallDir "repo.prev"
$TargetVenv = Join-Path $InstallDir ".venv"
$TargetState = Join-Path $InstallDir "state"
$PluginTarget = Join-Path $env:USERPROFILE ".gemini\config\plugins\codex-subagent"

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host " Codex Subagent MCP for Antigravity — 安全安装 v0.3.0" -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "安装目录   : $InstallDir"
Write-Host "CODEX_HOME : $CodexHome"
Write-Host "插件目录   : $PluginTarget"
Write-Host ""

New-Item -ItemType Directory -Force -Path $InstallDir, $TargetState | Out-Null

# 1. 暂存新源码到 repo.next（不先删旧版，支持失败自动回滚）
if (Test-Path $StageRepo) {
    Remove-Item -Recurse -Force $StageRepo
}
Copy-Item -Recurse -Force $SrcRepo $StageRepo
Write-Host "[1/5] 已暂存源码与预构建 UI 到 $StageRepo" -ForegroundColor Green

$Swapped = $false
try {
    # 2. 创建/更新虚拟环境并安装依赖（从 repo.next 安装）
    $VenvPy = Join-Path $TargetVenv "Scripts\python.exe"
    $UvCmd = Get-Command uv -ErrorAction SilentlyContinue
    if ($UvCmd) {
        Write-Host "[2/5] 检测到 uv，正在准备虚拟环境并安装依赖..." -ForegroundColor Yellow
        if (-not (Test-Path $VenvPy)) {
            & $UvCmd.Source venv $TargetVenv
            if ($LASTEXITCODE -ne 0) { throw "uv venv 失败" }
        }
        & $UvCmd.Source pip install --python $VenvPy $StageRepo
        if ($LASTEXITCODE -ne 0) { throw "uv pip install 失败" }
    } else {
        $PyCmd = Get-Command python -ErrorAction SilentlyContinue
        if (-not $PyCmd) {
            throw "未检测到 uv 或 Python（需要 Python >= 3.10）。请先安装 Python 或 uv 后重试。"
        }
        Write-Host "[2/5] 使用系统 Python 准备虚拟环境并安装依赖..." -ForegroundColor Yellow
        if (-not (Test-Path $VenvPy)) {
            & $PyCmd.Source -m venv $TargetVenv
            if ($LASTEXITCODE -ne 0) { throw "python -m venv 失败" }
        }
        & $VenvPy -m pip install --upgrade pip
        & $VenvPy -m pip install $StageRepo
        if ($LASTEXITCODE -ne 0) { throw "pip install 失败" }
    }
    Write-Host "[2/5] 虚拟环境与依赖安装完成" -ForegroundColor Green

    # 3. 切换前先做冒烟校验（可选跑全量离线测试）
    & $VenvPy -B -c "import server, codex_runner, contracts, git_ops, state_store; print('IMPORT_SMOKE_OK')"
    if ($LASTEXITCODE -ne 0) { throw "Python 模块导入校验失败" }

    if ($RunFullTests) {
        Write-Host "[3/5] 正在运行全量离线回归测试（test_mcp.py）..." -ForegroundColor Yellow
        & $VenvPy -B (Join-Path $StageRepo "test_mcp.py")
        if ($LASTEXITCODE -ne 0) { throw "离线回归测试未通过" }
    } else {
        Write-Host "[3/5] 模块导入冒烟校验通过（如需全量 48 条离线测试可加 -RunFullTests）" -ForegroundColor Green
    }

    # 4. 原子切换 repo.next -> repo，并保留上一版本为 repo.prev 供回滚
    if (Test-Path $TargetRepo) {
        if (Test-Path $PrevRepo) {
            Remove-Item -Recurse -Force $PrevRepo
        }
        Move-Item -Force $TargetRepo $PrevRepo
    }
    Move-Item -Force $StageRepo $TargetRepo
    $Swapped = $true
    Write-Host "[4/5] 已切换为新版源码（旧版备份保留在 $PrevRepo）" -ForegroundColor Green

    # 5. 安装 Antigravity 插件清单与本机 mcp_config.json
    New-Item -ItemType Directory -Force -Path $PluginTarget | Out-Null
    Copy-Item -Force (Join-Path $SrcPlugin "plugin.json") (Join-Path $PluginTarget "plugin.json")
    Copy-Item -Force (Join-Path $SrcPlugin "README.md") (Join-Path $PluginTarget "README.md")
    if (Test-Path (Join-Path $SrcPlugin "assets")) {
        Copy-Item -Recurse -Force (Join-Path $SrcPlugin "assets") $PluginTarget
    }
    if (Test-Path (Join-Path $SrcPlugin "rules")) {
        Copy-Item -Recurse -Force (Join-Path $SrcPlugin "rules") $PluginTarget
    }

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
    Write-Host "[5/5] 已写入插件清单、AGENTS.md 与本机 mcp_config.json" -ForegroundColor Green
} catch {
    Write-Host "安装失败，正在执行自动回滚：$($_.Exception.Message)" -ForegroundColor Red
    if ($Swapped -and (Test-Path $PrevRepo)) {
        if (Test-Path $TargetRepo) { Remove-Item -Recurse -Force $TargetRepo }
        Move-Item -Force $PrevRepo $TargetRepo
        Write-Host "已自动恢复上一版本到 $TargetRepo" -ForegroundColor Yellow
    }
    if (Test-Path $StageRepo) {
        Remove-Item -Recurse -Force $StageRepo
    }
    throw
}

Write-Host ""
Write-Host "安装完成！下一步：" -ForegroundColor Cyan
Write-Host "  1. 重启 Antigravity（或在 Plugins Manager 中启用 codex-subagent 插件）"
Write-Host "  2. 如未使用本地 Magpie，请按 HANDOFF_GUIDE.md 调整 AGENTS.md 与 role-presets.mjs 中的默认模型名"
Write-Host "  3. 在 Antigravity 中说「打开 Codex Subagents 监控面板」即可开始使用"
