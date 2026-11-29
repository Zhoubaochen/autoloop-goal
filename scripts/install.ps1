# 社区版 · 一键安装（Windows）
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -Offline -Wheels .\wheels
#
# 做的事：建 .venv -> 装 Flask -> 初始化数据目录 -> 写用户级 AGENT_AUTOLOOP_HOME -> 启动
param(
  [string]$HomeDir = "$env:USERPROFILE\.agent-autoloop",
  [int]$Port = 4177,
  [switch]$Offline,
  [string]$Wheels = "wheels",
  [switch]$NoStart
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

Write-Host "== agent-autoloop 社区版安装 =="
Write-Host "项目目录：$Root"
Write-Host "数据目录：$HomeDir"

# 1) Python
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command py -ErrorAction SilentlyContinue }
if (-not $py) {
  throw "找不到 Python。请先安装 Python 3.8+（勾选 Add to PATH），再重跑本脚本。"
}
$pyExe = $py.Source
Write-Host "Python：$pyExe"

# 2) venv
$venv = Join-Path $Root ".venv"
$venvPy = Join-Path $venv "Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
  Write-Host "创建虚拟环境 .venv …"
  & $pyExe -m venv $venv
}
if (-not (Test-Path $venvPy)) { throw "虚拟环境创建失败：$venvPy 不存在" }

# 3) 依赖
Write-Host "安装依赖 …"
if ($Offline) {
  $wheelDir = if ([System.IO.Path]::IsPathRooted($Wheels)) { $Wheels } else { Join-Path $Root $Wheels }
  if (-not (Test-Path $wheelDir)) { throw "离线模式需要 wheels 目录：$wheelDir" }
  & $venvPy -m pip install --no-index --find-links $wheelDir -r (Join-Path $Root "requirements.txt")
} else {
  & $venvPy -m pip install -r (Join-Path $Root "requirements.txt")
}
if ($LASTEXITCODE -ne 0) { throw "依赖安装失败，检查网络或 wheels 目录" }

# 4) 初始化数据目录（幂等，不覆盖已有配置）
$bootstrap = Join-Path $Root "scripts\bootstrap_home.py"
$bootArgs = @($bootstrap, "--home", $HomeDir, "--port", $Port)
& $venvPy @bootArgs
if ($LASTEXITCODE -ne 0) { throw "初始化数据目录失败" }

# 5) 环境变量（当前用户 + 当前进程）
[Environment]::SetEnvironmentVariable("AGENT_AUTOLOOP_HOME", $HomeDir, "User")
$env:AGENT_AUTOLOOP_HOME = $HomeDir
Write-Host "已写入用户环境变量 AGENT_AUTOLOOP_HOME"

if ($NoStart) {
  Write-Host "已跳过启动。手动启动：.\autoloop.ps1 start"
  exit 0
}

# 6) 启动 + 健康检查
& (Join-Path $Root "autoloop.ps1") start
if ($LASTEXITCODE -ne 0) { throw "服务启动失败，看 $HomeDir\hub.log / hub.err.log" }

$portNow = $Port
$cfg = Join-Path $HomeDir "config.json"
if (Test-Path $cfg) {
  try { $portNow = [int]((Get-Content $cfg -Raw -Encoding UTF8 | ConvertFrom-Json).hub.port) } catch { }
}
Write-Host ""
Write-Host "安装完成。"
Write-Host "  管理页：http://127.0.0.1:$portNow/admin"
Write-Host "  目标页：http://127.0.0.1:$portNow/v3/"
Write-Host "  数据目录：$HomeDir"
Write-Host "  主口令：见上方「主口令（只显示这一次）」；忘了重跑 python -m autoloop key token"
Write-Host "  备份：& '$venvPy' -m autoloop.cli backup create"
