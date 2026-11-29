# 构建 Windows 离线安装包（在能联网的构建机上跑）
#   powershell -ExecutionPolicy Bypass -File scripts\build_offline_bundle.ps1
# 产物：dist\agent-autoloop-offline-v<版本>.zip（内含代码 + wheels + install.ps1）
param(
  [string]$Python = "python",
  [string]$OutDir = "dist"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

$version = (Get-Content VERSION -Raw).Trim()
$stageName = "agent-autoloop-offline-v$version"
$dist = if ([System.IO.Path]::IsPathRooted($OutDir)) { $OutDir } else { Join-Path $Root $OutDir }
$stage = Join-Path $dist $stageName
$zipOut = Join-Path $dist "$stageName.zip"

Write-Host "== 构建离线包 $stageName =="
if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
New-Item -ItemType Directory -Force -Path $stage | Out-Null
New-Item -ItemType Directory -Force -Path (Join-Path $stage "wheels") | Out-Null

# 1) 白名单发布包
& $Python scripts/pack_release.py
if ($LASTEXITCODE -ne 0) { throw "pack_release 失败" }
$release = Join-Path (Split-Path -Parent $Root) "agent-autoloop-py-v$version.zip"
if (-not (Test-Path $release)) { throw "找不到发布包：$release" }
Expand-Archive -Path $release -DestinationPath $stage -Force

# 2) 下载全部依赖 wheel（flask / werkzeug / jinja2 / markupsafe / itsdangerous / click）
Write-Host "下载 wheels …"
& $Python -m pip download -r requirements.txt -d (Join-Path $stage "wheels")
if ($LASTEXITCODE -ne 0) { throw "pip download 失败（构建机需要联网）" }

# 3) 安装说明
$readme = Join-Path $stage "INSTALL.txt"
@"
agent-autoloop 社区版（离线安装）

1. 把本目录拷到目标 Windows 机器（不需要联网）
2. 目标机需已安装 Python 3.8+，并勾选 Add to PATH
3. 在该目录打开 PowerShell：
     powershell -ExecutionPolicy Bypass -File scripts\install.ps1 -Offline -Wheels .\wheels
4. 安装完成后打开 http://127.0.0.1:4177/admin
   - 首次进入用主口令（安装/首次启动时日志里会打印一次）
   - 备份、日志和 Agent 配置都在这个页面

升级：scripts\upgrade.ps1 -Zip <新版本离线包>（会先备份，再替换代码）
数据目录默认：%USERPROFILE%\.agent-autoloop
"@ | Set-Content -Path $readme -Encoding UTF8

# 4) 打 zip
if (Test-Path $zipOut) { Remove-Item -Force $zipOut }
Compress-Archive -Path (Join-Path $stage "*") -DestinationPath $zipOut -CompressionLevel Optimal
$sizeMB = [math]::Round((Get-Item $zipOut).Length / 1MB, 1)
Write-Host "完成：$zipOut（$sizeMB MB）"
