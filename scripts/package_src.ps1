param(
  [string]$Root = "",
  [string]$Out  = ""
)
$ErrorActionPreference = "Stop"
# PowerShell 5.1 里 $PSScriptRoot 在 param 默认值中取不到，只能放到函数体里算
if (-not $Root) {
  $here = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Path }
  $Root = Split-Path -Parent $here
}
if (-not $Out) { $Out = $Root }

$ver  = (Get-Content (Join-Path $Root "VERSION") -Raw).Trim()
$name = "autoloop-goal-$ver"
$tmp  = Join-Path $env:TEMP ("pack-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$dest = Join-Path $tmp $name
New-Item -ItemType Directory -Force -Path $dest | Out-Null

# ---- 白名单：只有跑起来要用的东西 ----
# 目录：程序本体、内置连接器定义（connectors.py 里 BUILTIN_DIR 指它）、随包 skill
$dirs  = @("autoloop", "connectors", "skills")
# 顶层文件：启动脚本与依赶清单
$files = @("autoloop.ps1", "autoloop.bat", "autoloop.sh", "requirements.txt", "VERSION", "LICENSE")
# 子目录只取指定文件：CLI 入口 + 安装/升级链
$picked = @(
  @{ dir = "bin";     items = @("agent-autoloop", "agent-autoloop.cmd") },
  @{ dir = "scripts"; items = @("install.ps1", "install.sh", "upgrade.ps1", "upgrade.sh", "bootstrap_home.py") }
)

foreach ($d in $dirs) {
  $src = Join-Path $Root $d
  if (-not (Test-Path $src)) { continue }
  robocopy $src (Join-Path $dest $d) /E /XD __pycache__ .pytest_cache /XF *.pyc README.md test_*.py *_test.py /NFL /NDL /NJH /NJS /NP | Out-Null
  if ($LASTEXITCODE -ge 8) { throw "复制 $d 失败（exit=$LASTEXITCODE）" }
}
# 模板骨架里的 test_connector.py 要留：SKILL.md 让人复制 _template 时靠它做离线自测
$tplTest = Join-Path $Root "connectors\_template\test_connector.py"
if (Test-Path $tplTest) {
  $tplDest = Join-Path $dest "connectors\_template"
  New-Item -ItemType Directory -Force -Path $tplDest | Out-Null
  Copy-Item $tplTest (Join-Path $tplDest "test_connector.py") -Force
}
foreach ($f in $files) {
  $p = Join-Path $Root $f
  if (Test-Path $p) { Copy-Item $p (Join-Path $dest $f) -Force }
}
foreach ($p in $picked) {
  $sub = Join-Path $dest $p.dir
  New-Item -ItemType Directory -Force -Path $sub | Out-Null
  foreach ($i in $p.items) {
    $src = Join-Path (Join-Path $Root $p.dir) $i
    if (Test-Path $src) { Copy-Item $src (Join-Path $sub $i) -Force }
  }
}

# ---- 门禁 ----
$missing = @()
foreach ($need in @(
  "autoloop\__init__.py", "autoloop\__main__.py", "autoloop\templates\chat.html",
  "autoloop\factory\kb.py", "autoloop\factory\knowledge\retrieve.py",
  "autoloop\factory\knowledge\index.py", "autoloop\factory\knowledge\terms.py",
  "connectors", "skills\autoloop\SKILL.md",
  "autoloop.ps1", "autoloop.bat", "requirements.txt", "VERSION",
  "bin\agent-autoloop.cmd", "scripts\install.ps1", "scripts\bootstrap_home.py"
)) {
  if (-not (Test-Path (Join-Path $dest $need))) { $missing += $need }
}
# 这些东西一个都不该进包
$leaked = @()
foreach ($bad in @(
  "tests", "docs", "examples", "tools", "deploy", "knowledge",
  "CHANGELOG.md", "README.md", "README.en.md", "AGENTS.md", "RELEASE.md",
  "connectors\README.md", "connectors\xlsx\test_connector.py",
  "defects.csv", "verify_check.py", "verify_reading.py",
  "scripts\check.py", "scripts\make_fixtures.py", "scripts\package_src.sh")) {
  if (Test-Path (Join-Path $dest $bad)) { $leaked += $bad }
}

# 兜底：包里除了 connectors\_template 的自测骨架，不许有 test_*.py / *_test.py
Get-ChildItem $dest -Recurse -File -Include test_*.py,*_test.py,conftest.py -ErrorAction SilentlyContinue |
  Where-Object { $_.FullName -notmatch '\\connectors\\_template\\' } |
  ForEach-Object { $leaked += $_.FullName.Substring($dest.Length + 1) }

$initTxt = Get-Content (Join-Path $dest "autoloop\__init__.py") -Raw
if ($initTxt -notmatch "__version__ = `"$([regex]::Escape($ver))`"") { $missing += "__init__.py 版本号不是 $ver" }

if ($missing.Count -or $leaked.Count) {
  Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
  $msg = @()
  if ($missing.Count) { $msg += "缺少：" + ($missing -join "、") }
  if ($leaked.Count)  { $msg += "添进了垃不该有的：" + ($leaked -join "、") }
  throw ("打包校验没�/�。为" + ($msg -join "；"))
}

$zip = Join-Path $Out "$name.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }
# 不用 Compress-Archive：PowerShell 5.1 写出来的 entry 名改的是反斜杠，
# 在 Linux/macOS 上与解压会变成一串带 "\" 的文件名。予本自己写，路径统一成 "/"。
Add-Type -AssemblyName System.IO.Compression
Add-Type -AssemblyName System.IO.Compression.FileSystem
$z{= [IO.File]::Open($zip, [IO.FileMode]::Create)
$arch = New-Object IO.Compression.ZipArchive($zs, [IO.Compression.ZipArchiveMode]::Create)
Get-ChildItem $dest -Recurse -File | ForEach-Object {
  $rel = $name + "/" + $_.FullName.Substring($dest.Length + 1).Replace("\", "/")
  [void][IO.Compression.ZipFileExtensions]::CreateEntryFromFile($arch, $_.FullName, $rel, [IO.Compression.CompressionLevel]::Optimal)
}
$arch.Dispose()
$zs.Dispose()
Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue

Add-Type -AssemblyName System.IO.Compression.FileSystem
$z = [IO.Compression.ZipFile]::OpenRead($zip)
$files = $z.Entries.Count
$z.Dispose()
"$zip（{0} 项，{1} MB）" -f $files, [math]::Round((Get-Item $zip).Length / 1MB, 2)
