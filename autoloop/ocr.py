"""图片识字：把截图里的文字抽出来，喂给读不了图的 Agent。

命令行 Agent 能不能看图，取决于它背后的模型；现在常用的几个都不支持视觉，
人贴一张报错截图过去，只会得到「我看不到图」。所以这里退一步：用系统自带的
OCR（Windows 10/11 的 Windows.Media.Ocr）把文字抽出来，连同图片路径一起写进
现场——有视觉能力的 Agent 照样自己看图，没有的也能照着文字答。

三条底线：
- 只读图片文件，不改不删；
- 抽不出来（系统没引擎 / 非 Windows / 超时）就返回空串，绝不让整句话失败；
- 结果按文件缓存，同一张图只算一次。
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

_CACHE_DIR_NAME = "chat-files-ocr"
_TIMEOUT = 25            # 单张图给 25 秒，超过就当没有
_MAX_CHARS = 6000        # 一张图最多取这么多字，再长就不像截图了

# 只在 Windows 上有；别的系统直接当没有，不报错。
_PS_SCRIPT = r"""
param([string]$Path, [string]$Out)
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$null = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation, ContentType=WindowsRuntime]
$null = [Windows.Storage.StorageFile, Windows.Foundation, ContentType=WindowsRuntime]
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, $type) {
  $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op))
  $t.Wait(-1) | Out-Null
  $t.Result
}
$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) { [System.IO.File]::WriteAllText($Out, '', (New-Object System.Text.UTF8Encoding($false))); exit 0 }
$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($Path)) ([Windows.Storage.StorageFile])
$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream])
$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder])
$bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
$result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])
# 按行拼，保留原有排版（报错栈、表格这类，一行一行才对得上）
$text = [string]::Join("`n", @($result.Lines | ForEach-Object { $_.Text }))
[System.IO.File]::WriteAllText($Out, $text, (New-Object System.Text.UTF8Encoding($false)))
"""


def enabled() -> bool:
    """默认开；想关掉就设 AUTOLOOP_OCR=0（OCR 会占一两秒，急着回话时有用）。"""
    if os.name != "nt":
        return False
    return os.environ.get("AUTOLOOP_OCR", "") not in {"0", "false", "no"}


def _cache_path(image: Path, data_dir: Path | None = None) -> Path:
    from .config import home_dir

    root = data_dir or (home_dir() / _CACHE_DIR_NAME)
    # 图片都在 chat-files/<会话>/ 下：缓存按「会话目录名」分开放，删会话时一起清
    parent = image.parent.name if image.parent else "misc"
    # v2：早期缓存是整段文字、丢了换行，别混用
    return root / parent / (image.stem + "-v2.txt")


def _tidy(text: str) -> str:
    """OCR 把中文按字切开又拿空格连起来（「错 误 示 范」），这里收回成词。"""
    lines = []
    for raw in str(text or "").replace("\r\n", "\n").split("\n"):
        s = raw.strip()
        if not s:
            continue
        s = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", s)
        s = re.sub(r"[ \t]{2,}", " ", s)
        lines.append(s)
    out = "\n".join(lines).strip()
    return out[:_MAX_CHARS]


def text_of(image: str | Path, data_dir: Path | None = None) -> str:
    """图片里的文字；取不到就返回空串（调用方当没有即可）。"""
    if not enabled():
        return ""
    path = Path(str(image))
    if not path.is_file():
        return ""
    cache = _cache_path(path, data_dir)
    try:
        if cache.is_file():
            return cache.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pass
    try:
        out_file = Path(tempfile.gettempdir()) / f"autoloop-ocr-{os.getpid()}-{path.stem[:20]}.txt"
        script = Path(tempfile.gettempdir()) / "autoloop_ocr_v2.ps1"
        if not script.is_file():
            script.write_text(_PS_SCRIPT, encoding="utf-8")
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(script), "-Path", str(path), "-Out", str(out_file)],
            capture_output=True, timeout=_TIMEOUT)
        if proc.returncode != 0 or not out_file.is_file():
            return ""
        text = _tidy(out_file.read_text(encoding="utf-8", errors="replace"))
        try:
            out_file.unlink()
        except OSError:
            pass
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(text, encoding="utf-8")
        except OSError:
            pass
        return text
    except (OSError, subprocess.SubprocessError):
        return ""
