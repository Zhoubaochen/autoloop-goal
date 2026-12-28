<#
.SYNOPSIS
  打源码 zip（Windows 版，与 scripts/package_src.sh 同规则、同断言）。

.DESCRIPTION
  只在 Windows 上分发时才需要这个：bash 版依赖 rsync，本机没有。

  两条门禁是踩过的坑，别删：
  1) 顶层 knowledge\ 是造数 fixtures（假 wiki 页、假 gitee 仓），不进包。
     它一旦被装进运行包，会被索引进 knowledge.sqlite3，Agent 就把假文档
     当公司 wiki 引用（2026-12-28 实际发生过）。
  2) autoloop\factory\knowledge\ 是检索**代码**，必须留。按目录名排除
     (`/XD knowledge`) 会把它一起排掉，包解压就 ImportError。
     所以这里排除的是绝对路径 $Root\knowledge，不是名字。

.EXAMPLE
  powershell -File scripts\package_src.ps1
  powershell -File scripts\package_src.ps1 -Root C:\path\to\repo -Out D:\dist
#>
param(
  [string]$Root = (Split-Path -Parent $PSScriptRoot),
  [string]$Out  = ""
)
$ErrorActionPreference = "Stop"
if (-not $Out) { $Out = $Root }

$ver  = (Get-Content (Join-Path $Root "VERSION") -Raw).Trim()
$name = "autoloop-goal-$ver-src"
$tmp  = Join-Path $env:TEMP ("pack-" + [guid]::NewGuid().ToString("N").Substring(0, 8))
$dest = Join-Path $tmp $name

# 绝对路径排除顶层 fixtures：写成名字会把代码包也排掉
$exclDirs = @(
  (Join-Path $Root ".git"), (Join-Path $Root ".venv"),
  (Join-Path $Root "knowledge"), (Join-Path $Root "state"),
  (Join-Path $Root "logs"), (Join-Path $Root "backups"),
  (Join-Path $Root "design-audit"), (Join-Path $Root "docs")
)
$roboArgs = @($Root, $dest, "/E", "/XD") + $exclDirs + @(
  "/XF", "*.pyc", "*.zip", "*.log", "*.png", "*.jpg", "*.jpeg", "*.gif", "*.mp4", "*.webp",
  "home.path", "/NFL", "/NDL", "/NJH", "/NJS", "/NP"
)
robocopy @roboArgs | Out-Null
if ($LASTEXITCODE -ge 8) { throw "robocopy 失败（exit=$LASTEXITCODE）" }

$fail = @()
if (-not (Test-Path (Join-Path $dest "autoloop\__init__.py")))      { $fail += "autoloop\__init__.py" }
if (-not (Test-Path (Join-Path $dest "autoloop\__main__.py")))      { $fail += "autoloop\__main__.py" }
if (-not (Test-Path (Join-Path $dest "VERSION")))                   { $fail += "VERSION" }
if (Test-Path (Join-Path $dest "knowledge"))                        { $fail += "包内不该有顶层 knowledge\（造数 fixtures）" }
foreach ($f in @("__init__.py", "retrieve.py", "index.py", "terms.py")) {
  if (-not (Test-Path (Join-Path $dest "autoloop\factory\knowledge\$f"))) {
    $fail += "autoloop\factory\knowledge\$f（排除规则误伤代码包）"
  }
}
$initTxt = Get-Content (Join-Path $dest "autoloop\__init__.py") -Raw
if ($initTxt -notmatch "__version__ = `"$([regex]::Escape($ver))`"") {
  $fail += "__init__.py 版本号不是 $ver"
}
if ($fail.Count) {
  Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
  throw ("打包校验没过：" + ($fail -join "；"))
}

$zip = Join-Path $Out "$name.zip"
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path $dest -DestinationPath $zip -CompressionLevel Optimal
Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue

Add-Type -AssemblyName System.IO.Compression.FileSystem
$z = [IO.Compression.ZipFile]::OpenRead($zip)
$count = $z.Entries.Count
$z.Dispose()
"{0}（{1} 项，{2} MB）" -f $zip, $count, [math]::Round((Get-Item $zip).Length / 1MB, 2)
