# Windows 启停脚本：用法和 Linux 的 autoloop.sh 一致
#   .\autoloop.ps1 start|stop|restart|status|logs|run [args]
# 首次运行若提示脚本被禁止：powershell -ExecutionPolicy Bypass -File .\autoloop.ps1 start

param(
  [Parameter(Position = 0)][string]$Action = "status",
  [Parameter(ValueFromRemainingArguments = $true)][string[]]$Rest = @()
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

# 数据目录优先级：脚本旁 home.path（这台机器装在哪份数据上）> 环境变量（且目录存在）> 用户目录默认值。
# 环境变量常被上层进程带进来一份过期路径，所以让 home.path 优先——只要这个文件在，就以它为准。
$Home_ = $null
$HomePathFile = Join-Path $Root "home.path"
if (Test-Path $HomePathFile) {
  $hp = (Get-Content $HomePathFile -Raw -Encoding UTF8).Trim()
  if ($hp -and (Test-Path -LiteralPath $hp)) { $Home_ = $hp }
}
if (-not $Home_ -and $env:AGENT_AUTOLOOP_HOME -and (Test-Path -LiteralPath $env:AGENT_AUTOLOOP_HOME)) {
  $Home_ = $env:AGENT_AUTOLOOP_HOME
}
if (-not $Home_) {
  $Home_ = Join-Path $env:USERPROFILE ".agent-autoloop"
}
# 把定下来的目录写回环境变量：后面起的 python 进程要靠它认数据目录，
# 否则上层带进来的一份过期路径会被子进程继承，服务跑到别的目录上。
$env:AGENT_AUTOLOOP_HOME = $Home_

$PidFile = Join-Path $Home_ "state\hub.pid"
$LogFile = Join-Path $Home_ "hub.log"
$ErrFile = Join-Path $Home_ "hub.err"

function Get-Port {
  $cfg = Join-Path $Home_ "config.json"
  if (Test-Path $cfg) {
    try {
      $data = Get-Content $cfg -Raw -Encoding UTF8 | ConvertFrom-Json
      if ($data.hub -and $data.hub.port) { return [int]$data.hub.port }
    } catch { }
  }
  return 4177
}

function Get-Health([int]$Port) {
  try {
    $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$Port/v1/health"
    return $r.StatusCode -eq 200
  } catch {
    # 开启鉴权后 /v1/health 要口令，会返回 401；但 401 本身说明服务已经在监听，
    # 启动脚本只判断“活没活”，不把没带口令的探测误判成启动失败。
    $resp = $_.Exception.Response
    if ($resp) {
      $code = 0
      try { $code = [int]$resp.StatusCode } catch { $code = [int]$resp.StatusCode.Value__ }
      if ($code -eq 401 -or $code -eq 403) { return $true }
    }
    return $false
  }
}

function Get-ListenPids([int]$Port) {
  $pids = @()
  try {
    $conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction Stop
    foreach ($c in $conns) { $pids += [int]$c.OwningProcess }
  } catch {
    # 老系统（Win7/Server 2008）没有 Get-NetTCPConnection，退到 netstat
    foreach ($line in (netstat -ano | Select-String ":$Port ")) {
      if ($line -match "LISTENING") {
        $parts = ($line -replace "\s+", " ").ToString().Trim().Split(" ")
        $pids += [int]$parts[-1]
      }
    }
  }
  return $pids
}

function Get-OurProcess([int]$Port) {
  # 只认「命令行里有 autoloop」且端口属于它的进程，避免误杀别的 python
  foreach ($procId in (Get-ListenPids $Port)) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
    if ($p -and $p.CommandLine -and $p.CommandLine -match "autoloop") { return $p }
  }
  return $null
}

function Assert-Python {
  # 优先用安装脚本建好的项目 venv，避免把依赖装进系统 Python
  $venvPy = Join-Path $Root ".venv\Scripts\python.exe"
  if (Test-Path $venvPy) { return $venvPy }
  $py = Get-Command python -ErrorAction SilentlyContinue
  if (-not $py) {
    $py = Get-Command py -ErrorAction SilentlyContinue
  }
  if (-not $py) { throw "找不到 python，请先装 Python 3.8+ 并加进 PATH，或运行 scripts\install.ps1" }
  return $py.Source
}

function Get-Version {
  # 版本号只在源码里有一处，别在脚本里再抄一遍
  $f = Join-Path $Root "autoloop\__init__.py"
  if (Test-Path $f) {
    $m = Select-String -Path $f -Pattern '__version__\s*=\s*["'']([^"'']+)' -ErrorAction SilentlyContinue |
         Select-Object -First 1
    if ($m) { return $m.Matches[0].Groups[1].Value }
  }
  return "未知"
}

