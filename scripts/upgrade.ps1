# 社区版 · 升级（Windows）
#   powershell -ExecutionPolicy Bypass -File scripts\upgrade.ps1 -Zip .\agent-autoloop-offline-v0.20.0.zip
# 流程：停服务 -> 整机备份 -> 代码快照 -> 替换代码 -> 装依赖 -> 启动 -> 健康检查；失败自动回滚代码
param(
  [Parameter(Mandatory = $true)][string]$Zip,
  [string]$HomeDir = $(if ($env:AGENT_AUTOLOOP_HOME) { $env:AGENT_AUTOLOOP_HOME } else { "$env:USERPROFILE\.agent-autoloop" }),
  [switch]$NoStart,
  [switch]$SkipBackup
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root
$env:AGENT_AUTOLOOP_HOME = $HomeDir

$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$tmp = Join-Path $env:TEMP "autoloop-upgrade-$stamp"
$codeBackup = Join-Path $env:TEMP "autoloop-code-$stamp"
New-Item -ItemType Directory -Force -Path $tmp, $codeBackup | Out-Null

Write-Host "== 升级 agent-autoloop =="
Write-Host "项目：$Root"
Write-Host "数据：$HomeDir"

# 1) 停服务
& (Join-Path $Root "autoloop.ps1") stop

# 2) 备份
$venvPy = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPy)) { $venvPy = (Get-Command python).Source }
if (-not $SkipBackup) {
  Write-Host "生成整机备份 …"
  & $venvPy -m autoloop.cli backup create
  if ($LASTEXITCODE -ne 0) { throw "备份失败，已中止升级（服务仍停止，可手动启动）" }
}

# 3) 解包
Write-Host "解包 $Zip …"
Expand-Archive -Path $Zip -DestinationPath $tmp -Force
# 离线包把文件直接放在压缩包根目录；旧发布包则带一层版本目录。两种都要认。
if (Test-Path (Join-Path $tmp "autoloop")) {
  $src = $tmp
} else {
  $src = Get-ChildItem $tmp -Directory | Where-Object {
    Test-Path (Join-Path $_.FullName "autoloop")
  } | Select-Object -First 1
  if ($src) { $src = $src.FullName }
}
if (-not $src) { throw "压缩包里找不到 autoloop/，不是有效发布包" }

# 4) 代码快照
$items = @("autoloop", "bin", "scripts", "skills", "examples", "docs",
           "AGENTS.md", "README.md", "CHANGELOG.md", "VERSION", "requirements.txt",
           "autoloop.ps1", "autoloop.sh", "autoloop.bat")
foreach ($it in $items) {
  $old = Join-Path $Root $it
  if (Test-Path $old) { Copy-Item $old (Join-Path $codeBackup $it) -Recurse -Force }
}

function Install-Code([string]$From) {
  foreach ($it in $items) {
    $s = Join-Path $From $it
    $d = Join-Path $Root $it
    if (-not (Test-Path $s)) { continue }
    if ((Get-Item $s).PSIsContainer) {
      if (Test-Path $d) { Remove-Item -Recurse -Force $d }
      Copy-Item $s $d -Recurse -Force
    } else {
      Copy-Item $s $d -Force
    }
  }
}

Install-Code $src

# 5) 依赖
Write-Host "更新依赖 …"
if (Test-Path (Join-Path $src "wheels")) {
  & $venvPy -m pip install --no-index --find-links (Join-Path $src "wheels") -r (Join-Path $Root "requirements.txt")
} else {
  & $venvPy -m pip install -r (Join-Path $Root "requirements.txt")
}
if ($LASTEXITCODE -ne 0) {
  Write-Host "依赖安装失败，回滚代码 …"
  Install-Code $codeBackup
  throw "升级失败：依赖安装失败，代码已回滚"
}

if ($NoStart) {
  Write-Host "已跳过启动。手动：.\autoloop.ps1 start"
  exit 0
}

# 6) 启动 + 健康
& (Join-Path $Root "autoloop.ps1") start
if ($LASTEXITCODE -ne 0) {
  Write-Host "启动失败，回滚代码 …"
  & (Join-Path $Root "autoloop.ps1") stop
  Install-Code $codeBackup
  & (Join-Path $Root "autoloop.ps1") start
  throw "升级失败：新版本没起来，已回滚旧代码。数据与备份未动：$HomeDir\backups"
}

$port = 4177
$cfg = Join-Path $HomeDir "config.json"
if (Test-Path $cfg) {
  try { $port = [int]((Get-Content $cfg -Raw -Encoding UTF8 | ConvertFrom-Json).hub.port) } catch { }
}
$health = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 "http://127.0.0.1:$port/v1/health"
if ($health.StatusCode -ne 200) {
  Write-Host "健康检查失败，回滚代码 …"
  & (Join-Path $Root "autoloop.ps1") stop
  Install-Code $codeBackup
  & (Join-Path $Root "autoloop.ps1") start
  throw "升级失败：健康检查未通过，已回滚"
}
Write-Host "升级完成：http://127.0.0.1:$port/v3/"
Write-Host "代码快照保留在：$codeBackup"