function Clear-Port([int]$Port) {
  # 端口被人占着时，新进程起不来，只会在日志里留一句 bind 失败；先把占口的收掉。
  # 这里不看它是不是 autoloop：能占这个本地端口的，就是上次没退干净的自己。
  $strays = @(Get-ListenPids $Port | Select-Object -Unique)
  if (-not $strays.Count) { return }
  foreach ($procId in $strays) {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$procId" -ErrorAction SilentlyContinue
    $who = if ($p) { "$($p.Name) (pid=$procId)" } else { "pid=$procId" }
    Write-Host "端口 $Port 被 $who 占着，先收掉它"
    Stop-Process -Id $procId -Force -ErrorAction SilentlyContinue
  }
  $deadline = (Get-Date).AddSeconds(8)
  while ((Get-Date) -lt $deadline) {
    if (-not @(Get-ListenPids $Port).Count) { return }
    Start-Sleep -Milliseconds 250
  }
  throw "端口 $Port 收不回来，可能被别的服务或别的用户占着，先手动确认一下"
}

function Start-Hub {
  $port = Get-Port
  if (Get-Health $port) { Write-Host "已经在跑（端口 $port），不用重复启动"; return }
  Clear-Port $port
  New-Item -ItemType Directory -Force -Path (Split-Path -Parent $PidFile) | Out-Null
  $py = Assert-Python
  $p = Start-Process -FilePath $py `
        -ArgumentList @("-m", "autoloop.cli", "up") `
        -WorkingDirectory $Root -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput $LogFile -RedirectStandardError $ErrFile
  $deadline = (Get-Date).AddSeconds(30)
  while ((Get-Date) -lt $deadline) {
    if (Get-Health $port) {
      Set-Content -Path $PidFile -Value $p.Id -Encoding ASCII
      Write-Host "已启动（pid=$($p.Id)，版本 $(Get-Version)）"
      Write-Host "数据目录 $Home_"
      Write-Host "管理页面 http://127.0.0.1:$port/"
      return
    }
    Start-Sleep -Milliseconds 500
  }
  Write-Host "启动超时，看日志：$LogFile / $ErrFile"
  exit 1
}

function Stop-Hub {
  $port = Get-Port
  $proc = Get-OurProcess $port
  if (-not $proc -and (Test-Path $PidFile)) {
    $old = [int](Get-Content $PidFile -Raw).Trim()
    $q = Get-CimInstance Win32_Process -Filter "ProcessId=$old" -ErrorAction SilentlyContinue
    if ($q -and $q.CommandLine -match "autoloop") { $proc = $q }
  }
  if (-not $proc) {
    Write-Host "没有在跑"
    if (Test-Path $PidFile) { Remove-Item $PidFile -Force }
    return
  }
  Write-Host "停止 pid=$($proc.ProcessId) …"
  Stop-Process -Id $proc.ProcessId -Force -ErrorAction SilentlyContinue
  $deadline = (Get-Date).AddSeconds(10)
  while ((Get-Date) -lt $deadline) {
    if (-not (Get-Health $port)) { break }
    Start-Sleep -Milliseconds 300
  }
  if (Get-Health $port) { throw "旧进程还占着端口 $port，停止失败" }
  if (Test-Path $PidFile) { Remove-Item $PidFile -Force }
  Write-Host "已停止"
}

switch ($Action.ToLower()) {
  "start" { Start-Hub }
  "stop" { Stop-Hub }
  "restart" { Stop-Hub; if (Get-Health (Get-Port)) { throw "旧进程没停掉，重启中止" }; Start-Hub }
  "status" {
    $port = Get-Port
    # 一眼要看清四件事：数据在哪、跑的是哪版、端口、pid
    Write-Host "数据目录 $Home_"
    Write-Host "版本 $(Get-Version)"
    if (Get-Health $port) {
      $proc = Get-OurProcess $port
      $pidTxt = if ($proc) { "pid=$($proc.ProcessId)" }
                elseif (Test-Path $PidFile) { "pid=$((Get-Content $PidFile -Raw).Trim())（来自 pid 文件）" }
                else { "pid=？（端口有响应但不属于 autoloop）" }
      Write-Host "运行中：端口 $port，$pidTxt"
      Write-Host "页面 http://127.0.0.1:$port/"
    } else {
      $strays = @(Get-ListenPids $port | Select-Object -Unique)
      if ($strays.Count) {
        Write-Host "没在跑（健康检查不通）：端口 $port 被 pid=$($strays -join ',') 占着，start 会自动收掉"
      } else {
        Write-Host "没在跑（端口 $port 空闲）"
      }
    }
  }
  "logs" {
    if (Test-Path $LogFile) { Get-Content $LogFile -Tail 60 }
    else { Write-Host "还没有日志：$LogFile" }
  }
  "run" {
    # 直接跑一次 CLI（不进后台），例如： .\autoloop.ps1 run status
    $py = Assert-Python
    & $py -m autoloop @Rest
  }
  default { Write-Host "用法: .\autoloop.ps1 start|stop|restart|status|logs|run [参数]" }
}
